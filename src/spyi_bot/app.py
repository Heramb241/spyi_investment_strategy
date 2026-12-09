"""Entry point. Milestone 2: load + validate config and credentials, print a safe summary.

    python -m spyi_bot            # config + credentials
    python -m spyi_bot --config-only
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from spyi_bot.config import DEFAULT_CONFIG_PATH, ConfigError, Settings, load_settings
from spyi_bot.credentials import DEFAULT_ENV_PATH, CredentialsError, load_credentials
from spyi_bot.db import DatabaseError, connect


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
    finally:
        conn.close()
    print(f"Database:    {db_path} ({mode}, schema v{version})")

    if args.config_only:
        return 0
    try:
        creds = load_credentials(args.env_file)
    except CredentialsError as e:
        print(f"CREDENTIALS ERROR — bot will not start.\n{e}", file=sys.stderr)
        return 2
    print(f"Trading 212: {creds.t212_env} ({creds.t212_base_url}), key loaded")
    print(f"Telegram:    {'configured' if creds.telegram_configured else 'not configured (milestone 9)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
