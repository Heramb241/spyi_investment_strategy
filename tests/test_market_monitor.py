"""MarketMonitor with a fake Trading 212 source and a real (temporary) SQLite database."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.adapters.schedule import MarketEvent, MarketSchedule
from spyi_bot.adapters.t212 import PositionPrice, T212Unavailable
from spyi_bot.config import load_settings, parse_settings
from spyi_bot.db import connect
from spyi_bot.db.state_repo import StaleStateError, ensure_instrument, load_state, save_state
from spyi_bot.market import MarketMonitor

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"
DAY = datetime(2026, 12, 10, tzinfo=timezone.utc)
OPEN, CLOSE = DAY.replace(hour=8), DAY.replace(hour=16, minute=30)


class FakeSource:
    def __init__(self, prices):
        self.prices = list(prices)
        self.price_calls = 0
        self.schedule_calls = 0
        self.fail_price = False

    def get_schedule(self, sid):
        self.schedule_calls += 1
        events = (MarketEvent(OPEN - timedelta(days=1), "OPEN"), MarketEvent(CLOSE - timedelta(days=1), "CLOSE"),
                  MarketEvent(OPEN, "OPEN"), MarketEvent(CLOSE, "CLOSE"),
                  MarketEvent(OPEN + timedelta(days=1), "OPEN"))
        return MarketSchedule("Xetra", sid, events, OPEN - timedelta(hours=1))

    def get_position_price(self, ticker, currency):
        self.price_calls += 1
        if self.fail_price:
            raise T212Unavailable("GET /equity/positions: HTTP 503")
        return PositionPrice(ticker, D(self.prices.pop(0)), D("44"), "EUR", OPEN)


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, minutes):
        self.t += timedelta(minutes=minutes)


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "m.db", "dry_run")
    settings = load_settings(REPO_CONFIG)
    iid = ensure_instrument(conn, settings)
    yield conn, settings, iid
    conn.close()


def monitor(env, source, clock):
    conn, settings, iid = env
    return MarketMonitor(conn, source, settings, iid, 166, now=clock)


def test_closed_market_does_not_fetch_price(env):
    src, clock = FakeSource([]), Clock(DAY.replace(hour=20))
    r = monitor(env, src, clock).poll_once()
    assert r.status == "closed" and src.price_calls == 0
    assert env[0].execute("SELECT COUNT(*) FROM price_observations").fetchone()[0] == 0


def test_poll_records_observation_and_initializes_high(env):
    conn, _, iid = env
    src, clock = FakeSource(["11.518"]), Clock(OPEN + timedelta(minutes=5))
    r = monitor(env, src, clock).poll_once()
    assert r.status == "observed" and r.validity == "valid"
    assert r.market_high == D("11.518") and r.drawdown_pct == 0
    row = conn.execute("SELECT price, validity, received_at FROM price_observations").fetchone()
    assert row["price"] == D("11.518") and row["validity"] == "valid"
    assert load_state(conn, iid).high.market_high == D("11.518")
    assert conn.execute("SELECT COUNT(*) FROM system_events WHERE event_type='initialized'").fetchone()[0] == 1


def test_new_high_confirmed_across_restart(env):
    conn, _, iid = env
    clock = Clock(OPEN + timedelta(minutes=5))
    monitor(env, FakeSource(["11.50"]), clock).poll_once()
    clock.advance(5)
    monitor(env, FakeSource(["11.60"]), clock).poll_once()           # pending 1/2
    assert load_state(conn, iid).high.pending_count == 1
    clock.advance(5)
    r = monitor(env, FakeSource(["11.62"]), clock).poll_once()       # new monitor = restart
    assert r.high_event.type == "new_high_confirmed" and r.market_high == D("11.60")


def test_drawdown_reported(env):
    clock = Clock(OPEN + timedelta(minutes=5))
    m = monitor(env, FakeSource(["11.80", "11.518"]), clock)
    m.poll_once()
    clock.advance(5)
    r = m.poll_once()
    assert round(r.drawdown_pct, 2) == D("2.39")


def test_jump_recorded_as_mismatch_with_event(env):
    conn = env[0]
    clock = Clock(OPEN + timedelta(minutes=5))
    m = monitor(env, FakeSource(["11.50", "13.00"]), clock)
    m.poll_once()
    clock.advance(5)
    r = m.poll_once()
    assert r.validity == "mismatch" and r.drawdown_pct is None
    assert conn.execute("SELECT COUNT(*) FROM system_events WHERE event_type='price_mismatch'").fetchone()[0] == 1


def test_price_error_records_event_and_no_observation(env):
    conn = env[0]
    src = FakeSource([])
    src.fail_price = True
    r = monitor(env, src, Clock(OPEN + timedelta(minutes=5))).poll_once()
    assert r.status == "error"
    assert conn.execute("SELECT COUNT(*) FROM price_observations").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM system_events WHERE event_type='price_fetch_failed'").fetchone()[0] == 1


def test_schedule_cached_between_polls(env):
    clock = Clock(OPEN + timedelta(minutes=5))
    src = FakeSource(["11.50", "11.51"])
    m = monitor(env, src, clock)
    m.poll_once()
    clock.advance(5)
    m.poll_once()
    assert src.schedule_calls == 1


def test_initial_market_high_seeded_from_config(tmp_path):
    text = REPO_CONFIG.read_text(encoding="utf-8").replace("# initial_market_high = 11.80", "initial_market_high = 11.80")
    settings = parse_settings(text)
    conn = connect(tmp_path / "s.db", "dry_run")
    iid = ensure_instrument(conn, settings)
    assert load_state(conn, iid).high.market_high == D("11.80")
    conn.close()


def test_instrument_identity_change_refused(env, tmp_path):
    conn, settings, _ = env
    other = parse_settings(REPO_CONFIG.read_text(encoding="utf-8").replace("IE00B3YLTY66", "IE000SKTEI24"))
    with pytest.raises(ValueError, match="refusing to mix"):
        ensure_instrument(conn, other)


def test_concurrent_state_change_detected(env):
    conn, _, iid = env
    stored = load_state(conn, iid)
    conn.execute("BEGIN")
    save_state(conn, stored, stored.price, stored.high)
    with pytest.raises(StaleStateError):
        save_state(conn, stored, stored.price, stored.high)   # same old version again
    conn.execute("ROLLBACK")
