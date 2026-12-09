"""Dry-run loop (milestone 8): each tick = monthly allocation → market poll → snapshot → evaluate →
record (and simulate) → events. Restart-safe: everything the next tick needs is read from the database.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable, Protocol

from spyi_bot.adapters.schedule import MarketSchedule
from spyi_bot.adapters.t212 import CashBalance, PositionPrice, T212Error
from spyi_bot.config import Settings
from spyi_bot.db.connection import transaction, utc_now
from spyi_bot.db.state_repo import load_state
from spyi_bot.events import record_event
from spyi_bot.ledger import (
    Applied,
    apply_evaluation,
    buy_stats,
    ensure_month_allocated,
    has_unresolved_order,
    instrument_created_at,
    open_cycle_state,
    pot_balances,
)
from spyi_bot.market import MarketMonitor, PollResult
from spyi_bot.strategy.budget import MonthlyAllocation
from spyi_bot.strategy.engine import Evaluation, Observation, Snapshot, evaluate


class BrokerSource(Protocol):
    def get_schedule(self, working_schedule_id: int) -> MarketSchedule: ...
    def get_position_price(self, ticker: str, expected_currency: str) -> PositionPrice: ...
    def get_cash(self, expected_currency: str) -> CashBalance: ...


@dataclass(frozen=True)
class TickResult:
    correlation_id: str
    allocation: MonthlyAllocation | None
    poll: PollResult
    evaluation: Evaluation | None
    applied: Applied | None

    def interesting(self) -> list[str]:
        """Human-readable lines worth showing (not every quiet poll)."""
        lines = []
        if self.allocation:
            a = self.allocation
            lines.append(f"Month {a.period}: +€{a.regular_added} regular, +€{a.reserve_added} reserve "
                         f"→ €{a.after.regular} / €{a.after.reserve}")
        if self.poll.high_event and self.poll.high_event.type != "new_high_pending":
            lines.append(self.poll.high_event.detail)
        if self.poll.status == "error" or (self.poll.validity and self.poll.validity != "valid"):
            lines.append(f"Price problem: {self.poll.detail}")
        if self.applied and self.applied.cycle_action:
            lines.append({"open": "Dip cycle opened", "close": "Dip cycle closed (new high)"}[self.applied.cycle_action])
        if self.applied and self.applied.decision_id and self.evaluation and self.evaluation.decision:
            lines.append(("[DRY-RUN] " if self.applied.order_id else "") + self.evaluation.decision.explain())
        return lines


class Bot:
    def __init__(
        self, conn: sqlite3.Connection, settings: Settings, source: BrokerSource, instrument_id: int,
        working_schedule_id: int, now: Callable[[], datetime] = utc_now,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.source = source
        self.instrument_id = instrument_id
        self.now = now
        self.monitor = MarketMonitor(conn, source, settings, instrument_id, working_schedule_id, now=now)

    def tick(self) -> TickResult:
        cid = uuid.uuid4().hex[:12]
        with transaction(self.conn):
            allocation = ensure_month_allocated(self.conn, self.now(), self.settings)

        poll = self.monitor.poll_once()
        if poll.status != "observed":
            return TickResult(cid, allocation, poll, None, None)

        now = self.now()
        cash = self._cash(cid)
        with transaction(self.conn):
            snap = build_snapshot(self.conn, self.settings, self.instrument_id, now, poll, cash)
            ev = evaluate(snap, self.settings)
            applied = apply_evaluation(self.conn, self.settings, self.instrument_id, ev, poll.observation_id,
                                       poll.price, now, cid)
        return TickResult(cid, allocation, poll, ev, applied)

    def _cash(self, cid: str) -> Decimal | None:
        try:
            return self.source.get_cash(self.settings.instrument.currency).available_to_trade
        except T212Error as e:
            record_event(self.conn, "error", "broker", "cash_fetch_failed",
                         {"error": type(e).__name__, "message": str(e)}, cid)
            return None   # engine fails closed on unknown cash


def build_snapshot(
    conn: sqlite3.Connection, settings: Settings, instrument_id: int, now: datetime, poll: PollResult,
    available_cash: Decimal | None,
) -> Snapshot:
    state = load_state(conn, instrument_id)
    n = settings.prices.confirmation_polls
    rows = conn.execute(
        "SELECT received_at, price, validity FROM price_observations WHERE instrument_id = ?"
        " ORDER BY id DESC LIMIT ?", (instrument_id, n),
    ).fetchall()
    observations = tuple(Observation(r["received_at"], r["price"], r["validity"] == "valid") for r in reversed(rows))
    pots = pot_balances(conn)
    stats = buy_stats(conn, instrument_id, now, settings.prices.display_timezone)
    return Snapshot(
        now=now,
        ticker=settings.instrument.ticker,
        enabled=True,
        paused=state.paused,
        broker_healthy=poll.status == "observed",
        market_open=True,   # poll_once only observes while open
        observations=observations,
        market_high=state.high.market_high,
        new_high_confirmed=bool(poll.high_event and poll.high_event.type == "new_high_confirmed"),
        cycle=open_cycle_state(conn, instrument_id),
        regular_pot=pots.regular,
        reserve_pot=pots.reserve,
        regular_spent_today=stats.regular_spent_today,
        last_regular_buy_at=stats.last_regular_buy_at,
        last_steep_buy_at=stats.last_steep_buy_at,
        fallback_reference_at=stats.last_bot_buy_at or instrument_created_at(conn, instrument_id),
        available_cash=available_cash,
        unresolved_order=has_unresolved_order(conn, instrument_id),
    )


# ---- process safety ----

class AlreadyRunning(Exception):
    pass


class SingleInstanceLock:
    """OS-level exclusive lock on a file; released automatically if the process dies (spec §9)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def __enter__(self) -> "SingleInstanceLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            fh.close()
            raise AlreadyRunning(f"another bot instance holds {self.path}") from e
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return self

    def __exit__(self, *exc) -> None:
        if self._fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


class StopFlag:
    """Set by Ctrl+C / SIGTERM; the loop finishes its current tick, then exits."""

    def __init__(self) -> None:
        self._event = threading.Event()
        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
            if sig is not None:
                try:
                    signal.signal(sig, lambda *_: self._event.set())
                except (ValueError, OSError):
                    pass   # not in main thread

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True if a stop was requested."""
        return self._event.wait(seconds)

    def set(self) -> None:
        self._event.set()

    @property
    def stopped(self) -> bool:
        return self._event.is_set()
