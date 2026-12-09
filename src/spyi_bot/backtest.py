"""Backtest (milestone 8, D36): run the REAL bot code (price validation, market high, engine, ledger)
on synthetic price paths or on prices the dry-run recorded, and compare with plain weekly buying.

Trading 212 has no price history, so the synthetic paths are made up: they test how the rules
behave in a rally, a crash, a slow bear market and a sideways chop. They say nothing about future
returns.

    python -m spyi_bot.backtest                       # synthetic scenarios
    python -m spyi_bot.backtest --replay data/spyi_dryrun.db
"""

from __future__ import annotations

import argparse
import logging
import math
import random
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Callable

from spyi_bot.adapters.schedule import MarketEvent, MarketSchedule
from spyi_bot.adapters.t212 import CashBalance, PositionPrice
from spyi_bot.config import DEFAULT_CONFIG_PATH, Settings, load_settings
from spyi_bot.db import connect
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.runner import Bot

SESSION_OPEN, SESSION_CLOSE = time(8, 0), time(16, 30)   # Xetra in UTC (winter time)
QTY_STEP = Decimal("0.00000001")
ZERO = Decimal(0)


# ---- price paths ----

@dataclass(frozen=True)
class PricePath:
    name: str
    description: str
    points: list[tuple[datetime, Decimal]]   # poll time → price, sorted


def trading_days(start: date, days: int) -> list[date]:
    return [d for d in (start + timedelta(i) for i in range(days)) if d.weekday() < 5]


def poll_times(day: date, interval_s: int) -> list[datetime]:
    t = datetime.combine(day, SESSION_OPEN, tzinfo=timezone.utc) + timedelta(minutes=5)
    end = datetime.combine(day, SESSION_CLOSE, tzinfo=timezone.utc)
    out = []
    while t < end:
        out.append(t)
        t += timedelta(seconds=interval_s)
    return out


def synthetic(name: str, description: str, shape: Callable[[float], float], days: int, interval_s: int,
              start_price: float = 11.5, daily_vol: float = 0.008, seed: int = 7,
              start: date = date(2027, 1, 4)) -> PricePath:
    """log P = log(P0 · shape(t)) + random walk with the given daily volatility."""
    rng = random.Random(seed)
    per_day = len(poll_times(start, interval_s))
    step_vol = daily_vol / math.sqrt(per_day)
    walk = 0.0
    points = []
    for day in trading_days(start, days):
        for t in poll_times(day, interval_s):
            walk += rng.gauss(0, step_vol)
            elapsed = (t - datetime.combine(start, time(0), tzinfo=timezone.utc)).total_seconds() / 86400
            price = start_price * shape(elapsed) * math.exp(walk)
            points.append((t, Decimal(f"{price:.3f}")))
    return PricePath(name, description, points)


def scenarios(interval_s: int) -> list[PricePath]:
    def crash(t: float) -> float:
        if t < 20:
            return 1.0
        if t < 60:
            return 1.0 - 0.25 * (t - 20) / 40
        return min(1.05, 0.75 + 0.30 * (t - 60) / 180)

    return [
        synthetic("rally", "steady rise, +15% over a year", lambda t: 1 + 0.15 * t / 365, 365, interval_s),
        synthetic("crash", "−25% over 6 weeks, then recovery over 6 months", crash, 270, interval_s, seed=11),
        synthetic("bear", "slow −20% over a year", lambda t: 1 - 0.20 * t / 365, 365, interval_s, seed=3),
        synthetic("chop", "sideways ±3% swings every ~4 weeks", lambda t: 1 + 0.03 * math.sin(2 * math.pi * t / 28),
                  270, interval_s, seed=5),
    ]


def replay(db_path: Path) -> PricePath:
    """Valid prices recorded by the dry-run, polled at the times they were seen."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)   # raw text columns, read-only
    rows = conn.execute("SELECT received_at, price FROM price_observations WHERE validity = 'valid' ORDER BY id")
    points = [(datetime.fromisoformat(r[0]).astimezone(timezone.utc), Decimal(r[1])) for r in rows]
    conn.close()
    return PricePath("recorded", f"{len(points)} valid prices recorded by the dry-run", points)


# ---- fake broker over a path ----

class PathSource:
    def __init__(self, path: PricePath, clock: "Clock") -> None:
        self.prices = dict(path.points)
        self.clock = clock
        days = sorted({t.date() for t, _ in path.points})
        events = []
        for d in days + [days[-1] + timedelta(days=1)]:
            events.append(MarketEvent(datetime.combine(d, SESSION_OPEN, tzinfo=timezone.utc), "OPEN"))
            events.append(MarketEvent(datetime.combine(d, SESSION_CLOSE, tzinfo=timezone.utc), "CLOSE"))
        self.schedule = MarketSchedule("synthetic", 166, tuple(events), datetime.combine(days[0], time(0),
                                                                                       tzinfo=timezone.utc))

    def get_schedule(self, sid: int) -> MarketSchedule:
        return MarketSchedule(self.schedule.exchange, sid, self.schedule.events, self.clock())

    def get_position_price(self, ticker: str, currency: str) -> PositionPrice:
        return PositionPrice(ticker, self.prices[self.clock()], Decimal(1), currency, self.clock())

    def get_cash(self, currency: str) -> CashBalance:
        return CashBalance(Decimal(100_000), ZERO, currency, self.clock())


class Clock:
    def __init__(self) -> None:
        self.t: datetime | None = None

    def __call__(self) -> datetime:
        assert self.t is not None
        return self.t


# ---- results ----

@dataclass(frozen=True)
class Outcome:
    label: str
    contributed: Decimal
    invested: Decimal
    units: Decimal
    buys: int
    last_price: Decimal
    detail: str = ""

    @property
    def unused(self) -> Decimal:
        return self.contributed - self.invested

    @property
    def avg_price(self) -> Decimal | None:
        return (self.invested / self.units) if self.units else None

    @property
    def value(self) -> Decimal:
        return (self.units * self.last_price).quantize(Decimal("0.01"))


def months_touched(path: PricePath) -> int:
    return len({(t.year, t.month) for t, _ in path.points})


def run_strategy(settings: Settings, path: PricePath, workdir: Path) -> Outcome:
    clock = Clock()
    db = workdir / f"bt_{path.name}.db"
    conn = connect(db, "dry_run")
    try:
        clock.t = path.points[0][0]
        iid = ensure_instrument(conn, settings, now=clock.t)
        bot = Bot(conn, settings, PathSource(path, clock), iid, 166, now=clock)
        for t, _ in path.points:
            clock.t = t
            bot.tick()
        invested = units = ZERO
        buys = 0
        for r in conn.execute("SELECT total_cost, quantity FROM executions"):
            invested += r["total_cost"]
            units += r["quantity"]
            buys += 1
        by_trigger = {r[0]: r[1] for r in conn.execute(
            "SELECT trigger_type, COUNT(*) FROM decisions WHERE outcome='approved' GROUP BY trigger_type")}
    finally:
        conn.close()
    detail = ", ".join(f"{k} ×{v}" for k, v in sorted(by_trigger.items()))
    contributed = settings.budget.monthly_allocation * months_touched(path)
    return Outcome("strategy", contributed, invested, units, buys, path.points[-1][1], detail)


def run_weekly(settings: Settings, path: PricePath, weekly: Decimal = Decimal(15)) -> Outcome:
    """Benchmark: €15 at the first poll of each week, at most the monthly €60 per calendar month."""
    invested = units = ZERO
    buys = 0
    seen_weeks: set[tuple[int, int]] = set()
    spent_month: dict[tuple[int, int], Decimal] = {}
    cap = settings.budget.monthly_allocation
    for t, price in path.points:
        week, month = t.isocalendar()[:2], (t.year, t.month)
        if week in seen_weeks:
            continue
        seen_weeks.add(week)
        if spent_month.get(month, ZERO) + weekly > cap:
            continue
        spent_month[month] = spent_month.get(month, ZERO) + weekly
        invested += weekly
        units += (weekly / price).quantize(QTY_STEP, rounding=ROUND_DOWN)
        buys += 1
    contributed = cap * months_touched(path)
    return Outcome("weekly €15", contributed, invested, units, buys, path.points[-1][1])


def report(path: PricePath, outcomes: list[Outcome]) -> str:
    first, last = path.points[0], path.points[-1]
    low = min(p for _, p in path.points)
    lines = [
        f"### {path.name} — {path.description}",
        f"{first[0]:%d %b %Y} → {last[0]:%d %b %Y}: price €{first[1]} → €{last[1]} (low €{low})",
        "",
        "| | contributed | invested | unused cash | buys | units | avg price | value of units | value + unused |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        avg = f"€{o.avg_price:.4f}" if o.avg_price else "–"
        lines.append(f"| {o.label} | €{o.contributed} | €{o.invested} | €{o.unused} | {o.buys} | {o.units:.4f} | "
                     f"{avg} | €{o.value} | €{o.value + o.unused} |")
    strat = outcomes[0]
    if strat.detail:
        lines.append(f"\nStrategy buys: {strat.detail}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spyi_bot.backtest")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--replay", type=Path, help="replay valid prices recorded in a dry-run database")
    parser.add_argument("--interval", type=int, default=900, help="poll interval for synthetic paths (s)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.getLogger("spyi_bot").setLevel(logging.CRITICAL)   # events stay in the temp databases

    settings = load_settings(args.config)
    interval = max(args.interval, settings.prices.confirmation_min_gap_seconds)
    settings = settings.model_copy(update={"prices": settings.prices.model_copy(
        update={"poll_interval_seconds": interval})})
    paths = [replay(args.replay)] if args.replay else scenarios(interval)

    print("Backtest of the exact bot rules on made-up (or recorded) prices. "
          "Not a prediction of future returns; fees, spreads and real fills are not modelled.\n")
    with tempfile.TemporaryDirectory() as tmp:
        for path in paths:
            if len(path.points) < 2:
                print(f"### {path.name}: not enough prices yet\n")
                continue
            outcomes = [run_strategy(settings, path, Path(tmp)), run_weekly(settings, path)]
            print(report(path, outcomes) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
