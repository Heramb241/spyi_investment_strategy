import json
import logging

import pytest

from spyi_bot.db import connect
from spyi_bot.events import LOGGER_NAME, record_event, redact, register_secret, setup_logging


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "e.db", "dry_run")
    yield c
    c.close()


@pytest.fixture
def log_file(tmp_path):
    setup_logging(tmp_path / "logs")
    yield tmp_path / "logs" / "spyi_bot.jsonl"
    logger = logging.getLogger(LOGGER_NAME)
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)


def test_registered_secret_and_auth_header_redacted():
    register_secret("super-secret-value-123")
    text = redact("key=super-secret-value-123 header Authorization: Basic YWJjZGVmZ2hpams6bG1ub3A=")
    assert "super-secret-value-123" not in text and "YWJjZGVmZ2hpams6" not in text
    assert "Basic ***" in text


def test_event_written_to_db_and_json_log(conn, log_file):
    register_secret("tok-abcdef-999")
    eid = record_event(conn, "warning", "market", "price_stale", {"price": "11.5", "leak": "tok-abcdef-999"}, "corr-1")
    row = conn.execute("SELECT severity, component, event_type, correlation_id, details_json FROM system_events"
                       " WHERE id=?", (eid,)).fetchone()
    assert (row["severity"], row["component"], row["event_type"], row["correlation_id"]) == \
        ("warning", "market", "price_stale", "corr-1")
    assert "tok-abcdef-999" not in row["details_json"]
    for h in logging.getLogger(LOGGER_NAME).handlers:
        h.flush()
    line = json.loads(log_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert line["event"] == "price_stale" and line["component"] == "market" and line["level"] == "warning"
    assert line["correlation_id"] == "corr-1" and line["details"]["leak"] == "***"


def test_setup_logging_is_idempotent(tmp_path, log_file):
    from logging.handlers import RotatingFileHandler
    setup_logging(tmp_path / "logs")
    handlers = logging.getLogger(LOGGER_NAME).handlers
    assert sum(isinstance(h, RotatingFileHandler) for h in handlers) == 1


def test_unknown_severity_rejected(conn):
    with pytest.raises(ValueError):
        record_event(conn, "loud", "x", "y")
