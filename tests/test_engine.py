"""Every strategy rule and state transition of the decision engine (docs/formulas.md §4-§8)."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.config import parse_settings
from spyi_bot.strategy.engine import CycleState, Observation, Snapshot, evaluate

CONFIG_TEXT = (Path(__file__).resolve().parents[1] / "config" / "settings.toml").read_text(encoding="utf-8")
CFG = parse_settings(CONFIG_TEXT)
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
HIGH = D("11.80")


def price_at(dd_pct: str) -> D:
    """Price giving exactly this drawdown from HIGH."""
    return HIGH * (1 - D(dd_pct) / 100)


def obs(*drawdowns, valid=True, gap_min=5):
    n = len(drawdowns)
    return tuple(Observation(NOW - timedelta(minutes=gap_min * (n - 1 - i)), price_at(d), valid)
                 for i, d in enumerate(drawdowns))


def snap(**kw) -> Snapshot:
    base = dict(
        now=NOW, ticker="SPYId_EQ", enabled=True, paused=False, broker_healthy=True,
        market_open=True, observations=obs("0.2", "0.2"), market_high=HIGH, new_high_confirmed=False,
        cycle=None, regular_pot=D("45"), reserve_pot=D("15"), regular_spent_today=D("0"),
        last_regular_buy_at=None, last_steep_buy_at=None, fallback_reference_at=NOW - timedelta(days=1),
        available_cash=D("500"), unresolved_order=False,
    )
    base.update(kw)
    return Snapshot(**base)


def cycle(fired_small=(), fired_steep=(), spent="0"):
    return CycleState(7, HIGH, frozenset(fired_small), frozenset(fired_steep), D(spent))


def check(decision, name):
    return next(c for c in decision.checks if c.name == name)


# ---- nothing to do ----

def test_no_dip_no_decision():
    e = evaluate(snap(), CFG)
    assert e.decision is None and e.cycle_action is None and e.cycle is None


def test_no_market_high_no_dip_decision():
    e = evaluate(snap(market_high=None, observations=obs("2", "2")), CFG)
    assert e.decision is None and e.drawdown_pct is None


def test_price_above_high_nothing():
    e = evaluate(snap(observations=obs("-1", "-1")), CFG)
    assert e.decision is None and e.drawdown_pct < 0


# ---- dip cycle ----

def test_confirmed_first_threshold_opens_cycle_and_buys_tranche_1():
    e = evaluate(snap(observations=obs("1.5", "1.5")), CFG)
    assert e.cycle_action == "open" and e.cycle.reference_high == HIGH and e.cycle.cycle_id is None
    d = e.decision
    assert d.approved and d.trigger == "small_dip" and d.tranche_index == 0
    assert d.amount == D("5") and d.pot_balance_before == D("45") and d.pot_balance_after == D("40")
    assert d.config_hash == CFG.config_hash


def test_single_observation_does_not_open_cycle():
    e = evaluate(snap(observations=obs("1.5")), CFG)
    assert e.cycle_action is None and e.decision is None


def test_unconfirmed_dip_in_open_cycle_is_rejected():
    e = evaluate(snap(observations=obs("0.5", "2.5"), cycle=cycle(fired_small=[0])), CFG)
    d = e.decision
    assert not d.approved and d.rejection_reason.startswith("price_confirmed")


def test_invalid_observation_breaks_confirmation():
    o = obs("2.5", "2.5")
    o = (replace(o[0], valid=False), o[1])
    d = evaluate(snap(observations=o, cycle=cycle(fired_small=[0])), CFG).decision
    assert not d.approved and "invalid" in check(d, "price_confirmed").detail


def test_confirming_polls_too_close():
    d = evaluate(snap(observations=obs("2.5", "2.5", gap_min=1), cycle=cycle(fired_small=[0])), CFG).decision
    assert not d.approved and "closer than" in d.rejection_reason


def test_new_high_closes_cycle():
    e = evaluate(snap(observations=obs("0", "0"), new_high_confirmed=True, cycle=cycle([0, 1])), CFG)
    assert e.cycle_action == "close" and e.cycle is None and e.decision is None


def test_cycle_not_reset_by_purchase_or_recovery_below_high():
    # Price recovers to -0.5% but no new high: cycle stays, fired tranches stay fired.
    e = evaluate(snap(observations=obs("0.5", "0.5"), cycle=cycle([0])), CFG)
    assert e.cycle_action is None and e.cycle.fired_small == frozenset({0})


# ---- small tranches ----

def test_each_tranche_fires_once_per_cycle():
    e = evaluate(snap(observations=obs("1.5", "1.5"), cycle=cycle([0])), CFG)
    assert e.decision is None   # tranche 1 fired, tranche 2 not reached


def test_catch_up_fires_lowest_unfired():
    e = evaluate(snap(observations=obs("3.2", "3.2"), cycle=cycle([0])), CFG)
    assert e.decision.approved and e.decision.tranche_index == 1


def test_catch_up_needs_threshold_still_met():
    e = evaluate(snap(observations=obs("1.9", "1.9"), cycle=cycle([0])), CFG)
    assert e.decision is None


def test_all_small_tranches_fired_nothing_more():
    e = evaluate(snap(observations=obs("4", "4"), cycle=cycle([0, 1, 2])), CFG)
    assert e.decision is None


def test_cycle_spend_cap():
    d = evaluate(snap(observations=obs("2.5", "2.5"), cycle=cycle([0], spent="15")), CFG).decision
    assert not d.approved and d.rejection_reason.startswith("max_cycle")


def test_amount_never_shrunk_to_fit_pot():
    d = evaluate(snap(observations=obs("1.5", "1.5"), regular_pot=D("3")), CFG).decision
    assert not d.approved and d.amount == D("5") and d.rejection_reason.startswith("pot_budget")
    assert d.pot_balance_after == D("3")


# ---- limits and system checks ----

@pytest.mark.parametrize(("override", "reason"), [
    (dict(paused=True), "system_enabled"),
    (dict(enabled=False), "system_enabled"),
    (dict(ticker="SPYIl_EQ"), "instrument_allowlisted"),
    (dict(broker_healthy=False), "broker_healthy"),
    (dict(market_open=False), "market_open"),
    (dict(unresolved_order=True), "no_unresolved_order"),
    (dict(available_cash=None), "broker_cash"),
    (dict(available_cash=D("4.99")), "broker_cash"),
    (dict(regular_spent_today=D("15")), "max_daily"),
    (dict(last_regular_buy_at=NOW - timedelta(hours=11, minutes=59)), "spacing"),
])
def test_each_check_blocks(override, reason):
    d = evaluate(snap(observations=obs("1.5", "1.5"), **override), CFG).decision
    assert not d.approved and d.rejection_reason.startswith(reason)


def test_spacing_exactly_12h_ok():
    d = evaluate(snap(observations=obs("1.5", "1.5"), last_regular_buy_at=NOW - timedelta(hours=12)), CFG).decision
    assert d.approved


def test_checks_recorded_in_spec_order():
    d = evaluate(snap(observations=obs("1.5", "1.5")), CFG).decision
    names = [c.name for c in d.checks]
    assert names[:8] == ["system_enabled", "instrument_allowlisted", "broker_healthy", "price_valid",
                         "market_open", "no_unresolved_order", "trigger_not_fired", "price_confirmed"]
    assert all(c.passed for c in d.checks)
    assert "APPROVED" in d.explain()


def test_invalid_current_price_means_no_dip_decision():
    e = evaluate(snap(observations=obs("2", "2", valid=False), cycle=cycle()), CFG)
    assert e.decision is None and e.drawdown_pct is None


# ---- steep dips ----

def test_steep_tranche_1_takes_25pct_of_reserve_and_has_priority():
    e = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("180")), CFG)
    d = e.decision
    assert d.approved and d.trigger == "steep_dip" and d.tranche_index == 0 and d.pot == "reserve"
    assert d.amount == D("45.00") and d.pot_balance_after == D("135.00")
    assert e.cycle_action == "open"


def test_steep_tranche_2_takes_half_of_remaining():
    d = evaluate(snap(observations=obs("10.5", "10.5"), reserve_pot=D("135"), cycle=cycle([0, 1, 2], [0])),
                 CFG).decision
    assert d.approved and d.tranche_index == 1 and d.amount == D("67.50")


def test_steep_amount_rounds_down_to_cents():
    d = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("15.03")), CFG).decision
    assert d.amount == D("3.75")   # 25% of 15.03 = 3.7575 → 3.75


def test_steep_capped_by_its_own_max_order():
    cfg = parse_settings(CONFIG_TEXT.replace("max_order = 100", "max_order = 40"))
    d = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("180")), cfg).decision
    assert d.amount == D("40")


def test_steep_exempt_from_regular_daily_cap_and_spacing():
    d = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("180"), regular_spent_today=D("15"),
                      last_regular_buy_at=NOW - timedelta(hours=1)), CFG).decision
    assert d.approved and d.trigger == "steep_dip"


def test_empty_reserve_falls_through_to_small_tranche():
    e = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("0")), CFG)
    assert e.decision.approved and e.decision.trigger == "small_dip"
    assert e.rejected[0].trigger == "steep_dip" and e.rejected[0].rejection_reason.startswith("amount_positive")


def test_steep_spacing_against_previous_steep_buy():
    e = evaluate(snap(observations=obs("10.5", "10.5"), reserve_pot=D("135"), cycle=cycle([0, 1, 2], [0]),
                      last_steep_buy_at=NOW - timedelta(hours=2)), CFG)
    assert e.decision is not None and not e.decision.approved
    assert e.decision.rejection_reason.startswith("spacing")


def test_steep_fires_once_per_cycle():
    e = evaluate(snap(observations=obs("6", "6"), reserve_pot=D("135"), cycle=cycle([0, 1, 2], [0])), CFG)
    assert e.decision is None


def test_only_one_purchase_per_poll():
    e = evaluate(snap(observations=obs("5.5", "5.5"), reserve_pot=D("180"),
                      fallback_reference_at=NOW - timedelta(days=8)), CFG)
    assert e.decision.trigger == "steep_dip" and e.decision.approved
    assert all(not d.approved for d in e.rejected)


# ---- 7-day fallback ----

def test_fallback_after_seven_days():
    d = evaluate(snap(fallback_reference_at=NOW - timedelta(days=7)), CFG).decision
    assert d.approved and d.trigger == "fallback" and d.amount == D("15") and d.pot == "regular"


def test_no_fallback_before_seven_days():
    assert evaluate(snap(fallback_reference_at=NOW - timedelta(days=6, hours=23)), CFG).decision is None


def test_fallback_needs_regular_pot():
    d = evaluate(snap(fallback_reference_at=NOW - timedelta(days=8), regular_pot=D("10")), CFG).decision
    assert not d.approved and d.rejection_reason.startswith("pot_budget")


def test_fallback_needs_market_open_and_valid_price():
    d = evaluate(snap(fallback_reference_at=NOW - timedelta(days=8), market_open=False), CFG).decision
    assert not d.approved and d.rejection_reason.startswith("market_open")
    d = evaluate(snap(fallback_reference_at=NOW - timedelta(days=8), observations=obs("0", "0", valid=False)),
                 CFG).decision
    assert not d.approved and d.rejection_reason.startswith("price_valid")


def test_fallback_respects_daily_cap():
    d = evaluate(snap(fallback_reference_at=NOW - timedelta(days=8), regular_spent_today=D("5")), CFG).decision
    assert not d.approved and d.rejection_reason.startswith("max_daily")


def test_dip_has_priority_over_fallback():
    d = evaluate(snap(observations=obs("1.5", "1.5"), fallback_reference_at=NOW - timedelta(days=8)), CFG).decision
    assert d.trigger == "small_dip"


def test_fallback_disabled():
    cfg = parse_settings(CONFIG_TEXT.replace("enabled = true", "enabled = false"))
    assert evaluate(snap(fallback_reference_at=NOW - timedelta(days=30)), cfg).decision is None
