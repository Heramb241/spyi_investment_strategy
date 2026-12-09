"""SQLite connection, type adapters, migrations and backups.

Types:
  * Decimal  -> stored as TEXT, read back from DECTEXT columns as Decimal (exact).
  * datetime -> must be timezone-aware; stored as ISO-8601 UTC TEXT, read back from UTCTEXT as aware UTC.
  * float    -> refused by an adapter that raises (no column is REAL; TEXT affinity would hide it).

Migrations are numbered .sql files in db/migrations. Each is applied once, inside a transaction,
and its checksum is recorded; editing an already-applied migration is refused.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

Mode = Literal["dry_run", "live"]

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class DatabaseError(Exception):
    """Database cannot be opened safely. The bot must not run."""


# ---- type adapters (module-level registration is global to sqlite3) ----

def _adapt_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError(f"refusing to store non-finite Decimal {value!r}")
    return str(value)


def _adapt_datetime(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("refusing to store naive datetime; use timezone-aware UTC")
    return value.astimezone(timezone.utc).isoformat()


def _refuse_float(value: float) -> str:
    # TEXT affinity would silently turn a float into text, so floats are refused before reaching SQLite.
    raise TypeError(f"refusing to store float {value!r}; use Decimal (no column in this schema is REAL)")


def _convert_dectext(raw: bytes) -> Decimal:
    return Decimal(raw.decode("utf-8"))


def _convert_utctext(raw: bytes) -> datetime:
    return datetime.fromisoformat(raw.decode("utf-8")).astimezone(timezone.utc)


sqlite3.register_adapter(Decimal, _adapt_decimal)
sqlite3.register_adapter(datetime, _adapt_datetime)
sqlite3.register_adapter(float, _refuse_float)
sqlite3.register_converter("DECTEXT", _convert_dectext)
sqlite3.register_converter("UTCTEXT", _convert_utctext)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---- migrations ----

@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        # Normalise line endings so a git CRLF checkout doesn't look like an edit.
        return hashlib.sha256(self.sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        m = _MIGRATION_NAME.match(path.name)
        if not m:
            raise DatabaseError(f"migration file name not of form NNNN_name.sql: {path.name}")
        migrations.append(Migration(int(m.group(1)), path.name, path.read_text(encoding="utf-8")))
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise DatabaseError(f"migrations must be numbered 1..N without gaps, found {versions}")
    return migrations


def apply_migrations(conn: sqlite3.Connection, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply pending migrations. Returns versions applied now."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at UTCTEXT NOT NULL)"
    )
    applied = {row[0]: (row[1], row[2]) for row in conn.execute("SELECT version, name, checksum FROM schema_migrations")}
    available = discover_migrations(directory)
    known = {m.version for m in available}
    unknown = sorted(set(applied) - known)
    if unknown:
        raise DatabaseError(f"database has migrations this code doesn't know: {unknown} (newer database?)")

    newly: list[int] = []
    for mig in available:
        if mig.version in applied:
            name, checksum = applied[mig.version]
            if checksum != mig.checksum:
                raise DatabaseError(
                    f"migration {mig.name} was edited after being applied (checksum mismatch). "
                    "Add a new migration instead of changing an old one."
                )
            continue
        record = (
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES "
            f"({mig.version}, '{mig.name}', '{mig.checksum}', '{_adapt_datetime(utc_now())}');"
        )
        try:
            # executescript runs multiple statements; BEGIN/COMMIT make the migration atomic.
            conn.executescript(f"BEGIN;\n{mig.sql}\n{record}\nCOMMIT;")
        except sqlite3.Error as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise DatabaseError(f"migration {mig.name} failed and was rolled back: {e}") from e
        newly.append(mig.version)
    return newly


# ---- connection ----

def connect(path: Path, mode: Mode, migrations_dir: Path = MIGRATIONS_DIR) -> sqlite3.Connection:
    """Open (creating if needed) the database for the given mode, apply migrations, check mode.

    Transactions are explicit: use `with transaction(conn): ...`.
    """
    if mode not in ("dry_run", "live"):
        raise DatabaseError(f"unknown mode {mode!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if str(path) != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        apply_migrations(conn, migrations_dir)
        _check_mode(conn, mode)
    except BaseException:
        conn.close()
        raise
    return conn


def _check_mode(conn: sqlite3.Connection, mode: Mode) -> None:
    row = conn.execute("SELECT value FROM db_meta WHERE key = 'mode'").fetchone()
    if row is None:
        with transaction(conn):
            conn.execute("INSERT INTO db_meta (key, value) VALUES ('mode', ?)", (mode,))
            conn.execute("INSERT INTO db_meta (key, value) VALUES ('created_at', ?)", (utc_now(),))
    elif row["value"] != mode:
        raise DatabaseError(
            f"database was created for mode {row['value']!r} but is being opened as {mode!r}. "
            "Dry-run and live data must stay in separate files."
        )


class transaction:
    """`with transaction(conn):` — BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any exception."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False


def backup(conn: sqlite3.Connection, backup_dir: Path) -> Path:
    """Consistent online copy of the database. Never deletes old backups (no automatic audit deletion)."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    dest = backup_dir / f"backup_{stamp}.db"
    n = 1
    while dest.exists():
        dest = backup_dir / f"backup_{stamp}_{n}.db"
        n += 1
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest
