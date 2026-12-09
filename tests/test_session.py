"""--session planning (D50): today's session from the T212 schedule, exit time, holidays, DST."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from spyi_bot.adapters.schedule import MarketEvent, MarketSchedule
from spyi_bot.app import main
from spyi_bot.config import load_settings
from spyi_bot.db import connect
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.notifications import maybe_daily_summary
from spyi_bot.session import describe_next_open, plan_session

BERLIN = ZoneInfo("Europe/Berlin")
LINGER = timedelta(minutes=20)
REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"


def u(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def sched(*days, extra=()):
    """Xetra-like winter sessions (08:00–16:30 UTC = 09:00–17:30 Berlin) on the given (y, m, d) days."""
    events = []
    for y, m, d in days:
        events += [MarketEvent(u(y, m, d, 8), "OPEN"), MarketEvent(u(y, m, d, 16, 30), "CLOSE")]
    events += list(extra)
    events.sort(key=lambda e: e.at)
    return MarketSchedule("XETRA", 166, tuple(events), u(2026, 12, 1, 0))


WEEK = sched((2026, 12, 9), (2026, 12, 10), (2026, 12, 11), (2026, 12, 14))


def test_before_open():
    p = plan_session(WEEK, u(2026, 12, 10, 7, 50), BERLIN, LINGER)
    assert p.kind == "before_open" and p.should_run
    assert p.open_at == u(2026, 12, 10, 8) and p.close_at == u(2026, 12, 10, 16, 30)
    assert p.exit_at == u(2026, 12, 10, 16, 50)
    assert p.next_open == u(2026, 12, 11, 8)
    assert p.detail == "session 09:00–17:30"


def test_open_and_linger_window():
    assert plan_session(WEEK, u(2026, 12, 10, 12), BERLIN, LINGER).kind == "open"
    assert plan_session(WEEK, u(2026, 12, 10, 16, 40), BERLIN, LINGER).kind == "open"   # after close, before exit
    p = plan_session(WEEK, u(2026, 12, 10, 16, 50), BERLIN, LINGER)
    assert p.kind == "after_close" and not p.should_run


def test_friday_next_open_is_monday():
    p = plan_session(WEEK, u(2026, 12, 11, 9), BERLIN, LINGER)
    assert p.next_open == u(2026, 12, 14, 8)
    assert describe_next_open(p, BERLIN) == "Mon 14 Dec 09:00"


@pytest.mark.parametrize("now", [u(2026, 12, 12, 9), u(2026, 12, 13, 18)])   # Sat, Sun
def test_weekend_is_no_session(now):
    p = plan_session(WEEK, now, BERLIN, LINGER)
    assert p.kind == "no_session_today" and not p.should_run and p.next_open == u(2026, 12, 14, 8)


def test_holiday_taken_from_schedule():
    holiday_week = sched((2026, 12, 23), (2026, 12, 28))   # 24–25 Dec absent
    p = plan_session(holiday_week, u(2026, 12, 24, 8), BERLIN, LINGER)
    assert p.kind == "no_session_today" and p.next_open == u(2026, 12, 28, 8)


def test_half_day_close():
    half = MarketSchedule("XETRA", 166, (MarketEvent(u(2026, 12, 30, 8), "OPEN"),
                                         MarketEvent(u(2026, 12, 30, 13), "CLOSE"),
                                         MarketEvent(u(2027, 1, 4, 8), "OPEN"),
                                         MarketEvent(u(2027, 1, 4, 16, 30), "CLOSE")), u(2026, 12, 1, 0))
    p = plan_session(half, u(2026, 12, 30, 9), BERLIN, LINGER)
    assert p.exit_at == u(2026, 12, 30, 13, 20)


def test_summer_time_from_schedule():
    summer = MarketSchedule("XETRA", 166, (MarketEvent(u(2027, 6, 1, 7), "OPEN"),
                                           MarketEvent(u(2027, 6, 1, 15, 30), "CLOSE"),
                                           MarketEvent(u(2027, 6, 2, 7), "OPEN"),
                                           MarketEvent(u(2027, 6, 2, 15, 30), "CLOSE")), u(2027, 5, 1, 0))
    p = plan_session(summer, u(2027, 6, 1, 6, 50), BERLIN, LINGER)
    assert p.kind == "before_open" and p.detail == "session 09:00–17:30"


def test_lunch_break_uses_last_close():
    events = (MarketEvent(u(2026, 12, 10, 8), "OPEN"), MarketEvent(u(2026, 12, 10, 11), "BREAK_START"),
              MarketEvent(u(2026, 12, 10, 12), "BREAK_END"), MarketEvent(u(2026, 12, 10, 16, 30), "CLOSE"),
              MarketEvent(u(2026, 12, 11, 8), "OPEN"))
    p = plan_session(MarketSchedule("X", 1, events, u(2026, 12, 1, 0)), u(2026, 12, 10, 11, 30), BERLIN, LINGER)
    assert p.kind == "open" and p.close_at == u(2026, 12, 10, 16, 30)


def test_unknown_when_schedule_is_stale_or_incomplete():
    assert plan_session(WEEK, u(2026, 12, 20, 9), BERLIN, LINGER).kind == "unknown"   # past all events
    no_close = MarketSchedule("X", 1, (MarketEvent(u(2026, 12, 10, 8), "OPEN"),
                                       MarketEvent(u(2026, 12, 11, 8), "OPEN")), u(2026, 12, 1, 0))
    assert plan_session(no_close, u(2026, 12, 10, 9), BERLIN, LINGER).kind == "unknown"
    future_only = sched((2026, 12, 20),)
    assert plan_session(future_only, u(2026, 12, 10, 9), BERLIN, LINGER).kind == "unknown"


def test_naive_time_rejected():
    with pytest.raises(ValueError):
        plan_session(WEEK, datetime(2026, 12, 10, 9), BERLIN, LINGER)


def test_forced_daily_summary_before_configured_time(tmp_path):
    settings = load_settings(REPO_CONFIG)
    conn = connect(tmp_path / "s.db", "dry_run")
    iid = ensure_instrument(conn, settings, now=u(2026, 12, 30, 8))
    half_day_exit = u(2026, 12, 30, 13, 20)   # 14:20 Berlin, before the 17:45 summary time
    assert maybe_daily_summary(conn, settings, iid, half_day_exit) is False
    assert maybe_daily_summary(conn, settings, iid, half_day_exit, force=True) is True
    assert maybe_daily_summary(conn, settings, iid, half_day_exit, force=True) is False   # once per day
    conn.close()


def test_session_flag_is_accepted(tmp_path, capsys):
    rc = main(["--config", str(REPO_CONFIG), "--database", str(tmp_path / "x.db"), "--config-only", "--session"])
    assert rc == 0
