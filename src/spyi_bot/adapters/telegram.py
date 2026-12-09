"""Minimal Telegram Bot API client (sendMessage, getUpdates) over HTTPS.

Bot API basics used here (https://core.telegram.org/bots/api): requests go to
https://api.telegram.org/bot<token>/<method> as JSON POST; responses are {"ok": true, "result": ...}
or {"ok": false, "error_code": n, "description": "...", "parameters": {"retry_after": s}}.
The token is part of the URL, so URLs are never logged or put into error messages.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

API_BASE = "https://api.telegram.org"
MAX_TEXT = 4000   # Telegram's limit is 4096 characters per message


class TelegramError(Exception):
    def __init__(self, message: str, code: int | None = None, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class IncomingMessage:
    update_id: int
    chat_id: int
    user_id: int | None
    text: str


Transport = Callable[[str, dict, float], tuple[int, bytes]]


def urllib_post_json(url: str, payload: dict, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


class TelegramClient:
    def __init__(self, token: str, transport: Transport = urllib_post_json, timeout_s: float = 15.0) -> None:
        if not token or ":" not in token:
            raise ValueError("Telegram bot token looks malformed")
        self._token = token
        self._transport = transport
        self._timeout = timeout_s

    def __repr__(self) -> str:
        return "TelegramClient(<token hidden>)"

    def send_message(self, chat_id: str | int, text: str) -> None:
        if len(text) > MAX_TEXT:
            text = text[: MAX_TEXT - 20] + "\n… (truncated)"
        self._call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                   self._timeout)

    def get_updates(self, offset: int | None, timeout_s: int = 0) -> list[IncomingMessage]:
        """Long-poll for new messages. Only text messages are returned; other updates are skipped."""
        payload: dict = {"timeout": timeout_s, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload, timeout_s + self._timeout)
        messages = []
        for upd in result if isinstance(result, list) else []:
            if not isinstance(upd, dict) or not isinstance(upd.get("update_id"), int):
                continue
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            text = msg.get("text")
            if isinstance(chat.get("id"), int) and isinstance(text, str):
                messages.append(IncomingMessage(upd["update_id"], chat["id"],
                                                sender.get("id") if isinstance(sender.get("id"), int) else None,
                                                text))
            else:
                messages.append(IncomingMessage(upd["update_id"], 0, None, ""))   # keeps offset moving
        return messages

    def _call(self, method: str, payload: dict, timeout: float) -> object:
        url = f"{API_BASE}/bot{self._token}/{method}"
        try:
            status, body = self._transport(url, payload, timeout)
        except (OSError, TimeoutError) as e:
            raise TelegramError(f"{method}: network error {type(e).__name__}") from None
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TelegramError(f"{method}: HTTP {status}, response not JSON", status) from None
        if status == 200 and isinstance(data, dict) and data.get("ok") is True:
            return data.get("result")
        if not isinstance(data, dict):
            raise TelegramError(f"{method}: HTTP {status}, unexpected response", status)
        code = data.get("error_code", status)
        desc = str(data.get("description", ""))
        params = data.get("parameters")
        retry = params.get("retry_after") if isinstance(params, dict) else None
        raise TelegramError(f"{method}: {code} {desc}".strip(), code, retry if isinstance(retry, int) else None)
