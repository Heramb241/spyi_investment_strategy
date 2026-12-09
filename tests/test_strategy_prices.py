"""Pure logic: formulas, price validation, market high."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from spyi_bot.strategy.formulas import change_pct, drawdown_pct, round_down_cents, trigger_price
from spyi_bot.strategy.market_high import HighRules, HighState, update_high
from spyi_bot.strategy.price_validation import PriceTrackState, ValidationRules, validate_price

T0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)   # session open
RULES = ValidationRules(stale_after=timedelta(minutes=60), max_jump_pct=D("3"))
HRULES = HighRules(confirmations=2, min_gap=timedelta(seconds=240))


def at(minutes):
    return T0 + timedelta(minutes=minutes)


# ---- formulas (docs/formulas.md worked example) ----

def test_drawdown_worked_example():
    assert round(drawdown_pct(D("11.80"), D("11.518")), 2) == D("2.39")


@pytest.mark.parametrize(("theta", "price"), [
    ("1", "11.682"), ("2", "11.564"), ("3", "11.446"), ("5", "11.210"), ("10", "10.620"),
])
def test_trigger_prices(theta, price):
    assert trigger_price(D("11.80"), D(theta)) == D(price)


def test_drawdown_negative_above_high_and_zero_high_rejected():
    assert drawdown_pct(D("10"), D("10.5")) == D("-5")
    with pytest.raises(ValueError):
        drawdown_pct(D("0"), D("1"))


def test_change_and_rounding():
    assert change_pct(D("103"), D("100")) == D("3")
    assert round_down_cents(D("67.499")) == D("67.49")
    assert round_down_cents(D("45")) == D("45.00")


# ---- validation ----

def v(price, minute, state=PriceTrackState(), market_open=True, session_start=T0):
    return validate_price(D(price), at(minute), market_open, session_start, state, RULES)


def test_first_price_valid():
    r = v("11.50", 0)
    assert r.is_valid and r.state.last_valid_price == D("11.50")


def test_closed_and_unknown_market_never_valid():
    assert v("11.50", 0, market_open=False).validity == "market_closed"
    r = v("11.50", 0, market_open=None)
    assert r.validity == "market_closed" and "unknown" in r.reason


@pytest.mark.parametrize("price", ["0", "-1", "NaN"])
def test_malformed(price):
    assert v(price, 0).validity == "malformed"


def test_stale_after_window_unchanged():
    s = v("11.50", 0).state
    s = v("11.50", 30, s).state
    assert v("11.50", 60, s).is_valid            # exactly at the window: still ok
    r = v("11.50", 61, s)
    assert r.validity == "stale" and "61 min" in r.reason


def test_price_change_resets_stale_clock():
    s = v("11.50", 0).state
    s = v("11.51", 50, s).state
    assert v("11.51", 100, s).is_valid            # 50 min since change


def test_yesterdays_close_not_stale_at_open():
    # Last seen yesterday at the same price; staleness counts from today's session start.
    yesterday = PriceTrackState(last_valid_price=D("11.50"), last_valid_at=T0 - timedelta(hours=16),
                                last_seen_price=D("11.50"), unchanged_since=T0 - timedelta(hours=16))
    assert v("11.50", 5, yesterday).is_valid
    assert v("11.50", 61, yesterday).validity == "stale"


def test_jump_held_then_confirmed():
    s = v("11.50", 0).state
    r1 = v("11.00", 5, s)                         # -4.3%: held
    assert r1.validity == "mismatch" and r1.state.jump_candidate == D("11.00")
    assert r1.state.last_valid_price == D("11.50")
    r2 = v("10.98", 10, r1.state)                 # near the jumped level: accepted
    assert r2.is_valid and r2.state.last_valid_price == D("10.98") and r2.state.jump_candidate is None


def test_jump_glitch_discarded():
    s = v("11.50", 0).state
    r1 = v("12.50", 5, s)                         # glitch
    r2 = v("11.51", 10, r1.state)                 # back to normal
    assert r2.is_valid and r2.state.jump_candidate is None


def test_jump_within_limit_ok():
    s = v("11.50", 0).state
    assert v("11.85", 5, s).validity == "mismatch"   # +3.04%: held
    assert v("11.845", 5, s).is_valid               # exactly +3%: allowed


# ---- market high ----

def h(state, price, minute, valid=True):
    return update_high(state, D(price), at(minute), valid, HRULES)


def test_first_valid_price_initializes_high():
    s, ev = h(HighState(), "11.50", 0)
    assert s.market_high == D("11.50") and ev.type == "initialized"


def test_invalid_price_never_initializes():
    s, ev = h(HighState(), "11.50", 0, valid=False)
    assert s.market_high is None and ev is None


def test_new_high_needs_two_polls_and_uses_lower():
    s, _ = h(HighState(), "11.50", 0)
    s, ev = h(s, "11.60", 5)
    assert ev.type == "new_high_pending" and s.market_high == D("11.50")
    s, ev = h(s, "11.58", 10)
    assert ev.type == "new_high_confirmed" and s.market_high == D("11.58") and ev.old_high == D("11.50")
    assert s.pending_count == 0


def test_dip_between_resets_streak():
    s, _ = h(HighState(), "11.50", 0)
    s, _ = h(s, "11.60", 5)
    s, ev = h(s, "11.49", 10)
    assert ev is None and s.pending_count == 0
    s, ev = h(s, "11.60", 15)
    assert ev.type == "new_high_pending"


def test_invalid_poll_resets_streak():
    s, _ = h(HighState(), "11.50", 0)
    s, _ = h(s, "11.60", 5)
    s, _ = h(s, "11.60", 10, valid=False)
    assert s.pending_count == 0


def test_polls_too_close_do_not_count():
    s, _ = h(HighState(), "11.50", 0)
    s, _ = h(s, "11.60", 5)
    s, ev = h(s, "11.61", 7)                      # 2 min later < 4 min gap
    assert ev is None and s.pending_count == 1
    s, ev = h(s, "11.61", 10)
    assert ev.type == "new_high_confirmed"


def test_high_never_lowers():
    s, _ = h(HighState(), "11.50", 0)
    for i, p in enumerate(["11.00", "10.00", "9.00"]):
        s, _ = h(s, p, 5 * (i + 1))
    assert s.market_high == D("11.50")


def test_single_confirmation_config():
    s, _ = h(HighState(), "11.50", 0)
    s, ev = update_high(s, D("11.60"), at(5), True, HighRules(1, timedelta(0)))
    assert ev.type == "new_high_confirmed" and s.market_high == D("11.60")
