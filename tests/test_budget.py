from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.config import load_settings
from spyi_bot.strategy.budget import Pots, allocate_month, period_of

CFG = load_settings(Path(__file__).resolve().parents[1] / "config" / "settings.toml").budget


def test_first_month_fills_both_pots():
    a = allocate_month("2026-12", Pots(D("0"), D("0")), CFG)
    assert a.after == Pots(D("45"), D("15"))
    assert a.regular_excess == 0 and a.reserve_excess == 0


def test_regular_carry_over_capped_at_90():
    a = allocate_month("2027-01", Pots(D("80"), D("0")), CFG)
    assert a.regular_added == D("10") and a.regular_excess == D("35")
    assert a.after.regular == D("90")


def test_reserve_capped_at_180():
    a = allocate_month("2027-12", Pots(D("0"), D("170")), CFG)
    assert a.reserve_added == D("10") and a.reserve_excess == D("5")
    full = allocate_month("2028-01", Pots(D("0"), D("180")), CFG)
    assert full.reserve_added == 0 and full.reserve_excess == D("15")


def test_balance_above_cap_adds_nothing():
    a = allocate_month("2027-01", Pots(D("95"), D("0")), CFG)   # e.g. cap lowered later
    assert a.regular_added == 0 and a.after.regular == D("95")


def test_reserve_reaches_cap_after_twelve_months():
    pots = Pots(D("0"), D("0"))
    for month in range(1, 13):
        pots = allocate_month(f"2027-{month:02d}", pots, CFG).after
    assert pots.reserve == D("180")


def test_negative_balance_refused():
    with pytest.raises(ValueError, match="negative"):
        allocate_month("2027-01", Pots(D("-1"), D("0")), CFG)


def test_period_uses_berlin_time():
    late_utc = datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)   # 00:30 on 1 Dec in Berlin
    assert period_of(late_utc, "Europe/Berlin") == "2026-12"
    assert period_of(late_utc, "UTC") == "2026-11"
    with pytest.raises(ValueError):
        period_of(datetime(2026, 12, 1), "Europe/Berlin")
