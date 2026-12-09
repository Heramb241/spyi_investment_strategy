"""Telegram notifications through the notification_outbox table (spec §8).

Messages are first written to the outbox (dedup_key UNIQUE → no duplicates), then sent by flush().
A Telegram outage only leaves rows pending; it never touches strategy state or raises into the loop.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from spyi_bot.adapters.telegram import TelegramClient, TelegramError
from spyi_bot.config import Settings
from spyi_bot.db.connection import utc_now
from spyi_bot.events import record_event
from spyi_bot.reports import summary
from spyi_bot.runner import TickResult

MAX_ATTEMPTS = 10
QUIET_CHECKS = {"price_confirmed"}   # "waiting for the 2nd poll" isn't worth a message


def enqueue(conn: sqlite3.Connection, dedup_key: str, body: str, destination: str = "operator",
            now: datetime | None = None) -> bool:
    """Queue a message once. Returns False if this dedup_key was already queued."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO notification_outbox (dedup_key, destination, body, created_at) VALUES (?,?,?,?)",
        (dedup_key, destination, body, now or utc_now()),
    )
    return cur.rowcount == 1


@dataclass(frozen=True)
class FlushResult:
    sent: int
    failed: int
    pending: int


def flush(conn: sqlite3.Connection, client: TelegramClient, chat_id: str, now: datetime | None = None) -> FlushResult:
    now = now or utc_now()
    sent = failed = 0
    rows = conn.execute(
        "SELECT id, body, attempts, last_attempt_at FROM notification_outbox WHERE status = 'pending' ORDER BY id"
    ).fetchall()
    for r in rows:
        if r["last_attempt_at"] is not None and now < r["last_attempt_at"] + _backoff(r["attempts"]):
            continue
        try:
            client.send_message(chat_id, r["body"])
        except TelegramError as e:
            attempts = r["attempts"] + 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
            conn.execute("UPDATE notification_outbox SET attempts = ?, last_attempt_at = ?, status = ? WHERE id = ?",
                         (attempts, now, status, r["id"]))
            if status == "failed":
                failed += 1
                record_event(conn, "error", "telegram", "notification_failed", {"outbox_id": r["id"], "error": str(e)})
            if e.code == 429 or e.code is None:
                break   # rate limited or network down: stop this round, try again later
            continue
        conn.execute("UPDATE notification_outbox SET attempts = attempts + 1, last_attempt_at = ?, status = 'sent'"
                     " WHERE id = ?", (now, r["id"]))
        sent += 1
    pending = conn.execute("SELECT COUNT(*) FROM notification_outbox WHERE status = 'pending'").fetchone()[0]
    return FlushResult(sent, failed, pending)


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** max(attempts - 1, 0), 3600))


# ---- what to say ----

def notify_tick(conn: sqlite3.Connection, result: TickResult, now: datetime) -> int:
    """Queue messages for the noteworthy parts of one tick. Returns how many were queued."""
    queued = 0
    if result.allocation:
        a = result.allocation
        text = (f"📅 New month {a.period}: regular pot +€{a.regular_added} → €{a.after.regular}, "
                f"reserve +€{a.reserve_added} → €{a.after.reserve}")
        if a.regular_excess or a.reserve_excess:
            text += f"\n€{a.regular_excess + a.reserve_excess} over the caps stays unallocated."
        queued += enqueue(conn, f"month:{a.period}", text, now=now)

    poll = result.poll
    if poll.high_event and poll.high_event.type == "new_high_confirmed":
        queued += enqueue(conn, f"high:{poll.observation_id}",
                          f"📈 New market high €{poll.high_event.new_high} (was €{poll.high_event.old_high}). "
                          "Dip cycle reset.", now=now)
    elif poll.high_event and poll.high_event.type == "initialized":
        queued += enqueue(conn, f"high_init:{poll.observation_id}",
                          f"Market high set to €{poll.high_event.new_high} (first valid price).", now=now)

    if poll.status == "error" or (poll.validity and poll.validity not in ("valid", "market_closed")):
        hour = now.strftime("%Y-%m-%dT%H")
        kind = poll.validity or "error"
        queued += enqueue(conn, f"problem:{kind}:{hour}", f"⚠️ Price problem ({kind}): {poll.detail}", now=now)

    applied, ev = result.applied, result.evaluation
    if applied and applied.cycle_action == "open":
        queued += enqueue(conn, f"cycle_open:{applied.cycle_id}",
                          f"📉 Dip cycle opened: price {ev.drawdown_pct:.2f}% below high €{ev.cycle.reference_high}.",
                          now=now)
    if applied and applied.decision_id and ev and ev.decision:
        d = ev.decision
        check = (d.rejection_reason or "").split(":", 1)[0]
        if d.approved:
            dd = f" at {d.drawdown_pct:.2f}% drawdown" if d.drawdown_pct is not None else ""
            text = (f"🛒 [DRY-RUN] {d.explain()}\nPrice €{d.price}{dd}. "
                    f"{d.pot.capitalize()} pot €{d.pot_balance_before} → €{d.pot_balance_after}.")
            queued += enqueue(conn, f"decision:{applied.decision_id}", text, now=now)
        elif check not in QUIET_CHECKS:
            queued += enqueue(conn, f"decision:{applied.decision_id}", f"⛔ Blocked: {d.explain()}", now=now)
    return queued


class TelegramLink:
    """Receives commands (long polling) and sends queued messages. Errors are logged, never raised."""

    def __init__(self, conn: sqlite3.Connection, client: TelegramClient, handler, chat_id: str,
                 now=utc_now) -> None:
        from spyi_bot.commands import load_offset   # local import: commands imports reports, not us
        self.conn = conn
        self.client = client
        self.handler = handler
        self.chat_id = chat_id
        self.now = now
        self.offset = load_offset(conn)
        self._last_error_hour: str | None = None

    def poll_commands(self, timeout_s: int) -> bool:
        """One getUpdates round. Returns False if Telegram was unreachable."""
        from spyi_bot.commands import save_offset
        try:
            messages = self.client.get_updates(self.offset, timeout_s)
        except TelegramError as e:
            self._log_error("get_updates_failed", e)
            return False
        for m in messages:
            reply = self.handler.handle(m)
            if reply:
                enqueue(self.conn, f"reply:{m.update_id}", reply, now=self.now())
            self.offset = m.update_id + 1
            save_offset(self.conn, self.offset)
        if messages:
            self.flush()
        return True

    def flush(self) -> FlushResult | None:
        try:
            return flush(self.conn, self.client, self.chat_id, self.now())
        except Exception as e:   # never let notifications break the trading loop
            self._log_error("flush_crashed", e)
            return None

    def _log_error(self, event_type: str, e: Exception) -> None:
        hour = self.now().strftime("%Y-%m-%dT%H")
        if hour != self._last_error_hour:   # at most one per hour in the log
            self._last_error_hour = hour
            record_event(self.conn, "warning", "telegram", event_type, {"error": str(e)})


def maybe_daily_summary(conn: sqlite3.Connection, settings: Settings, instrument_id: int, now: datetime,
                        force: bool = False) -> bool:
    """Queue today's summary once, after the configured local time on weekdays.
    force=True (end of a --session day) sends it now even if that time hasn't come yet."""
    tz = ZoneInfo(settings.prices.display_timezone)
    local = now.astimezone(tz)
    hh, mm = (int(x) for x in settings.telegram.daily_summary_time.split(":"))
    if not force and (local.weekday() >= 5 or local.time() < time(hh, mm)):
        return False
    return enqueue(conn, f"daily:{local.date().isoformat()}",
                   "🗒 Daily summary\n\n" + summary(conn, settings, instrument_id, now), now=now)
