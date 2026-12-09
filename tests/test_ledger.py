"""Ledger, decision recording, dip cycles and simulated purchases on a real temporary database."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.config import parse_settings
from spyi_bot.db import connect, transaction
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.ledger import (
    LedgerError,
    apply_evaluation,
    buy_stats,
    ensure_month_allocated,
    has_unresolved_order,
    open_cycle_state,
    pot_balances,
)
from spyi_bot.strategy.engine import CycleState, Observation, Snapshot, evaluate

CONFIG_TEXT = (Path(__file__).resolve().parents[1] / "config" / "settings.toml").read_text(encoding="utf-8")
CFG = parse_settings(CONFIG_TEXT)
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
HIGH = D("11.80")
TZ = "Europe/Berlin"


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "l.db", "dry_run")
    iid = ensure_instrument(conn, CFG)
    with transaction(conn):
        ensure_month_allocated(conn, NOW, CFG)
    yield conn, iid
    conn.close()


def price_at(dd):
    return HIGH * (1 - D(dd) / 100)


def snapshot(conn, iid, now, dd, *, fallback_ref=None):
    pots = pot_balances(conn)
    stats = buy_stats(conn, iid, now, TZ)
    obs = (Observation(now - timedelta(minutes=5), price_at(dd), True), Observation(now, price_at(dd), True))
    return Snapshot(
        now=now, ticker="SPYId_EQ", enabled=True, paused=False, broker_healthy=True, market_open=True,
        observations=obs, market_high=HIGH, new_high_confirmed=False, cycle=open_cycle_state(conn, iid),
        regular_pot=pots.regular, reserve_pot=pots.reserve, regular_spent_today=stats.regular_spent_today,
        last_regular_buy_at=stats.last_regular_buy_at, last_steep_buy_at=stats.last_steep_buy_at,
        fallback_reference_at=fallback_ref or stats.last_bot_buy_at or now - timedelta(days=1),
        available_cash=D("500"), unresolved_order=has_unresolved_order(conn, iid),
    )


def step(conn, iid, now, dd, **kw):
    s = snapshot(conn, iid, now, dd, **kw)
    ev = evaluate(s, CFG)
    with transaction(conn):
        return ev, apply_evaluation(conn, CFG, iid, ev, None, s.observations[-1].price, now)


def count(conn, table, where="1=1"):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


# ---- monthly allocation ----

def test_first_month_allocated_once(db):
    conn, _ = db
    assert pot_balances(conn).regular == D("45") and pot_balances(conn).reserve == D("15")
    with transaction(conn):
        assert ensure_month_allocated(conn, NOW + timedelta(days=5), CFG) is None
    assert count(conn, "ledger_entries", "entry_type='allocation'") == 2
    assert count(conn, "budget_periods") == 2


def test_next_month_carries_over_and_caps(db):
    conn, _ = db
    with transaction(conn):
        a = ensure_month_allocated(conn, datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc), CFG)
        b = ensure_month_allocated(conn, datetime(2027, 2, 1, 0, 30, tzinfo=timezone.utc), CFG)
    assert a.period == "2027-01" and a.after.regular == D("90") and a.regular_excess == 0
    assert b.regular_added == 0 and b.regular_excess == D("45")
    assert pot_balances(conn) == type(pot_balances(conn))(D("90"), D("45"))
    row = conn.execute("SELECT excess_unallocated, carried_in FROM budget_periods WHERE period='2027-02'"
                       " AND pot='regular'").fetchone()
    assert row["excess_unallocated"] == D("45") and row["carried_in"] == D("90")


def test_month_follows_berlin_time(db):
    conn, _ = db
    with transaction(conn):
        a = ensure_month_allocated(conn, datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc), CFG)
    assert a.period == "2027-01"   # already 1 Jan in Berlin


# ---- dip purchase end to end ----

def test_dip_opens_cycle_records_decision_and_simulated_fill(db):
    conn, iid = db
    ev, applied = step(conn, iid, NOW, "1.5")
    assert applied.cycle_action == "open" and applied.cycle_id is not None
    assert applied.order_id and applied.filled_amount == D("5")
    assert pot_balances(conn).regular == D("40")
    order = conn.execute("SELECT status, requested_quantity FROM orders").fetchone()
    assert order["status"] == "simulated"
    assert order["requested_quantity"] == (D("5") / price_at("1.5")).quantize(D("0.00000001"), rounding="ROUND_DOWN")
    types = [r[0] for r in conn.execute("SELECT entry_type FROM ledger_entries WHERE order_id IS NOT NULL ORDER BY id")]
    assert types == ["reservation", "release", "execution"]
    dec = conn.execute("SELECT outcome, trigger_type, dip_cycle_id, tranche_index, checks_json FROM decisions").fetchone()
    assert dec["outcome"] == "approved" and dec["tranche_index"] == 0 and dec["dip_cycle_id"] == applied.cycle_id
    assert '"system_enabled"' in dec["checks_json"]
    state = open_cycle_state(conn, iid)
    assert state.fired_small == frozenset({0}) and state.small_spent == D("5")
    last = conn.execute("SELECT last_bot_buy_at, last_execution_price FROM strategy_state").fetchone()
    assert last["last_bot_buy_at"] == NOW and last["last_execution_price"] == price_at("1.5")


def test_same_tranche_never_fires_twice_after_restart(db):
    conn, iid = db
    step(conn, iid, NOW, "1.5")
    ev, applied = step(conn, iid, NOW + timedelta(hours=13), "1.5")   # state rebuilt from the database
    assert ev.decision is None and applied.order_id is None
    assert count(conn, "orders") == 1


def test_spacing_and_daily_cap_come_from_recorded_buys(db):
    conn, iid = db
    step(conn, iid, NOW, "1.5")
    stats = buy_stats(conn, iid, NOW + timedelta(minutes=10), TZ)
    assert stats.regular_spent_today == D("5") and stats.last_regular_buy_at == NOW
    ev, applied = step(conn, iid, NOW + timedelta(hours=1), "2.5")   # tranche 2 but within 12 h
    assert not ev.decision.approved and ev.decision.rejection_reason.startswith("spacing")
    assert applied.decision_id is not None


def test_repeated_rejection_recorded_once(db):
    conn, iid = db
    step(conn, iid, NOW, "1.5")
    for minutes in (60, 65, 70):
        step(conn, iid, NOW + timedelta(minutes=minutes), "2.5")
    assert count(conn, "decisions", "outcome='rejected'") == 1
    ev, applied = step(conn, iid, NOW + timedelta(hours=13), "2.5")   # spacing passed: approved
    assert ev.decision.approved and applied.order_id


def test_new_high_closes_cycle(db):
    conn, iid = db
    _, applied = step(conn, iid, NOW, "1.5")
    s = snapshot(conn, iid, NOW + timedelta(hours=1), "0")
    s = Snapshot(**{**s.__dict__, "new_high_confirmed": True})
    ev = evaluate(s, CFG)
    with transaction(conn):
        a = apply_evaluation(conn, CFG, iid, ev, None, s.observations[-1].price, s.now)
    assert a.cycle_action == "close" and open_cycle_state(conn, iid) is None
    assert conn.execute("SELECT end_reason FROM dip_cycles WHERE id=?", (applied.cycle_id,)).fetchone()[0] == "new_high"


def test_steep_buy_uses_reserve_pot(db):
    conn, iid = db
    ev, applied = step(conn, iid, NOW, "5.5")
    assert ev.decision.trigger == "steep_dip" and applied.filled_amount == D("3.75")   # 25% of €15
    assert pot_balances(conn).reserve == D("11.25") and pot_balances(conn).regular == D("45")
    stats = buy_stats(conn, iid, NOW, TZ)
    assert stats.last_steep_buy_at == NOW and stats.regular_spent_today == 0


def test_fallback_purchase_and_timer(db):
    conn, iid = db
    ev, applied = step(conn, iid, NOW, "0.2", fallback_ref=NOW - timedelta(days=7))
    assert ev.decision.trigger == "fallback" and applied.filled_amount == D("15")
    dec = conn.execute("SELECT dip_cycle_id, tranche_index FROM decisions").fetchone()
    assert dec["dip_cycle_id"] is None and dec["tranche_index"] is None
    assert buy_stats(conn, iid, NOW, TZ).last_bot_buy_at == NOW


def test_ledger_rows_cannot_be_changed_after_purchase(db):
    conn, iid = db
    step(conn, iid, NOW, "1.5")
    with pytest.raises(Exception, match="append-only"):
        conn.execute("DELETE FROM ledger_entries")


# ---- refusals ----

def test_refuses_outside_dry_run(db):
    conn, iid = db
    live_cfg = CFG.model_copy(update={"mode": CFG.mode.model_copy(update={"dry_run": False})})
    ev = evaluate(snapshot(conn, iid, NOW, "1.5"), CFG)
    with pytest.raises(LedgerError, match="no live execution"):
        apply_evaluation(conn, live_cfg, iid, ev, None, price_at("1.5"), NOW)


def test_unresolved_order_detected(db):
    conn, iid = db
    step(conn, iid, NOW, "1.5")
    assert has_unresolved_order(conn, iid) is False   # simulated orders are resolved
