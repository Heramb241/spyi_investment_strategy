"""Structured event log (spec §5.1 G), separate from the ledger.

Every event goes to the system_events table and to a rotating JSON-lines file
(logs/spyi_bot.jsonl). Secrets are redacted from both: registered secret values and anything
that looks like an Authorization header.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from spyi_bot.db.connection import utc_now

LOGGER_NAME = "spyi_bot"
_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING,
           "error": logging.ERROR, "critical": logging.CRITICAL}
_SECRETS: set[str] = set()
logging.getLogger(LOGGER_NAME).addHandler(logging.NullHandler())   # no stderr spam when not set up
_AUTH_PATTERN = re.compile(r"(Basic|Bearer)\s+[A-Za-z0-9+/=._-]{8,}", re.IGNORECASE)


def register_secret(value: str | None) -> None:
    """Values that must never appear in logs (API key, secret, bot token)."""
    if value and len(value) >= 4:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for s in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(s, "***")
    return _AUTH_PATTERN.sub(r"\1 ***", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "component": getattr(record, "component", record.name),
            "event": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", None),
            "details": getattr(record, "details", None),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return redact(json.dumps(payload, default=str, ensure_ascii=False))


def setup_logging(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Idempotent: attaches one rotating JSON file handler to the 'spyi_bot' logger."""
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    target = (log_dir / "spyi_bot.jsonl").resolve()
    for h in logger.handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename).resolve() == target:
            return logger
    handler = RotatingFileHandler(target, maxBytes=5_000_000, backupCount=20, encoding="utf-8")
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger


def record_event(
    conn: sqlite3.Connection,
    severity: str,
    component: str,
    event_type: str,
    details: dict | None = None,
    correlation_id: str | None = None,
) -> int:
    """Write one event to system_events and the JSON log. Returns the event id."""
    if severity not in _LEVELS:
        raise ValueError(f"unknown severity {severity!r}")
    details_json = redact(json.dumps(details, default=str, ensure_ascii=False)) if details is not None else None
    event_id = conn.execute(
        "INSERT INTO system_events (created_at, severity, component, correlation_id, event_type, details_json)"
        " VALUES (?,?,?,?,?,?)",
        (utc_now(), severity, component, correlation_id, event_type, details_json),
    ).lastrowid
    logging.getLogger(f"{LOGGER_NAME}.{component}").log(
        _LEVELS[severity], event_type,
        extra={"component": component, "correlation_id": correlation_id,
               "details": json.loads(details_json) if details_json else None, "event_id": event_id},
    )
    return event_id
