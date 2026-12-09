"""Ledger and decision records (spec §6-§7, milestone 7).

* Pot balances are always the Decimal sum of ledger_entries per pot (never stored, never SUM()ed in SQL).
* A month's allocation is written once (budget_periods primary key) with matching ledger entries.
* Decisions, fired tranches, simulated orders and fills are recorded here. In a dry-run database a
  purchase is a simulated order + fill with the same ledger shape a live one will have:
      reservation (−amount) → release (+amount) + execution (−actual cost)
* Live execution does not exist in v1 and is refused.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from spyi_bot.config import Settings
from spyi_bot.events import record_event
from spyi_bot.strategy.budget import MonthlyAllocation, Pots, allocate_month, period_of
from spyi_bot.strategy.engine import CycleState, Decision, Evaluation

ZERO = Decimal(0)
QTY_STEP = Decimal("0.00000001")   # simulated fills only; T212 precision is unverified (t212_api_notes)
UNRESOLVED = ("intent", "submitted", "unknown", "new", "partially_filled")


class LedgerError(Exception):
    pass


# ---- balances and monthly allocation ----

def pot_balances(conn: sqlite3.Connection) -> Pots:
    totals = {"regular": ZERO, "reserve": ZERO}
    for row in conn.execute("SELECT pot, amount FROM ledger_entries"):
        totals[row["pot"]] += row["amount"]
    return Pots(totals["regular"], totals["reserve"])


def ensure_month_allocated(conn: sqlite3.Connection, now: datetime, settings: Settings) -> MonthlyAllocation | None:
    """Allocate the current Berlin month once. Call inside a transaction. Returns None if already done."""
    period = period_of(now, settings.prices.display_timezone)
    if conn.execute("SELECT 1 FROM budget_periods WHERE period = ?", (period,)).fetchone():
        return None
    before = pot_balances(conn)
    alloc = allocate_month(period, before, settings.budget)
    b = settings.budget
    for pot, carried, added, excess, cap in (
        ("regular", before.regular, alloc.regular_added, alloc.regular_excess, b.regular_cap),
        ("reserve", before.reserve, alloc.reserve_added, alloc.reserve_excess, b.reserve_cap),
    ):
        conn.execute(
            "INSERT INTO budget_periods (period, pot, allocated, carried_in, cap, excess_unallocated, config_hash,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (period, pot, added, carried, cap, excess, settings.config_hash, now),
        )
        if added > 0:
            _ledger(conn, now, pot, "allocation", added, settings, period=period,
                    description=f"{period} allocation to {pot} pot (carried in €{carried}, cap €{cap})")
    record_event(conn, "info", "budget", "month_allocated", {
        "period": period, "regular_added": alloc.regular_added, "reserve_added": alloc.reserve_added,
        "regular_excess": alloc.regular_excess, "reserve_excess": alloc.reserve_excess,
        "regular_after": alloc.after.regular, "reserve_after": alloc.after.reserve,
    })
    return alloc


# ---- spending figures for the engine ----

@dataclass(frozen=True)
class BuyStats:
    regular_spent_today: Decimal
    last_regular_buy_at: datetime | None
    last_steep_buy_at: datetime | None
    last_bot_buy_at: datetime | None


def buy_stats(conn: sqlite3.Connection, instrument_id: int, now: datetime, tz: str) -> BuyStats:
    """Spend counts filled cost plus the full requested amount of unresolved orders (fail safe)."""
    day_start, day_end = _local_day_bounds(now, tz)
    spent = ZERO
    last_regular = last_steep = None
    rows = conn.execute(
        "SELECT o.id, o.status, o.requested_amount, o.created_at, d.pot, d.trigger_type"
        " FROM orders o JOIN decisions d ON d.id = o.decision_id WHERE o.instrument_id = ?"
        " AND o.status NOT IN ('cancelled', 'rejected')",
        (instrument_id,),
    ).fetchall()
    for r in rows:
        cost = _order_cost(conn, r["id"]) if r["status"] not in UNRESOLVED else r["requested_amount"]
        if r["pot"] == "regular":
            last_regular = _later(last_regular, r["created_at"])
            if day_start <= r["created_at"] < day_end:
                spent += cost
        else:
            last_steep = _later(last_steep, r["created_at"])
    return BuyStats(spent, last_regular, last_steep, _later(last_regular, last_steep))


def has_unresolved_order(conn: sqlite3.Connection, instrument_id: int) -> bool:
    q = f"SELECT 1 FROM orders WHERE instrument_id = ? AND status IN ({','.join('?' * len(UNRESOLVED))})"
    return conn.execute(q, (instrument_id, *UNRESOLVED)).fetchone() is not None


def instrument_created_at(conn: sqlite3.Connection, instrument_id: int) -> datetime:
    return conn.execute("SELECT created_at FROM instruments WHERE id = ?", (instrument_id,)).fetchone()[0]


# ---- dip cycles ----

def open_cycle_state(conn: sqlite3.Connection, instrument_id: int) -> CycleState | None:
    row = conn.execute(
        "SELECT id, reference_high FROM dip_cycles WHERE instrument_id = ? AND ended_at IS NULL", (instrument_id,)
    ).fetchone()
    if row is None:
        return None
    small, steep, spent = set(), set(), ZERO
    for t in conn.execute(
        "SELECT ct.kind, ct.tranche_index, d.proposed_amount FROM cycle_tranches ct"
        " JOIN decisions d ON d.id = ct.decision_id WHERE ct.dip_cycle_id = ?", (row["id"],)
    ):
        if t["kind"] == "small":
            small.add(t["tranche_index"])
            spent += t["proposed_amount"]
        else:
            steep.add(t["tranche_index"])
    return CycleState(row["id"], row["reference_high"], frozenset(small), frozenset(steep), spent)


# ---- applying an evaluation ----

@dataclass(frozen=True)
class Applied:
    cycle_id: int | None
    cycle_action: str | None
    decision_id: str | None        # recorded decision (approved, or a new rejection)
    deduplicated: bool             # rejection identical to the previous one, not recorded again
    order_id: str | None
    filled_amount: Decimal | None


def apply_evaluation(
    conn: sqlite3.Connection, settings: Settings, instrument_id: int, ev: Evaluation,
    observation_id: int | None, price: Decimal | None, now: datetime, correlation_id: str | None = None,
) -> Applied:
    """Persist cycle changes, the decision, and (dry-run) the simulated purchase. Call inside a transaction."""
    if not settings.mode.dry_run:
        raise LedgerError("v1 has no live execution; refusing to apply an evaluation outside dry-run")
    mode = conn.execute("SELECT value FROM db_meta WHERE key='mode'").fetchone()[0]
    if mode != "dry_run":
        raise LedgerError("simulated purchases may only be written to a dry-run database")

    cycle_id = _current_cycle_id(conn, instrument_id)
    if ev.cycle_action == "close" and cycle_id is not None:
        conn.execute("UPDATE dip_cycles SET ended_at = ?, end_reason = 'new_high' WHERE id = ?", (now, cycle_id))
        record_event(conn, "info", "strategy", "dip_cycle_closed", {"cycle_id": cycle_id}, correlation_id)
        cycle_id = None
    elif ev.cycle_action == "open" and cycle_id is None:
        cycle_id = conn.execute(
            "INSERT INTO dip_cycles (instrument_id, reference_high, started_at) VALUES (?,?,?)",
            (instrument_id, ev.cycle.reference_high, now),
        ).lastrowid
        record_event(conn, "info", "strategy", "dip_cycle_opened",
                     {"cycle_id": cycle_id, "reference_high": ev.cycle.reference_high,
                      "drawdown_pct": ev.drawdown_pct}, correlation_id)

    d = ev.decision
    if d is None:
        return Applied(cycle_id, ev.cycle_action, None, False, None, None)

    d_cycle = cycle_id if d.trigger in ("small_dip", "steep_dip") else None
    if not d.approved and _same_as_last_rejection(conn, instrument_id, d, d_cycle):
        return Applied(cycle_id, ev.cycle_action, None, True, None, None)

    decision_id = _insert_decision(conn, instrument_id, d, d_cycle, observation_id, now)
    record_event(conn, "info" if d.approved else "debug", "strategy",
                 "decision_approved" if d.approved else "decision_rejected",
                 {"decision_id": decision_id, "summary": d.explain()}, correlation_id)
    if not d.approved:
        return Applied(cycle_id, ev.cycle_action, decision_id, False, None, None)

    if d_cycle is not None:
        conn.execute("INSERT INTO cycle_tranches (dip_cycle_id, kind, tranche_index, decision_id, fired_at)"
                     " VALUES (?,?,?,?,?)",
                     (d_cycle, "steep" if d.trigger == "steep_dip" else "small", d.tranche_index, decision_id, now))
    if price is None or price <= 0:
        raise LedgerError("approved decision without a usable price")
    order_id, cost = _simulate_purchase(conn, settings, instrument_id, decision_id, d, price, now, correlation_id)
    return Applied(cycle_id, ev.cycle_action, decision_id, False, order_id, cost)


# ---- internals ----

def _simulate_purchase(conn, settings, instrument_id, decision_id, d: Decision, price, now, correlation_id):
    order_id = str(uuid.uuid4())
    quantity = (d.amount / price).quantize(QTY_STEP, rounding=ROUND_DOWN)
    cost = d.amount   # simulation: fills exactly at the decision price, no fees (real fills will differ)
    conn.execute(
        "INSERT INTO orders (id, decision_id, instrument_id, requested_amount, requested_quantity, order_type,"
        " status, created_at, submitted_at, last_broker_update_at, details_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (order_id, decision_id, instrument_id, d.amount, quantity, "market", "simulated", now, now, now,
         json.dumps({"simulated": True, "price": str(price)})),
    )
    _ledger(conn, now, d.pot, "reservation", -d.amount, settings, decision_id=decision_id, order_id=order_id,
            description=f"reserve €{d.amount} for simulated order")
    exec_id = conn.execute(
        "INSERT INTO executions (broker_fill_id, order_id, executed_at, quantity, price, fees, total_cost, currency,"
        " source_ref, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"sim-{order_id}", order_id, now, quantity, price, ZERO, cost, settings.instrument.currency,
         "dry-run simulation", now),
    ).lastrowid
    _ledger(conn, now, d.pot, "release", d.amount, settings, decision_id=decision_id, order_id=order_id,
            description="release reservation on fill")
    _ledger(conn, now, d.pot, "execution", -cost, settings, decision_id=decision_id, order_id=order_id,
            execution_id=exec_id, description=f"simulated buy {quantity} @ €{price}")
    conn.execute(
        "UPDATE strategy_state SET last_bot_buy_at = ?, last_execution_price = ?, state_version = state_version + 1,"
        " updated_at = ? WHERE instrument_id = ?",
        (now, price, now, instrument_id),
    )
    record_event(conn, "info", "execution", "simulated_fill",
                 {"order_id": order_id, "amount": d.amount, "quantity": quantity, "price": price,
                  "pot": d.pot, "trigger": d.trigger}, correlation_id)
    return order_id, cost


def _insert_decision(conn, instrument_id, d: Decision, cycle_id, observation_id, now) -> str:
    decision_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO decisions (id, created_at, instrument_id, trigger_type, pot, dip_cycle_id, tranche_index,"
        " price_observation_id, price, market_high, drawdown_pct, proposed_amount, pot_balance_before,"
        " pot_balance_after, checks_json, outcome, rejection_reason, config_hash)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (decision_id, now, instrument_id, d.trigger, d.pot, cycle_id,
         d.tranche_index if cycle_id is not None else None, observation_id, d.price, d.market_high,
         d.drawdown_pct, d.amount, d.pot_balance_before, d.pot_balance_after,
         json.dumps([{"check": c.name, "passed": c.passed, "detail": c.detail} for c in d.checks],
                    ensure_ascii=False),
         "approved" if d.approved else "rejected", d.rejection_reason, d.config_hash),
    )
    return decision_id


def _same_as_last_rejection(conn, instrument_id, d: Decision, cycle_id) -> bool:
    """Skip a rejection if the latest decision for this trigger/tranche/cycle failed the same check."""
    row = conn.execute(
        "SELECT outcome, rejection_reason FROM decisions WHERE instrument_id = ? AND trigger_type = ?"
        " AND dip_cycle_id IS ? AND tranche_index IS ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (instrument_id, d.trigger, cycle_id, d.tranche_index if cycle_id is not None else None),
    ).fetchone()
    if row is None or row["outcome"] != "rejected":
        return False
    return _check_name(row["rejection_reason"]) == _check_name(d.rejection_reason)


def _check_name(reason: str | None) -> str:
    return (reason or "").split(":", 1)[0]


def _current_cycle_id(conn, instrument_id) -> int | None:
    row = conn.execute("SELECT id FROM dip_cycles WHERE instrument_id = ? AND ended_at IS NULL",
                       (instrument_id,)).fetchone()
    return row["id"] if row else None


def _ledger(conn, now, pot, entry_type, amount: Decimal, settings, *, description, period=None,
            decision_id=None, order_id=None, execution_id=None) -> int:
    return conn.execute(
        "INSERT INTO ledger_entries (created_at, pot, entry_type, amount, currency, period, decision_id, order_id,"
        " execution_id, description) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (now, pot, entry_type, amount, settings.instrument.currency, period, decision_id, order_id, execution_id,
         description),
    ).lastrowid


def _order_cost(conn, order_id) -> Decimal:
    total = ZERO
    for r in conn.execute("SELECT total_cost FROM executions WHERE order_id = ?", (order_id,)):
        total += r["total_cost"]
    return total


def _local_day_bounds(now: datetime, tz: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(tz)
    local_date = now.astimezone(zone).date()
    start = datetime.combine(local_date, time(0), tzinfo=zone)
    return start, datetime.combine(local_date + timedelta(days=1), time(0), tzinfo=zone)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)
