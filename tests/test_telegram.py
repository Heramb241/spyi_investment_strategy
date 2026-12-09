"""Telegram adapter, outbox, notifications and access-controlled commands (fake transport, temp DB)."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from spyi_bot.adapters.telegram import IncomingMessage, TelegramClient, TelegramError
from spyi_bot.backtest import Clock
from spyi_bot.commands import CommandHandler, load_offset
from spyi_bot.config import load_settings
from spyi_bot.db import connect
from spyi_bot.db.state_repo import ensure_instrument, load_state
from spyi_bot.notifications import TelegramLink, enqueue, flush, maybe_daily_summary, notify_tick
from spyi_bot.runner import Bot
from tests.test_runner import Source

SETTINGS = load_settings(Path(__file__).resolve().parents[1] / "config" / "settings.toml")
TOKEN = "123456:FAKE-token-value"
CHAT = 555
STRANGER = 999
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)


class FakeTelegram:
    """Records sendMessage calls; serves queued getUpdates results; can fail."""

    def __init__(self):
        self.sent: list[tuple[object, str]] = []
        self.updates: list[dict] = []
        self.fail_with: tuple[int, dict] | None = None
        self.urls: list[str] = []

    def __call__(self, url, payload, timeout):
        self.urls.append(url)
        if self.fail_with:
            return self.fail_with[0], json.dumps(self.fail_with[1]).encode()
        method = url.rsplit("/", 1)[1]
        if method == "sendMessage":
            self.sent.append((payload["chat_id"], payload["text"]))
            return 200, json.dumps({"ok": True, "result": {"message_id": len(self.sent)}}).encode()
        if method == "getUpdates":
            offset = payload.get("offset") or 0
            result = [u for u in self.updates if u["update_id"] >= offset]
            return 200, json.dumps({"ok": True, "result": result}).encode()
        raise AssertionError(method)

    def say(self, update_id, text, chat=CHAT, user=CHAT):
        self.updates.append({"update_id": update_id, "message": {
            "message_id": update_id, "chat": {"id": chat, "type": "private"}, "from": {"id": user}, "text": text}})


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "t.db", "dry_run")
    iid = ensure_instrument(conn, SETTINGS, now=NOW)
    fake = FakeTelegram()
    clock = Clock()
    clock.t = NOW
    handler = CommandHandler(conn, SETTINGS, iid, CHAT, CHAT, now=clock, make_code=lambda: "424242")
    link = TelegramLink(conn, TelegramClient(TOKEN, transport=fake), handler, str(CHAT), now=clock)
    yield conn, iid, fake, clock, handler, link
    conn.close()


def msg(text, chat=CHAT, user=CHAT, uid=1):
    return IncomingMessage(uid, chat, user, text)


# ---- adapter ----

def test_client_parses_updates_and_hides_token():
    fake = FakeTelegram()
    fake.say(10, "/status")
    fake.updates.append({"update_id": 11, "edited_message": {}})   # non-text update still advances offset
    client = TelegramClient(TOKEN, transport=fake)
    msgs = client.get_updates(None, 0)
    assert [(m.update_id, m.chat_id, m.text) for m in msgs] == [(10, CHAT, "/status"), (11, 0, "")]
    assert TOKEN not in repr(client)


def test_client_error_has_code_retry_after_and_no_token():
    fake = FakeTelegram()
    fake.fail_with = (429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                            "parameters": {"retry_after": 7}})
    with pytest.raises(TelegramError) as exc:
        TelegramClient(TOKEN, transport=fake).send_message(CHAT, "hi")
    assert exc.value.code == 429 and exc.value.retry_after == 7 and TOKEN not in str(exc.value)


def test_network_error_wrapped():
    def broken(url, payload, timeout):
        raise TimeoutError()
    with pytest.raises(TelegramError, match="network"):
        TelegramClient(TOKEN, transport=broken).send_message(CHAT, "x")


def test_long_message_truncated():
    fake = FakeTelegram()
    TelegramClient(TOKEN, transport=fake).send_message(CHAT, "x" * 5000)
    assert len(fake.sent[0][1]) <= 4000 and fake.sent[0][1].endswith("(truncated)")


# ---- outbox ----

def test_outbox_dedup_and_send(env):
    conn, _, fake, clock, _, link = env
    assert enqueue(conn, "k1", "hello") is True
    assert enqueue(conn, "k1", "hello again") is False
    r = flush(conn, link.client, str(CHAT), NOW)
    assert r.sent == 1 and fake.sent == [(str(CHAT), "hello")]
    assert flush(conn, link.client, str(CHAT), NOW).sent == 0   # never sent twice


def test_outbox_retries_with_backoff_then_sends(env):
    conn, _, fake, _, _, link = env
    enqueue(conn, "k", "msg")
    fake.fail_with = (502, {"ok": False, "error_code": 502, "description": "Bad Gateway"})
    r = flush(conn, link.client, str(CHAT), NOW)
    assert r.sent == 0 and r.pending == 1
    fake.fail_with = None
    assert flush(conn, link.client, str(CHAT), NOW + timedelta(seconds=10)).sent == 0   # backoff 30 s
    assert flush(conn, link.client, str(CHAT), NOW + timedelta(seconds=31)).sent == 1


def test_outbox_gives_up_after_max_attempts(env):
    conn, _, fake, _, _, link = env
    enqueue(conn, "k", "msg")
    fake.fail_with = (400, {"ok": False, "error_code": 400, "description": "chat not found"})
    t = NOW
    for _ in range(10):
        flush(conn, link.client, str(CHAT), t)
        t += timedelta(hours=2)
    row = conn.execute("SELECT status, attempts FROM notification_outbox").fetchone()
    assert row["status"] == "failed" and row["attempts"] == 10


def test_telegram_outage_never_raises(env):
    conn, _, fake, _, _, link = env
    def broken(url, payload, timeout):
        raise OSError("down")
    link.client = TelegramClient(TOKEN, transport=broken)
    enqueue(conn, "k", "msg")
    assert link.poll_commands(0) is False
    link.flush()   # no exception
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "pending"


# ---- access control ----

@pytest.mark.parametrize(("chat", "user"), [(STRANGER, STRANGER), (CHAT, STRANGER), (STRANGER, CHAT)])
def test_strangers_are_ignored_and_logged(env, chat, user):
    conn, _, _, _, handler, _ = env
    assert handler.handle(msg("/pause", chat, user)) is None
    assert load_state(conn, env[1]).paused is False
    assert conn.execute("SELECT COUNT(*) FROM system_events WHERE event_type='unauthorized_command'").fetchone()[0] == 1


# ---- read-only commands ----

def test_help_and_unknown(env):
    handler = env[4]
    assert "/pause" in handler.handle(msg("/help"))
    assert "Unknown command" in handler.handle(msg("/buy 100"))


def test_read_only_commands_on_empty_db(env):
    handler = env[4]
    assert "DRY-RUN" in handler.handle(msg("/status"))
    assert "No valid price" in handler.handle(msg("/price"))
    assert "Regular pot €0" in handler.handle(msg("/budget"))
    assert "No decisions" in handler.handle(msg("/history"))
    assert "No orders" in handler.handle(msg("/orders"))
    assert "SPYId_EQ" in handler.handle(msg("/rules"))
    assert "Database: ok" in handler.handle(msg("/health"))
    assert "SPYI bot" in handler.handle(msg("/report"))


def test_command_with_bot_suffix(env):
    assert "DRY-RUN" in env[4].handle(msg("/status@my_spyi_bot"))


# ---- control commands ----

def test_pause_blocks_and_resume_needs_code(env):
    conn, iid, _, clock, handler, _ = env
    assert "Paused" in handler.handle(msg("/pause holiday"))
    st = load_state(conn, iid)
    assert st.paused is True
    assert "holiday" in handler.handle(msg("/status"))
    reply = handler.handle(msg("/resume"))
    assert "/confirm 424242" in reply
    assert load_state(conn, iid).paused is True          # not resumed yet
    assert "Resumed" in handler.handle(msg("/confirm 424242"))
    assert load_state(conn, iid).paused is False
    events = [r[0] for r in conn.execute("SELECT event_type FROM system_events WHERE component IN ('control','telegram')")]
    assert "paused" in events and "resumed" in events and "control_command" in events


def test_wrong_code_is_single_use(env):
    conn, iid, _, _, handler, _ = env
    handler.handle(msg("/pause"))
    handler.handle(msg("/resume"))
    assert "Wrong" in handler.handle(msg("/confirm 000000"))
    assert "Wrong" in handler.handle(msg("/confirm 424242"))   # pending code was discarded
    assert load_state(conn, iid).paused is True


def test_code_expires(env):
    conn, iid, _, clock, handler, _ = env
    handler.handle(msg("/kill"))
    handler.handle(msg("/resume"))
    clock.t = NOW + timedelta(minutes=6)
    assert "expired" in handler.handle(msg("/confirm 424242"))
    assert load_state(conn, iid).paused is True


def test_resume_when_not_paused(env):
    assert env[4].handle(msg("/resume")) == "Not paused."


def test_dryrun_never_switches_to_live(env):
    reply = env[4].handle(msg("/dryrun"))
    assert "Already in DRY-RUN" in reply and SETTINGS.mode.dry_run is True


def test_confirm_code_not_logged(env):
    conn, _, _, _, handler, _ = env
    handler.handle(msg("/pause"))
    handler.handle(msg("/resume"))
    handler.handle(msg("/confirm 424242"))
    details = " ".join(r[0] or "" for r in conn.execute("SELECT details_json FROM system_events"))
    assert "424242" not in details


def test_paused_bot_makes_no_purchase(tmp_path):
    conn = connect(tmp_path / "p.db", "dry_run")
    clock = Clock()
    points = [(NOW + timedelta(minutes=5 * i), D(p)) for i, p in enumerate(["11.800", "11.680", "11.670"])]
    clock.t = points[0][0]
    iid = ensure_instrument(conn, SETTINGS, now=clock.t)
    CommandHandler(conn, SETTINGS, iid, CHAT, CHAT, now=clock).pause("test", kill=False)
    bot = Bot(conn, SETTINGS, Source(points, clock), iid, 166, now=clock)
    for t, _ in points:
        clock.t = t
        r = bot.tick()
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert r.evaluation.decision.rejection_reason.startswith("system_enabled")
    conn.close()


# ---- link: polling, offset, replies ----

def test_link_answers_and_persists_offset(env):
    conn, _, fake, _, _, link = env
    fake.say(20, "/status")
    fake.say(21, "/budget", chat=STRANGER, user=STRANGER)
    assert link.poll_commands(0) is True
    assert len(fake.sent) == 1 and "DRY-RUN" in fake.sent[0][1]
    assert load_offset(conn) == 22
    link2 = TelegramLink(conn, link.client, link.handler, str(CHAT))   # restart
    link2.poll_commands(0)
    assert len(fake.sent) == 1   # same updates not processed twice


# ---- notifications from ticks ----

def test_tick_notifications_and_dedup(tmp_path):
    conn = connect(tmp_path / "n.db", "dry_run")
    clock = Clock()
    points = [(NOW + timedelta(minutes=5 * i), D(p)) for i, p in enumerate(["11.800", "11.680", "11.670"])]
    clock.t = points[0][0]
    iid = ensure_instrument(conn, SETTINGS, now=clock.t)
    bot = Bot(conn, SETTINGS, Source(points, clock), iid, 166, now=clock)
    for t, _ in points:
        clock.t = t
        notify_tick(conn, bot.tick(), t)
    bodies = [r[0] for r in conn.execute("SELECT body FROM notification_outbox ORDER BY id")]
    assert any(b.startswith("📅 New month 2026-12") for b in bodies)
    assert any("Market high set to €11.800" in b for b in bodies)
    assert any(b.startswith("📉 Dip cycle opened") for b in bodies)
    assert any(b.startswith("🛒 [DRY-RUN] small_dip #1 €5") for b in bodies)
    assert not any("price_confirmed" in b for b in bodies)   # quiet rejections not sent
    conn.close()


def test_daily_summary_once_after_time_on_weekdays(env):
    conn, iid, *_ = env
    thursday_before = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)    # 17:00 Berlin
    thursday_after = datetime(2026, 12, 10, 16, 50, tzinfo=timezone.utc)    # 17:50 Berlin
    saturday = datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)
    assert maybe_daily_summary(conn, SETTINGS, iid, thursday_before) is False
    assert maybe_daily_summary(conn, SETTINGS, iid, thursday_after) is True
    assert maybe_daily_summary(conn, SETTINGS, iid, thursday_after + timedelta(hours=1)) is False
    assert maybe_daily_summary(conn, SETTINGS, iid, saturday) is False
