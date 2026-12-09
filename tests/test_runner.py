"""Dry-run loop, report, single-instance lock and backtest plumbing."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.adapters.t212 import T212Unavailable
from spyi_bot.app import main
from spyi_bot.backtest import Clock, PathSource, PricePath, replay, run_strategy, run_weekly, synthetic
from spyi_bot.config import load_settings
from spyi_bot.db import connect
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.ledger import pot_balances
from spyi_bot.reports import summary
from spyi_bot.runner import AlreadyRunning, Bot, SingleInstanceLock

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"
SETTINGS = load_settings(REPO_CONFIG)
DAY = date(2026, 12, 10)


def t(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)


class Source(PathSource):
    def __init__(self, points, clock, cash_fails=False):
        super().__init__(PricePath("test", "", points), clock)
        self.cash_fails = cash_fails

    def get_cash(self, currency):
        if self.cash_fails:
            raise T212Unavailable("GET /equity/account/summary: HTTP 503")
        return super().get_cash(currency)


@pytest.fixture
def make_bot(tmp_path):
    conns = []

    def _make(prices, cash_fails=False, start=t(8, 5), step_min=5):
        points = [(start + timedelta(minutes=step_min * i), D(p)) for i, p in enumerate(prices)]
        clock = Clock()
        clock.t = points[0][0]
        conn = connect(tmp_path / "r.db", "dry_run")
        conns.append(conn)
        iid = ensure_instrument(conn, SETTINGS, now=clock.t)
        bot = Bot(conn, SETTINGS, Source(points, clock, cash_fails), iid, 166, now=clock)
        return bot, clock, points

    yield _make
    for c in conns:
        c.close()


def run_all(bot, clock, points):
    results = []
    for when, _ in points:
        clock.t = when
        results.append(bot.tick())
    return results


def test_first_tick_allocates_month_and_sets_high(make_bot):
    bot, clock, points = make_bot(["11.800"])
    [r] = run_all(bot, clock, points)
    assert r.allocation is not None and r.allocation.period == "2026-12"
    assert r.poll.market_high == D("11.800") and r.evaluation.decision is None
    assert any("Month 2026-12" in line for line in r.interesting())


def test_closed_market_tick_does_nothing(make_bot):
    bot, clock, _ = make_bot(["11.800"])
    clock.t = t(20)
    r = bot.tick()
    assert r.poll.status == "closed" and r.evaluation is None


def test_confirmed_dip_buys_once(make_bot):
    bot, clock, points = make_bot(["11.800", "11.680", "11.670", "11.670", "11.660"])
    results = run_all(bot, clock, points)
    approved = [r for r in results if r.applied and r.applied.order_id]
    assert len(approved) == 1 and approved[0].evaluation.decision.trigger == "small_dip"
    assert pot_balances(bot.conn).regular == D("40")
    assert any("[DRY-RUN]" in line for line in approved[0].interesting())
    assert any("Dip cycle opened" in line for line in approved[0].interesting())


def test_unknown_cash_blocks_purchase(make_bot):
    bot, clock, points = make_bot(["11.800", "11.680", "11.670"], cash_fails=True)
    results = run_all(bot, clock, points)
    assert not any(r.applied and r.applied.order_id for r in results)
    last = results[-1].evaluation.decision
    assert last is not None and last.rejection_reason.startswith("broker_cash")
    assert bot.conn.execute("SELECT COUNT(*) FROM system_events WHERE event_type='cash_fetch_failed'").fetchone()[0] >= 1


def test_restart_continues_from_database(make_bot, tmp_path):
    bot, clock, points = make_bot(["11.800", "11.680", "11.670"])
    run_all(bot, clock, points)
    # New Bot on the same database = restart; tranche 1 must not fire again.
    later = [(points[-1][0] + timedelta(minutes=5 * i), D("11.665")) for i in range(1, 4)]
    bot2 = Bot(bot.conn, SETTINGS, Source(points + later, clock), bot.instrument_id, 166, now=clock)
    results = run_all(bot2, clock, later)
    assert not any(r.applied and r.applied.order_id for r in results)
    assert bot.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_report_mentions_key_figures(make_bot):
    bot, clock, points = make_bot(["11.800", "11.680", "11.670"])
    run_all(bot, clock, points)
    text = summary(bot.conn, SETTINGS, bot.instrument_id, clock.t)
    for expected in ("DRY-RUN", "Market high:  €11.800", "Dip cycle:    open", "small fired #1",
                     "regular €40", "reserve €15", "bought €5", "approved"):
        assert expected in text, expected
    assert "-2% @ €11.564" in text


def test_single_instance_lock(tmp_path):
    lock_path = tmp_path / "bot.lock"
    with SingleInstanceLock(lock_path):
        with pytest.raises(AlreadyRunning):
            with SingleInstanceLock(lock_path):
                pass
    with SingleInstanceLock(lock_path):   # released after exit
        pass


def test_app_report_on_empty_database(tmp_path, capsys):
    assert main(["--config", str(REPO_CONFIG), "--database", str(tmp_path / "e.db"), "--report"]) == 0
    assert "No data recorded yet" in capsys.readouterr().out


# ---- backtest plumbing (short paths to keep tests fast) ----

def test_synthetic_path_is_deterministic_and_in_session():
    a = synthetic("x", "", lambda d: 1.0, 7, 1800)
    b = synthetic("x", "", lambda d: 1.0, 7, 1800)
    assert a.points == b.points and len(a.points) > 0
    assert all(p[0].weekday() < 5 and 8 <= p[0].hour < 17 for p in a.points)


def test_backtest_runs_real_rules_and_weekly_benchmark(tmp_path):
    settings = SETTINGS.model_copy(update={"prices": SETTINGS.prices.model_copy(update={"poll_interval_seconds": 1800})})
    path = synthetic("drop", "", lambda d: 1 - 0.06 * min(d, 10) / 10, 21, 1800, daily_vol=0.002)
    s = run_strategy(settings, path, tmp_path)
    w = run_weekly(settings, path)
    assert s.contributed == w.contributed == D("60")
    assert ZERO_OR_MORE(s.unused) and s.invested <= s.contributed
    assert s.buys >= 3 and "small_dip" in s.detail and "steep_dip" in s.detail
    assert w.invested == D("45") and w.buys == 3          # 3 Mondays in the window, under the €60 month cap


def ZERO_OR_MORE(x):
    return x >= 0


def test_replay_reads_valid_recorded_prices(make_bot, tmp_path):
    bot, clock, points = make_bot(["11.800", "11.790"])
    run_all(bot, clock, points)
    path = replay(tmp_path / "r.db")
    assert [p for _, p in path.points] == [D("11.800"), D("11.790")]
