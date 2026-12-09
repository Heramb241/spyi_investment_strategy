"""Market data service (milestone 5): one poll = schedule check → T212 price → validate →
record observation → update market high, all persisted in one transaction. Submits nothing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable, Literal, Protocol

from spyi_bot.adapters.schedule import MarketSchedule
from spyi_bot.adapters.t212 import PositionPrice, T212Error
from spyi_bot.config import Settings
from spyi_bot.db.connection import transaction, utc_now
from spyi_bot.db.state_repo import insert_observation, load_state, record_event, save_state
from spyi_bot.strategy.formulas import drawdown_pct
from spyi_bot.strategy.market_high import HighEvent, HighRules, update_high
from spyi_bot.strategy.price_validation import ValidationRules, validate_price


class PriceSource(Protocol):
    def get_schedule(self, working_schedule_id: int) -> MarketSchedule: ...
    def get_position_price(self, ticker: str, expected_currency: str) -> PositionPrice: ...


@dataclass(frozen=True)
class PollResult:
    status: Literal["closed", "error", "observed"]
    detail: str
    validity: str | None = None
    price: Decimal | None = None
    market_high: Decimal | None = None
    drawdown_pct: Decimal | None = None
    high_event: HighEvent | None = None
    observation_id: int | None = None


class MarketMonitor:
    SCHEDULE_MAX_AGE = timedelta(hours=6)

    def __init__(
        self,
        conn: sqlite3.Connection,
        source: PriceSource,
        settings: Settings,
        instrument_id: int,
        working_schedule_id: int,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._conn = conn
        self._source = source
        self._settings = settings
        self._instrument_id = instrument_id
        self._schedule_id = working_schedule_id
        self._now = now
        self._schedule: MarketSchedule | None = None
        p = settings.prices
        self._vrules = ValidationRules(timedelta(minutes=p.stale_after_minutes), p.max_jump_pct)
        self._hrules = HighRules(p.confirmation_polls, timedelta(seconds=p.confirmation_min_gap_seconds))

    def poll_once(self) -> PollResult:
        now = self._now()
        inst = self._settings.instrument
        try:
            schedule = self._current_schedule(now)
        except T212Error as e:
            return self._error("schedule_fetch_failed", e)

        is_open = schedule.is_open(now)
        if is_open is not True:
            if is_open is None:
                record_event(self._conn, "warning", "market", "schedule_unknown",
                             {"exchange": schedule.exchange, "at": now})
                return PollResult("closed", "market schedule doesn't cover now; not polling price (fail closed)")
            nxt = schedule.next_open(now)
            nxt_txt = f"; next open {nxt:%a %d %b %H:%M} UTC" if nxt else ""
            return PollResult("closed", f"{schedule.exchange} closed{nxt_txt}")

        try:
            quote = self._source.get_position_price(inst.ticker, inst.currency)
        except T212Error as e:
            return self._error("price_fetch_failed", e)

        with transaction(self._conn):
            stored = load_state(self._conn, self._instrument_id)
            v = validate_price(quote.price, now, True, schedule.session_start(now), stored.price, self._vrules)
            high, event = update_high(stored.high, quote.price, now, v.is_valid, self._hrules)
            obs_id = insert_observation(self._conn, self._instrument_id, quote.price, quote.currency, now,
                                        True, v.validity, v.reason)
            save_state(self._conn, stored, v.state, high)
            if not v.is_valid:
                record_event(self._conn, "warning", "market", f"price_{v.validity}",
                             {"price": quote.price, "reason": v.reason, "observation_id": obs_id})
            if event is not None and event.type != "new_high_pending":
                record_event(self._conn, "info", "market", event.type,
                             {"old_high": event.old_high, "new_high": event.new_high, "observation_id": obs_id})

        dd = drawdown_pct(high.market_high, quote.price) if (v.is_valid and high.market_high) else None
        return PollResult("observed", v.reason or "valid", v.validity, quote.price, high.market_high, dd,
                          event, obs_id)

    def _current_schedule(self, now: datetime) -> MarketSchedule:
        s = self._schedule
        if s is None or now - s.fetched_at > self.SCHEDULE_MAX_AGE or s.is_open(now) is None:
            s = self._source.get_schedule(self._schedule_id)
            self._schedule = s
        return s

    def _error(self, event_type: str, e: T212Error) -> PollResult:
        record_event(self._conn, "error", "market", event_type, {"error": type(e).__name__, "message": str(e)})
        return PollResult("error", f"{type(e).__name__}: {e}")
