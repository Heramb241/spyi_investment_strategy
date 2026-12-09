"""Entry point. Milestone 2: load + validate config and credentials, print a safe summary.

    python -m spyi_bot            # config + credentials
    python -m spyi_bot --config-only
    python -m spyi_bot --probe    # + live read-only Trading 212 check
    python -m spyi_bot --run      # dry-run loop until Ctrl+C
    python -m spyi_bot --session  # run today's market session only, exit after the close (Task Scheduler)
    python -m spyi_bot --report   # summary from the database
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from spyi_bot.adapters.t212 import T212Client, T212Error
from spyi_bot.adapters.telegram import TelegramClient, TelegramError
from spyi_bot.commands import CommandHandler
from spyi_bot.notifications import TelegramLink, enqueue, maybe_daily_summary, notify_tick
from spyi_bot.config import DEFAULT_CONFIG_PATH, ConfigError, Settings, load_settings
from spyi_bot.credentials import DEFAULT_ENV_PATH, CredentialsError, load_credentials
from spyi_bot.db import DatabaseError, backup, connect, utc_now
from spyi_bot.db.state_repo import ensure_instrument
from spyi_bot.events import record_event, register_secret, setup_logging
from spyi_bot.market import MarketMonitor
from spyi_bot.reports import config_summary, summary
from spyi_bot.runner import AlreadyRunning, Bot, SingleInstanceLock, StopFlag
from spyi_bot.session import describe_next_open, plan_session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spyi-bot")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--config-only", action="store_true", help="skip loading credentials")
    parser.add_argument("--database", type=Path, help="override storage.database_path (tests)")
    parser.add_argument("--probe", action="store_true", help="live read-only Trading 212 check (GET only)")
    parser.add_argument("--poll-once", action="store_true", help="one market-data poll, recorded in the database")
    parser.add_argument("--run", action="store_true", help="dry-run loop until Ctrl+C")
    parser.add_argument("--session", action="store_true",
                        help="run today's market session only; exit after the close (for Task Scheduler)")
    parser.add_argument("--report", action="store_true", help="print the summary report from the database")
    parser.add_argument("--telegram-setup", action="store_true", help="show chat IDs that messaged the bot")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        settings = load_settings(args.config)
    except ConfigError as e:
        print(f"CONFIG ERROR — bot will not start.\n{e}", file=sys.stderr)
        return 2
    print(config_summary(settings))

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
    print(f"Telegram:    {'configured' if creds.telegram_configured else 'not configured (see .env.example)'}")
    if args.probe:
        return probe(settings, creds)
    if args.poll_once:
        return poll_once(settings, creds, db_path, mode)
    if args.run or args.session:
        return run(settings, creds, db_path, mode, session=args.session)
    if args.telegram_setup:
        return telegram_setup(creds)
    return 0


def make_telegram_link(conn, settings: Settings, creds, instrument_id: int) -> TelegramLink | None:
    if not creds.telegram_configured:
        return None
    token = creds.telegram_bot_token.get_secret_value()
    register_secret(token)
    chat_id = int(creds.telegram_chat_id)
    user_id = int(creds.telegram_allowed_user_id or creds.telegram_chat_id)
    handler = CommandHandler(conn, settings, instrument_id, chat_id, user_id)
    return TelegramLink(conn, TelegramClient(token), handler, str(chat_id))


def telegram_setup(creds) -> int:
    """Show chat/user IDs of recent messages to the bot, so the operator can fill TELEGRAM_CHAT_ID."""
    if creds.telegram_bot_token is None:
        print("Put TELEGRAM_BOT_TOKEN in .env first (from @BotFather).", file=sys.stderr)
        return 2
    client = TelegramClient(creds.telegram_bot_token.get_secret_value())
    try:
        messages = client.get_updates(None, 0)
    except TelegramError as e:
        print(f"TELEGRAM ERROR — {e}", file=sys.stderr)
        return 3
    seen = {(m.chat_id, m.user_id) for m in messages if m.chat_id}
    if not seen:
        print("No messages found. Open your bot in Telegram, send it /start, then run this again.")
        return 1
    for chat_id, user_id in sorted(seen):
        print(f"chat id {chat_id}   user id {user_id}")
    print("Put your chat id in .env as TELEGRAM_CHAT_ID (for a private chat it equals your user id).")
    return 0


def run(settings: Settings, creds, db_path: Path, mode: str, session: bool = False) -> int:
    """Dry-run loop until Ctrl+C. One tick per poll interval; quiet ticks print nothing.
    session=True: only run if the exchange trades today, and exit after the close (D50)."""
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
                link = make_telegram_link(conn, settings, creds, iid)
                deadline = None
                if session:
                    try:
                        schedule = client.get_schedule(info.working_schedule_id)
                    except T212Error as e:
                        record_event(conn, "error", "app", "session_schedule_failed", {"error": str(e)})
                        print(f"TRADING 212 ERROR ({type(e).__name__}) — can't read today's schedule.\n{e}",
                              file=sys.stderr)
                        return 3
                    now = utc_now()
                    plan = plan_session(schedule, now, tz,
                                        timedelta(minutes=settings.session.exit_after_close_minutes))
                    day = now.astimezone(tz).date().isoformat()
                    record_event(conn, "info", "app", "session_plan", {"kind": plan.kind, "detail": plan.detail})
                    if plan.kind == "unknown":
                        print(f"SCHEDULE UNKNOWN — not running: {plan.detail}", file=sys.stderr)
                        if link:
                            enqueue(conn, f"session_unknown:{day}",
                                    f"⚠️ Today's market schedule is unclear ({plan.detail}). Bot not started.")
                            link.flush()
                        return 3
                    if plan.kind == "no_session_today":
                        nxt = describe_next_open(plan, tz)
                        print(f"No trading session today. Next open {nxt}. Exiting.")
                        if link:
                            enqueue(conn, f"no_session:{day}",
                                    f"📴 No trading session today. Bot starts again for the next open ({nxt}).")
                            link.flush()
                        return 0
                    if plan.kind == "after_close":
                        print(f"Today's {plan.detail} is over. Next open {describe_next_open(plan, tz)}. Exiting.")
                        return 0
                    deadline = plan.exit_at
                record_event(conn, "info", "app", "started", {"mode": mode, "config_hash": settings.config_hash})
                started = f"▶️ SPYI bot started in {mode.upper()} mode (config {settings.config_hash})."
                if deadline:
                    started += f"\nToday's {plan.detail}; stopping at {deadline.astimezone(tz):%H:%M}."
                if link:
                    enqueue(conn, f"started:{utc_now().isoformat()}", started)
                    link.flush()
                until = f" until {deadline.astimezone(tz):%H:%M}" if deadline else ""
                print(f"Running in {mode.upper()}{until} — polling every {settings.prices.poll_interval_seconds} s. "
                      f"Telegram {'on' if link else 'off'}. Ctrl+C to stop.")
                last_backup_day = None
                interval = settings.prices.poll_interval_seconds
                next_tick = time.monotonic()
                while not stop.stopped and (deadline is None or utc_now() < deadline):
                    if time.monotonic() >= next_tick:
                        next_tick = time.monotonic() + interval
                        try:
                            result = bot.tick()
                        except T212Error as e:   # defensive: adapter errors are normally handled in tick
                            record_event(conn, "error", "app", "tick_failed", {"error": str(e)})
                            result = None
                        now = utc_now()
                        stamp = f"{now.astimezone(tz):%d %b %H:%M}"
                        for line in (result.interesting() if result else ["tick failed, see log"]):
                            print(f"{stamp}  {line}")
                        if link:
                            if result:
                                notify_tick(conn, result, now)
                            maybe_daily_summary(conn, settings, iid, now)
                            link.flush()
                        today = now.astimezone(tz).date()
                        if last_backup_day != today:
                            backup(conn, settings.storage.backup_dir)
                            last_backup_day = today
                    remaining = max(0.0, next_tick - time.monotonic())
                    if deadline is not None:
                        remaining = max(0.0, min(remaining, (deadline - utc_now()).total_seconds()))
                    if link:
                        # Long-poll for commands while waiting; short timeout keeps Ctrl+C responsive.
                        if not link.poll_commands(int(min(10, remaining))):
                            stop.wait(min(10, remaining))
                    else:
                        stop.wait(remaining)
                record_event(conn, "info", "app", "stopped", {"session_end": not stop.stopped and deadline is not None})
                if not stop.stopped and deadline is not None:
                    nxt = describe_next_open(plan, tz)
                    if link:
                        maybe_daily_summary(conn, settings, iid, utc_now(), force=True)
                        enqueue(conn, f"session_end:{day}", f"🌙 Market closed. Bot stopped for today; "
                                f"Task Scheduler starts it again for the next open ({nxt}).")
                        link.flush()
                    print(f"Session over. Next open {nxt}. Stopped cleanly.")
                else:
                    if link:
                        enqueue(conn, f"stopped:{utc_now().isoformat()}", "⏹ SPYI bot stopped.")
                        link.flush()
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
