"""Entry point. Milestone 2: load + validate config and credentials, print a safe summary.

    python -m spyi_bot            # config + credentials
    python -m spyi_bot --config-only
    python -m spyi_bot --probe    # + live read-only Trading 212 check
    python -m spyi_bot --run      # dry-run loop until Ctrl+C
    python -m spyi_bot --report   # summary from the database
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from spyi_bot.adapters.t212 import T212Client, T212Error
from spyi_bot.config import DEFAULT_CONFIG_PATH, ConfigError, Settings, load_settings
from spyi_bot.credentials import DEFAULT_ENV_PATH, CredentialsError, load_credentials
from spyi_bot.db import DatabaseError, backup, connect, utc_now
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.events import record_event, register_secret, setup_logging
from spyi_bot.market import MarketMonitor
from spyi_bot.reports import summary
from spyi_bot.runner import AlreadyRunning, Bot, SingleInstanceLock, StopFlag


def summarize(s: Settings) -> str:
    small = ", ".join(f"-{t.drawdown_pct}%→€{t.amount}" for t in s.small_dips.tranches)
    steep = ", ".join(f"-{t.drawdown_pct}%→{(t.reserve_fraction * 100).normalize():f}% of reserve" for t in s.steep_dips.tranches)
    fb = (
        f"€{s.fallback.amount} after {s.fallback.days_without_buy} days without a buy"
        if s.fallback.enabled else "disabled"
    )
    return "\n".join([
        f"Mode:        {'DRY-RUN' if s.mode.dry_run else 'LIVE'}",
        f"Instrument:  {s.instrument.ticker} / {s.instrument.isin} ({s.instrument.currency})",
        f"Budget:      €{s.budget.monthly_allocation}/month = regular €{s.budget.regular_monthly} "
        f"(cap €{s.budget.regular_cap}) + reserve €{s.budget.reserve_monthly} (cap €{s.budget.reserve_cap})",
        f"Small dips:  {small} (max €{s.small_dips.max_spend_per_cycle}/cycle)",
        f"Fallback:    {fb}",
        f"Steep dips:  {steep} (max €{s.steep_dips.max_order}/order)",
        f"Limits:      €{s.limits.max_order}/order, €{s.limits.max_daily}/day, "
        f"{s.limits.min_spacing_hours} h spacing",
        f"Polling:     every {s.prices.poll_interval_seconds} s, {s.prices.confirmation_polls}-poll confirmation",
        f"Config hash: {s.config_hash}",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spyi-bot")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--config-only", action="store_true", help="skip loading credentials")
    parser.add_argument("--database", type=Path, help="override storage.database_path (tests)")
    parser.add_argument("--probe", action="store_true", help="live read-only Trading 212 check (GET only)")
    parser.add_argument("--poll-once", action="store_true", help="one market-data poll, recorded in the database")
    parser.add_argument("--run", action="store_true", help="dry-run loop until Ctrl+C")
    parser.add_argument("--report", action="store_true", help="print the summary report from the database")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        settings = load_settings(args.config)
    except ConfigError as e:
        print(f"CONFIG ERROR — bot will not start.\n{e}", file=sys.stderr)
        return 2
    print(summarize(settings))

    mode = "dry_run" if settings.mode.dry_run else "live"
    db_path = args.database or settings.storage.database_path
    try:
        conn = connect(db_path, mode)
    except (DatabaseError, sqlite3.Error, OSError) as e:
        print(f"DATABASE ERROR — bot will not start.\n{e}", file=sys.stderr)
        return 2
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        print(f"Database:    {db_path} ({mode}, schema v{version})")
        if args.report:
            row = conn.execute("SELECT id FROM instruments WHERE ticker = ?", (settings.instrument.ticker,)).fetchone()
            print()
            print(summary(conn, settings, row["id"], utc_now()) if row else "No data recorded yet.")
            return 0
    finally:
        conn.close()

    if args.config_only:
        return 0
    try:
        creds = load_credentials(args.env_file)
    except CredentialsError as e:
        print(f"CREDENTIALS ERROR — bot will not start.\n{e}", file=sys.stderr)
        return 2
    print(f"Trading 212: {creds.t212_env} ({creds.t212_base_url}), key loaded")
    print(f"Telegram:    {'configured' if creds.telegram_configured else 'not configured (milestone 9)'}")
    if args.probe:
        return probe(settings, creds)
    if args.poll_once:
        return poll_once(settings, creds, db_path, mode)
    if args.run:
        return run(settings, creds, db_path, mode)
    return 0


def run(settings: Settings, creds, db_path: Path, mode: str) -> int:
    """Dry-run loop until Ctrl+C. One tick per poll interval; quiet ticks print nothing."""
    for secret in (creds.t212_api_key.get_secret_value(), creds.t212_api_secret.get_secret_value()):
        register_secret(secret)
    setup_logging(settings.storage.log_dir)
    tz = ZoneInfo(settings.prices.display_timezone)
    client = T212Client(creds.t212_base_url, creds.t212_api_key.get_secret_value(),
                        creds.t212_api_secret.get_secret_value())
    stop = StopFlag()
    try:
        with SingleInstanceLock(db_path.with_suffix(".lock")):
            conn = connect(db_path, mode)
            try:
                try:
                    info = client.verify_instrument(settings.instrument.ticker, settings.instrument.isin,
                                                    settings.instrument.currency)
                except T212Error as e:
                    print(f"TRADING 212 ERROR ({type(e).__name__}) — not starting.\n{e}", file=sys.stderr)
                    return 3
                iid = ensure_instrument(conn, settings)
                bot = Bot(conn, settings, client, iid, info.working_schedule_id)
                record_event(conn, "info", "app", "started", {"mode": mode, "config_hash": settings.config_hash})
                print(f"Running in {mode.upper()} — polling every {settings.prices.poll_interval_seconds} s. "
                      "Ctrl+C to stop.")
                last_backup_day = None
                while not stop.stopped:
                    try:
                        result = bot.tick()
                    except T212Error as e:   # defensive: adapter errors are normally handled inside tick
                        record_event(conn, "error", "app", "tick_failed", {"error": str(e)})
                        result = None
                    stamp = f"{utc_now().astimezone(tz):%d %b %H:%M}"
                    for line in (result.interesting() if result else ["tick failed, see log"]):
                        print(f"{stamp}  {line}")
                    today = utc_now().astimezone(tz).date()
                    if last_backup_day != today:
                        backup(conn, settings.storage.backup_dir)
                        last_backup_day = today
                    stop.wait(settings.prices.poll_interval_seconds)
                record_event(conn, "info", "app", "stopped", {})
                print("Stopped cleanly.")
            finally:
                conn.close()
    except AlreadyRunning as e:
        print(f"ALREADY RUNNING — {e}", file=sys.stderr)
        return 4
    return 0


def poll_once(settings: Settings, creds, db_path: Path, mode: str) -> int:
    """One market-data poll: validate the T212 price, record it, update the high. No decisions yet."""
    inst = settings.instrument
    client = T212Client(creds.t212_base_url, creds.t212_api_key.get_secret_value(),
                        creds.t212_api_secret.get_secret_value())
    conn = connect(db_path, mode)
    try:
        try:
            info = client.verify_instrument(inst.ticker, inst.isin, inst.currency)
        except T212Error as e:
            print(f"TRADING 212 ERROR ({type(e).__name__}) — not polling.\n{e}", file=sys.stderr)
            return 3
        iid = ensure_instrument(conn, settings)
        result = MarketMonitor(conn, client, settings, iid, info.working_schedule_id).poll_once()
    finally:
        conn.close()
    print(f"Poll:        {result.status} — {result.detail}")
    if result.price is not None:
        dd = f"{result.drawdown_pct:.2f}%" if result.drawdown_pct is not None else "n/a"
        print(f"             price {result.price} [{result.validity}], high {result.market_high}, drawdown {dd}")
    if result.high_event is not None:
        print(f"             {result.high_event.detail}")
    return 3 if result.status == "error" else 0


def probe(settings: Settings, creds) -> int:
    """Live read-only check: instrument identity, schedule, price, cash. GET requests only."""
    inst = settings.instrument
    client = T212Client(
        creds.t212_base_url,
        creds.t212_api_key.get_secret_value(),
        creds.t212_api_secret.get_secret_value(),
    )
    tz = ZoneInfo(settings.prices.display_timezone)
    try:
        info = client.verify_instrument(inst.ticker, inst.isin, inst.currency)
        print(f"Instrument:  OK — {info.name} ({info.ticker}, {info.isin}, {info.currency})")
        schedule = client.get_schedule(info.working_schedule_id)
        now = utc_now()
        state = {True: "OPEN", False: "closed", None: "UNKNOWN (fail closed)"}[schedule.is_open(now)]
        nxt = schedule.next_open(now)
        nxt_txt = f", next open {nxt.astimezone(tz):%a %d %b %H:%M}" if nxt else ""
        print(f"Market:      {schedule.exchange} is {state}{nxt_txt}")
        if schedule.unknown_event_types():
            print(f"             unknown schedule event types: {sorted(schedule.unknown_event_types())}")
        price = client.get_position_price(inst.ticker, inst.currency)
        print(f"Price:       {price.price} {price.currency} (holding {price.quantity}) "
              f"at {price.received_at.astimezone(tz):%H:%M:%S}")
        cash = client.get_cash(inst.currency)
        print(f"Cash:        readable ({cash.currency}); amount not printed")
    except T212Error as e:
        print(f"TRADING 212 ERROR ({type(e).__name__}) — no decisions possible.\n{e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
