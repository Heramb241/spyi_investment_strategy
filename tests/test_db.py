import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from spyi_bot.db import DatabaseError, backup, connect, transaction, utc_now
from spyi_bot.db.connection import MIGRATIONS_DIR, discover_migrations

LATEST = len(discover_migrations())

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "test.db", "dry_run")
    yield conn
    conn.close()


def add_instrument(conn) -> int:
    cur = conn.execute(
        "INSERT INTO instruments (ticker, isin, name, currency, config_hash, created_at) VALUES (?,?,?,?,?,?)",
        ("SPYId_EQ", "IE00B3YLTY66", "SPDR MSCI ACWI IMI", "EUR", "abc", T0),
    )
    return cur.lastrowid


def add_cycle(conn, inst: int) -> int:
    return conn.execute(
        "INSERT INTO dip_cycles (instrument_id, reference_high, started_at) VALUES (?,?,?)",
        (inst, Decimal("11.60"), T0),
    ).lastrowid


def add_decision(conn, inst: int, cycle: int | None = None, tranche: int | None = None,
                 trigger: str = "fallback") -> str:
    did = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO decisions (id, created_at, instrument_id, trigger_type, pot, dip_cycle_id, tranche_index,"
        " proposed_amount, pot_balance_before, pot_balance_after, checks_json, outcome, config_hash)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, T0, inst, trigger, "regular", cycle, tranche, Decimal("5"), Decimal("45"), Decimal("40"),
         "[]", "approved", "abc"),
    )
    return did


def add_ledger(conn, amount, pot="regular") -> int:
    return conn.execute(
        "INSERT INTO ledger_entries (created_at, pot, entry_type, amount, currency, description) VALUES (?,?,?,?,?,?)",
        (T0, pot, "allocation", amount, "EUR", "test"),
    ).lastrowid


# ---- migrations ----

def test_fresh_database_has_schema(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("instruments", "price_observations", "strategy_state", "dip_cycles", "cycle_tranches",
              "decisions", "orders", "executions", "budget_periods", "ledger_entries",
              "system_events", "notification_outbox", "schema_migrations", "db_meta"):
        assert t in tables
    assert db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == LATEST
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reopen_is_idempotent(tmp_path):
    connect(tmp_path / "a.db", "dry_run").close()
    conn = connect(tmp_path / "a.db", "dry_run")
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == LATEST
    conn.close()


def test_edited_applied_migration_is_refused(tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    connect(tmp_path / "a.db", "dry_run", mdir).close()
    f = mdir / "0001_initial.sql"
    f.write_text(f.read_text(encoding="utf-8") + "\n-- sneaky edit\n", encoding="utf-8")
    with pytest.raises(DatabaseError, match="edited after being applied"):
        connect(tmp_path / "a.db", "dry_run", mdir)


def test_crlf_line_endings_do_not_count_as_edit(tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    connect(tmp_path / "a.db", "dry_run", mdir).close()
    f = mdir / "0001_initial.sql"
    f.write_bytes(f.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
    connect(tmp_path / "a.db", "dry_run", mdir).close()


def test_failing_migration_rolls_back(tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    (mdir / f"{LATEST + 1:04d}_broken.sql").write_text(
        "CREATE TABLE half_done (x INTEGER);\nTHIS IS NOT SQL;\n", encoding="utf-8")
    with pytest.raises(DatabaseError, match="rolled back"):
        connect(tmp_path / "a.db", "dry_run", mdir)
    raw = sqlite3.connect(tmp_path / "a.db")
    assert raw.execute("SELECT name FROM sqlite_master WHERE name='half_done'").fetchone() is None
    assert raw.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == LATEST
    raw.close()


def test_migration_gap_is_refused(tmp_path):
    mdir = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, mdir)
    (mdir / f"{LATEST + 2:04d}_skip.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(DatabaseError, match="without gaps"):
        connect(tmp_path / "a.db", "dry_run", mdir)


# ---- mode separation ----

def test_dry_run_database_cannot_be_opened_as_live(tmp_path):
    connect(tmp_path / "a.db", "dry_run").close()
    with pytest.raises(DatabaseError, match="separate files"):
        connect(tmp_path / "a.db", "live")


# ---- types ----

def test_decimal_roundtrip_is_exact_and_stored_as_text(db):
    lid = add_ledger(db, Decimal("0.10"))
    row = db.execute("SELECT amount, typeof(amount) AS t FROM ledger_entries WHERE id=?", (lid,)).fetchone()
    assert row["amount"] == Decimal("0.10") and isinstance(row["amount"], Decimal)
    assert str(row["amount"]) == "0.10"
    assert row["t"] == "text"


def test_float_money_is_rejected(db):
    with pytest.raises((TypeError, sqlite3.ProgrammingError), match="float"):
        add_ledger(db, 0.1)
    assert db.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0] == 0


def test_naive_datetime_is_rejected(db):
    with pytest.raises((ValueError, sqlite3.ProgrammingError)):
        db.execute("INSERT INTO db_meta (key, value) VALUES (?, ?)", ("x", datetime(2026, 1, 1)))


def test_datetime_roundtrip_is_aware_utc(db):
    inst = add_instrument(db)
    berlin = timezone(timedelta(hours=1))
    db.execute(
        "INSERT INTO price_observations (instrument_id, source, price, currency, received_at, market_open, validity)"
        " VALUES (?,?,?,?,?,?,?)",
        (inst, "t212_position", Decimal("11.518"), "EUR", datetime(2026, 12, 9, 11, 0, tzinfo=berlin), 1, "valid"),
    )
    got = db.execute("SELECT received_at FROM price_observations").fetchone()[0]
    assert got == datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    assert got.tzinfo is not None


# ---- integrity guarantees ----

def test_ledger_is_append_only(db):
    lid = add_ledger(db, Decimal("45"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE ledger_entries SET amount=? WHERE id=?", (Decimal("50"), lid))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM ledger_entries WHERE id=?", (lid,))


def test_decisions_are_immutable(db):
    did = add_decision(db, add_instrument(db))
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE decisions SET outcome='rejected' WHERE id=?", (did,))


def test_foreign_keys_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        add_decision(db, inst=999)


def test_only_one_open_dip_cycle_per_instrument(db):
    inst = add_instrument(db)
    first = add_cycle(db, inst)
    with pytest.raises(sqlite3.IntegrityError):
        add_cycle(db, inst)
    db.execute("UPDATE dip_cycles SET ended_at=?, end_reason='new_high' WHERE id=?", (T0, first))
    add_cycle(db, inst)  # allowed once the previous one is closed


def test_tranche_fires_once_per_cycle(db):
    inst = add_instrument(db)
    cycle = add_cycle(db, inst)
    d1 = add_decision(db, inst, cycle, 0, "small_dip")
    d2 = add_decision(db, inst, cycle, 0, "small_dip")
    db.execute("INSERT INTO cycle_tranches VALUES (?,?,?,?,?)", (cycle, "small", 0, d1, T0))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO cycle_tranches VALUES (?,?,?,?,?)", (cycle, "small", 0, d2, T0))


def test_dip_decision_requires_cycle_and_tranche(db):
    inst = add_instrument(db)
    with pytest.raises(sqlite3.IntegrityError):
        add_decision(db, inst, None, None, "small_dip")


def test_one_order_per_decision_and_one_unresolved_per_instrument(db):
    inst = add_instrument(db)
    d1, d2 = add_decision(db, inst), add_decision(db, inst)

    def order(decision, status="intent"):
        db.execute(
            "INSERT INTO orders (id, decision_id, instrument_id, requested_amount, order_type, status, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), decision, inst, Decimal("5"), "market", status, T0),
        )

    order(d1)
    with pytest.raises(sqlite3.IntegrityError):
        order(d1, "filled")        # second order for the same decision
    with pytest.raises(sqlite3.IntegrityError):
        order(d2)                  # second unresolved order for the instrument
    db.execute("UPDATE orders SET status='filled' WHERE decision_id=?", (d1,))
    order(d2)                      # fine once the first is resolved


def test_outbox_deduplicates(db):
    sql = "INSERT INTO notification_outbox (dedup_key, destination, body, created_at) VALUES (?,?,?,?)"
    db.execute(sql, ("new_high:2026-12-09", "chat", "New high", T0))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(sql, ("new_high:2026-12-09", "chat", "New high again", T0))


# ---- transactions and backup ----

def test_transaction_rolls_back_on_error(db):
    with pytest.raises(RuntimeError):
        with transaction(db):
            add_ledger(db, Decimal("45"))
            raise RuntimeError("boom")
    assert db.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0] == 0


def test_backup_is_a_readable_copy(db, tmp_path):
    add_ledger(db, Decimal("45"))
    dest = backup(db, tmp_path / "backups")
    copy = sqlite3.connect(dest)
    assert copy.execute("SELECT amount FROM ledger_entries").fetchone()[0] == "45"
    copy.close()
    assert backup(db, tmp_path / "backups") != dest  # never overwrites


def test_utc_now_is_aware():
    assert utc_now().tzinfo is not None
