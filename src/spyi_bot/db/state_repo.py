"""Load/save instrument rows and strategy_state. Optimistic locking via state_version."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from spyi_bot.config import Settings
from spyi_bot.db.connection import transaction, utc_now
from spyi_bot.strategy.market_high import HighState
from spyi_bot.strategy.price_validation import PriceTrackState


class StaleStateError(Exception):
    """strategy_state changed since it was loaded (another worker?). Nothing was written."""


@dataclass(frozen=True)
class StoredState:
    instrument_id: int
    version: int
    price: PriceTrackState
    high: HighState
    paused: bool


def ensure_instrument(conn: sqlite3.Connection, settings: Settings) -> int:
    """Create the instrument + strategy_state rows on first run; refuse if identity changed."""
    inst = settings.instrument
    row = conn.execute("SELECT id, isin, currency FROM instruments WHERE ticker = ?", (inst.ticker,)).fetchone()
    if row is not None:
        if row["isin"] != inst.isin or row["currency"] != inst.currency:
            raise ValueError(
                f"database has {inst.ticker} as {row['isin']}/{row['currency']}, config says "
                f"{inst.isin}/{inst.currency}; refusing to mix instruments"
            )
        return row["id"]

    now = utc_now()
    high = settings.prices.initial_market_high
    with transaction(conn):
        iid = conn.execute(
            "INSERT INTO instruments (ticker, isin, name, currency, config_hash, created_at) VALUES (?,?,?,?,?,?)",
            (inst.ticker, inst.isin, None, inst.currency, settings.config_hash, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO strategy_state (instrument_id, market_high, market_high_at, market_high_seeded, updated_at)"
            " VALUES (?,?,?,?,?)",
            (iid, high, now if high is not None else None, 1 if high is not None else 0, now),
        )
        record_event(conn, "info", "state", "instrument_registered",
                     {"ticker": inst.ticker, "initial_market_high": str(high) if high is not None else None})
    return iid


def load_state(conn: sqlite3.Connection, instrument_id: int) -> StoredState:
    r = conn.execute("SELECT * FROM strategy_state WHERE instrument_id = ?", (instrument_id,)).fetchone()
    if r is None:
        raise LookupError(f"no strategy_state for instrument {instrument_id}")
    return StoredState(
        instrument_id=instrument_id,
        version=r["state_version"],
        price=PriceTrackState(
            last_valid_price=r["last_valid_price"],
            last_valid_at=r["last_valid_at"],
            last_seen_price=r["last_seen_price"],
            unchanged_since=r["price_unchanged_since"],
            jump_candidate=r["jump_candidate"],
        ),
        high=HighState(
            market_high=r["market_high"],
            market_high_at=r["market_high_at"],
            pending_count=r["high_pending_count"],
            pending_min=r["high_pending_min"],
            pending_last_at=r["high_pending_last_at"],
        ),
        paused=bool(r["paused"]),
    )


def save_state(conn: sqlite3.Connection, stored: StoredState, price: PriceTrackState, high: HighState) -> int:
    """Write new state if nobody else changed it. Must be called inside a transaction. Returns new version."""
    cur = conn.execute(
        """UPDATE strategy_state SET
             last_valid_price = ?, last_valid_at = ?, last_seen_price = ?, price_unchanged_since = ?,
             jump_candidate = ?, market_high = ?, market_high_at = ?, high_pending_count = ?,
             high_pending_min = ?, high_pending_last_at = ?, state_version = state_version + 1, updated_at = ?
           WHERE instrument_id = ? AND state_version = ?""",
        (price.last_valid_price, price.last_valid_at, price.last_seen_price, price.unchanged_since,
         price.jump_candidate, high.market_high, high.market_high_at, high.pending_count,
         high.pending_min, high.pending_last_at, utc_now(), stored.instrument_id, stored.version),
    )
    if cur.rowcount != 1:
        raise StaleStateError(f"strategy_state for instrument {stored.instrument_id} changed concurrently")
    return stored.version + 1


def insert_observation(
    conn: sqlite3.Connection, instrument_id: int, price: Decimal, currency: str, received_at: datetime,
    market_open: bool, validity: str, reason: str | None,
) -> int:
    return conn.execute(
        "INSERT INTO price_observations (instrument_id, source, price, currency, received_at, provider_ts,"
        " market_open, validity, validity_reason) VALUES (?,?,?,?,?,?,?,?,?)",
        (instrument_id, "t212_position", price, currency, received_at, None, int(market_open), validity, reason),
    ).lastrowid


def record_event(
    conn: sqlite3.Connection, severity: str, component: str, event_type: str,
    details: dict | None = None, correlation_id: str | None = None,
) -> int:
    return conn.execute(
        "INSERT INTO system_events (created_at, severity, component, correlation_id, event_type, details_json)"
        " VALUES (?,?,?,?,?,?)",
        (utc_now(), severity, component, correlation_id, event_type,
         json.dumps(details, default=str) if details is not None else None),
    ).lastrowid
