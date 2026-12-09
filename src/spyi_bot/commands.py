"""Telegram commands (spec §8). Only the allowlisted chat + user is answered; everyone else is ignored
and logged. Read-only commands report from the database; control commands can only make the bot
safer (/pause, /kill) or undo a pause after a confirmation code (/resume → /confirm). Nothing here
can switch to live trading or change limits.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable
from zoneinfo import ZoneInfo

from spyi_bot.adapters.telegram import IncomingMessage
from spyi_bot.config import Settings
from spyi_bot.db.connection import transaction, utc_now
from spyi_bot.db.state_repo import load_state
from spyi_bot.events import record_event
from spyi_bot.ledger import has_unresolved_order, open_cycle_state, pot_balances
from spyi_bot.reports import config_summary, summary
from spyi_bot.strategy.formulas import drawdown_pct, trigger_price

HELP = """SPYI bot commands
Read-only:
/status – mode, pause state, last price
/price – price, high, drawdown, next triggers
/budget – pots and this month's allocation
/history – recent decisions
/orders – recent orders
/rules – active strategy settings
/health – database, broker, notifications
/report – full summary
Control:
/pause [reason] – stop new purchases now
/kill – emergency stop of all new purchases
/resume – resume (asks for a confirmation code)
/confirm <code> – confirm a resume
/dryrun – show mode (live mode can't be enabled here)"""


@dataclass
class _PendingResume:
    code: str
    expires_at: datetime


class CommandHandler:
    def __init__(
        self, conn: sqlite3.Connection, settings: Settings, instrument_id: int,
        allowed_chat_id: int, allowed_user_id: int, now: Callable[[], datetime] = utc_now,
        make_code: Callable[[], str] = lambda: f"{secrets.randbelow(1_000_000):06d}",
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.iid = instrument_id
        self.allowed_chat_id = allowed_chat_id
        self.allowed_user_id = allowed_user_id
        self.now = now
        self.make_code = make_code
        self.tz = ZoneInfo(settings.prices.display_timezone)
        self._pending: _PendingResume | None = None

    # ---- entry point ----

    def handle(self, msg: IncomingMessage) -> str | None:
        if not msg.text:
            return None
        if msg.chat_id != self.allowed_chat_id or msg.user_id != self.allowed_user_id:
            record_event(self.conn, "warning", "telegram", "unauthorized_command",
                         {"chat_id": msg.chat_id, "user_id": msg.user_id, "text": msg.text[:50]})
            return None
        parts = msg.text.strip().split()
        cmd = parts[0].split("@", 1)[0].lower() if parts else ""
        args = parts[1:]
        handlers = {
            "/start": lambda: HELP, "/help": lambda: HELP, "/status": self.status, "/price": self.price,
            "/budget": self.budget, "/history": self.history, "/orders": self.orders,
            "/rules": lambda: config_summary(self.settings), "/health": self.health,
            "/report": lambda: summary(self.conn, self.settings, self.iid, self.now()),
            "/pause": lambda: self.pause(" ".join(args) or "no reason given", kill=False),
            "/kill": lambda: self.pause("emergency kill", kill=True),
            "/resume": self.resume, "/confirm": lambda: self.confirm(args[0] if args else ""),
            "/dryrun": self.dryrun,
        }
        fn = handlers.get(cmd)
        if fn is None:
            return "Unknown command. Send /help for the list."
        if cmd in ("/pause", "/kill", "/resume", "/confirm", "/dryrun"):
            record_event(self.conn, "info", "telegram", "control_command",
                         {"command": cmd, "user_id": msg.user_id, "args": " ".join(args)[:50] if cmd != "/confirm" else "***"})
        return fn()

    # ---- read-only ----

    def status(self) -> str:
        st = load_state(self.conn, self.iid)
        mode = "DRY-RUN" if self.settings.mode.dry_run else "LIVE"
        pause = f"PAUSED ({self._pause_reason()})" if st.paused else "active"
        last = self._last_observation()
        if last is None:
            seen = "no price seen yet"
        else:
            seen = (f"last price €{last['price']} [{last['validity']}] at "
                    f"{last['received_at'].astimezone(self.tz):%d %b %H:%M}")
        return f"Mode: {mode}, {pause}\n{seen}\nMarket high: {self._fmt(st.high.market_high)}"

    def price(self) -> str:
        st = load_state(self.conn, self.iid)
        row = self.conn.execute(
            "SELECT price, received_at FROM price_observations WHERE instrument_id = ? AND validity = 'valid'"
            " ORDER BY id DESC LIMIT 1", (self.iid,)).fetchone()
        if row is None or st.high.market_high is None:
            return "No valid price recorded yet."
        high = st.high.market_high
        dd = drawdown_pct(high, row["price"])
        cycle = open_cycle_state(self.conn, self.iid)
        nxt = [f"-{t.drawdown_pct}% → €{trigger_price(high, t.drawdown_pct):.3f}"
               for i, t in enumerate(self.settings.small_dips.tranches) if not cycle or i not in cycle.fired_small]
        nxt += [f"-{t.drawdown_pct}% → €{trigger_price(high, t.drawdown_pct):.3f} (steep)"
                for i, t in enumerate(self.settings.steep_dips.tranches) if not cycle or i not in cycle.fired_steep]
        return (f"SPYI €{row['price']} at {row['received_at'].astimezone(self.tz):%d %b %H:%M} ({self.settings.instrument.currency})\n"
                f"High €{high}, drawdown {dd:.2f}%\n"
                f"Next triggers: {', '.join(nxt) if nxt else 'none left this cycle'}")

    def budget(self) -> str:
        pots = pot_balances(self.conn)
        local = self.now().astimezone(self.tz)
        period = f"{local.year:04d}-{local.month:02d}"
        rows = {r["pot"]: r for r in self.conn.execute("SELECT * FROM budget_periods WHERE period = ?", (period,))}
        lines = [f"Regular pot €{pots.regular} (cap €{self.settings.budget.regular_cap})",
                 f"Reserve pot €{pots.reserve} (cap €{self.settings.budget.reserve_cap})"]
        if rows:
            lines.append(f"{period}: +€{rows['regular']['allocated']} regular, +€{rows['reserve']['allocated']} reserve")
            excess = rows["regular"]["excess_unallocated"] + rows["reserve"]["excess_unallocated"]
            if excess:
                lines.append(f"€{excess} over the caps stays unallocated")
        else:
            lines.append(f"{period}: not allocated yet (happens on the first poll of the month)")
        return "\n".join(lines)

    def history(self) -> str:
        rows = self.conn.execute(
            "SELECT created_at, trigger_type, proposed_amount, outcome, rejection_reason FROM decisions"
            " WHERE instrument_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 8", (self.iid,)).fetchall()
        if not rows:
            return "No decisions yet."
        out = ["Recent decisions:"]
        for r in rows:
            verdict = "✅" if r["outcome"] == "approved" else f"⛔ {r['rejection_reason']}"
            out.append(f"{r['created_at'].astimezone(self.tz):%d %b %H:%M} {r['trigger_type']} €{r['proposed_amount']} {verdict}")
        return "\n".join(out)

    def orders(self) -> str:
        rows = self.conn.execute(
            "SELECT o.created_at, o.status, o.requested_amount, e.price, e.quantity FROM orders o"
            " LEFT JOIN executions e ON e.order_id = o.id WHERE o.instrument_id = ?"
            " ORDER BY o.created_at DESC LIMIT 5", (self.iid,)).fetchall()
        unresolved = "yes" if has_unresolved_order(self.conn, self.iid) else "none"
        if not rows:
            return f"No orders yet. Unresolved: {unresolved}."
        out = [f"Unresolved orders: {unresolved}", "Recent:"]
        for r in rows:
            fill = f" {r['quantity']} @ €{r['price']}" if r["price"] is not None else ""
            out.append(f"{r['created_at'].astimezone(self.tz):%d %b %H:%M} €{r['requested_amount']} {r['status']}{fill}")
        return "\n".join(out)

    def health(self) -> str:
        self.conn.execute("SELECT 1").fetchone()
        last = self._last_observation()
        age = (f"{(self.now() - last['received_at']).total_seconds() / 60:.0f} min ago" if last else "never")
        errors = self.conn.execute(
            "SELECT event_type, COUNT(*) AS n FROM system_events WHERE severity IN ('error','critical')"
            " AND created_at >= ? GROUP BY event_type", (self.now() - timedelta(days=1),)).fetchall()
        outbox = {r["status"]: r["n"] for r in self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM notification_outbox GROUP BY status")}
        err_txt = ", ".join(f"{r['event_type']} ×{r['n']}" for r in errors) or "none"
        return (f"Database: ok\nLast price poll: {age} (only during market hours)\n"
                f"Errors last 24 h: {err_txt}\n"
                f"Notifications: {outbox.get('sent', 0)} sent, {outbox.get('pending', 0)} pending, "
                f"{outbox.get('failed', 0)} failed")

    # ---- control ----

    def pause(self, reason: str, kill: bool) -> str:
        text = f"{'KILL' if kill else 'paused'} via Telegram: {reason}"[:200]
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE strategy_state SET paused = 1, pause_reason = ?, state_version = state_version + 1,"
                " updated_at = ? WHERE instrument_id = ?", (text, self.now(), self.iid))
            record_event(self.conn, "warning", "control", "killed" if kill else "paused", {"reason": text})
        self._pending = None
        if kill:
            return "🛑 Emergency stop: no new purchases will be made. Use /resume to start again."
        return "⏸ Paused: no new purchases. Monitoring and reports continue. Use /resume to start again."

    def resume(self) -> str:
        if not load_state(self.conn, self.iid).paused:
            return "Not paused."
        code = self.make_code()
        minutes = self.settings.telegram.resume_confirmation_minutes
        self._pending = _PendingResume(code, self.now() + timedelta(minutes=minutes))
        return (f"To resume automated purchases, send /confirm {code} within {minutes} min.\n"
                "Reconciliation: dry-run has no broker orders to reconcile.")

    def confirm(self, code: str) -> str:
        pending, self._pending = self._pending, None   # one attempt only
        if pending is None or self.now() > pending.expires_at or not secrets.compare_digest(code, pending.code):
            return "Wrong or expired code. Send /resume to get a new one."
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE strategy_state SET paused = 0, pause_reason = NULL, state_version = state_version + 1,"
                " updated_at = ? WHERE instrument_id = ?", (self.now(), self.iid))
            record_event(self.conn, "warning", "control", "resumed", {})
        return "▶️ Resumed. Automated (dry-run) purchases are allowed again."

    def dryrun(self) -> str:
        if self.settings.mode.dry_run:
            return ("Already in DRY-RUN. Live trading doesn't exist in this version and can't be enabled "
                    "from Telegram.")
        return "Live mode is configured outside Telegram; it can't be changed here."

    # ---- helpers ----

    def _last_observation(self):
        return self.conn.execute(
            "SELECT price, validity, received_at FROM price_observations WHERE instrument_id = ?"
            " ORDER BY id DESC LIMIT 1", (self.iid,)).fetchone()

    def _pause_reason(self) -> str:
        row = self.conn.execute("SELECT pause_reason FROM strategy_state WHERE instrument_id = ?", (self.iid,)).fetchone()
        return row["pause_reason"] or "no reason"

    @staticmethod
    def _fmt(value: Decimal | None) -> str:
        return f"€{value}" if value is not None else "not set yet"


def load_offset(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM db_meta WHERE key = 'telegram_offset'").fetchone()
    return int(row["value"]) if row else None


def save_offset(conn: sqlite3.Connection, offset: int) -> None:
    conn.execute("INSERT INTO db_meta (key, value) VALUES ('telegram_offset', ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(offset),))
