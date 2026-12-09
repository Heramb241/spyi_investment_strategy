from decimal import Decimal
from pathlib import Path

import pytest

from spyi_bot.config import ConfigError, load_settings, parse_settings

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"


@pytest.fixture
def base_text() -> str:
    return REPO_CONFIG.read_text(encoding="utf-8")


def test_repo_config_is_valid():
    s = load_settings(REPO_CONFIG)
    assert s.mode.dry_run is True and s.mode.live_trading is False
    assert s.instrument.ticker == "SPYId_EQ"
    assert s.instrument.isin == "IE00B3YLTY66"
    assert s.budget.regular_monthly == Decimal("45")
    assert s.budget.reserve_monthly == Decimal("15")


def test_money_and_percent_are_decimal_not_float(base_text):
    s = parse_settings(base_text)
    values = [
        s.budget.monthly_allocation,
        s.small_dips.tranches[0].amount,
        s.prices.max_jump_pct,
        s.steep_dips.tranches[0].reserve_fraction,
    ]
    assert all(isinstance(v, Decimal) for v in values)
    assert s.steep_dips.tranches[0].reserve_fraction == Decimal("0.25")


def test_config_hash_is_stable_and_sensitive(base_text):
    a = parse_settings(base_text).config_hash
    assert a == parse_settings(base_text).config_hash
    changed = base_text.replace("days_without_buy = 7", "days_without_buy = 8")
    assert parse_settings(changed).config_hash != a


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("live_trading = false", "live_trading = true", "dry-run only"),
        ("dry_run = true", "dry_run = false", "dry-run only"),
        ("[fallback]\n", "[fallback]\nsurprise = 1\n", "Extra inputs"),
        ("reserve_monthly = 15", "reserve_monthly = 20", "must equal monthly_allocation"),
        ("regular_cap = 90", "regular_cap = 40", "regular_cap"),
        ("{ drawdown_pct = 2, amount = 5 }", "{ drawdown_pct = 0.5, amount = 5 }", "strictly ascending"),
        ("{ drawdown_pct = 3, amount = 5 }", "{ drawdown_pct = 3, amount = 6 }", "max_spend_per_cycle"),
        ("max_spend_per_cycle = 15", "max_spend_per_cycle = 30", None),  # valid: cap above sum
        ("{ drawdown_pct = 5, reserve_fraction", "{ drawdown_pct = 3, reserve_fraction", "deeper"),
        ("reserve_fraction = 0.50", "reserve_fraction = 1.5", "reserve_fraction"),
        ('currency = "EUR"', 'currency = "GBX"', "currency"),
        ('isin = "IE00B3YLTY66"', 'isin = "SPYI"', "isin"),
        ("amount = 15\n", "amount = 20\n", "fallback.amount exceeds"),
        ("max_order = 100", "max_order = 500", "steep_dips.max_order exceeds"),
        ('display_timezone = "Europe/Berlin"', 'display_timezone = "Mars/Olympus"', "unknown timezone"),
        ("stale_after_minutes = 60", "stale_after_minutes = 2", "stale_after_minutes"),
        ("amount = 5 }", "amount = -5 }", "greater than 0"),
    ],
)
def test_contradictory_or_unknown_settings(base_text, old, new, message):
    assert old in base_text, f"test setup: {old!r} not in config"
    text = base_text.replace(old, new, 1)
    if message is None:
        parse_settings(text)
        return
    with pytest.raises(ConfigError, match=message):
        parse_settings(text)


def test_initial_market_high_is_optional_decimal(base_text):
    assert parse_settings(base_text).prices.initial_market_high is None
    s = parse_settings(base_text.replace("# initial_market_high = 11.80", "initial_market_high = 11.80"))
    assert s.prices.initial_market_high == Decimal("11.80")
    with pytest.raises(ConfigError, match="initial_market_high"):
        parse_settings(base_text.replace("# initial_market_high = 11.80", "initial_market_high = -1"))


def test_external_price_settings_no_longer_accepted(base_text):
    text = base_text.replace("max_jump_pct = 3.0", "max_jump_pct = 3.0\nmax_external_deviation_pct = 1.0")
    with pytest.raises(ConfigError, match="max_external_deviation_pct"):
        parse_settings(text)


def test_missing_section_rejected(base_text):
    text = base_text.split("[steep_dips]")[0]
    with pytest.raises(ConfigError, match="steep_dips"):
        parse_settings(text)


def test_bad_toml_rejected():
    with pytest.raises(ConfigError, match="invalid TOML"):
        parse_settings("[mode\n")


def test_missing_file_rejected(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_settings(tmp_path / "nope.toml")
