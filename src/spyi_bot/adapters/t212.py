"""Read-only Trading 212 adapter (milestone 4).

Only GET requests exist in this module (v1 hard rule). Endpoints, fields and rate limits are from
the official docs, see docs/t212_api_notes.md. Broker JSON never leaves this module: callers get
the small frozen models below, with Decimal money.

Reliability:
  * per-endpoint client-side spacing matching the documented rate limits
  * timeouts; bounded retries with exponential backoff + jitter for network errors, 5xx and 429
  * 429 waits for x-ratelimit-reset / Retry-After (bounded), never hammering
  * 401/403/404/malformed responses are not retried
Errors never contain the Authorization header or secrets.
"""

from __future__ import annotations

import base64
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping, Protocol

from spyi_bot.adapters.schedule import MarketEvent, MarketSchedule

# ---- errors ----


class T212Error(Exception):
    """Any failure talking to Trading 212. The bot must treat it as 'state unknown' (fail closed)."""


class T212AuthError(T212Error):
    """401: key/secret wrong or revoked."""


class T212PermissionError(T212Error):
    """403: key lacks the scope for this endpoint."""


class T212RateLimited(T212Error):
    """429 and the wait would be too long."""


class T212Unavailable(T212Error):
    """Network error, timeout, or 5xx after all retries."""


class T212BadResponse(T212Error):
    """Response not in the documented shape."""


class PositionNotFound(T212Error):
    """The instrument isn't held, so T212 offers no price for it."""


class InstrumentMismatch(T212Error):
    """Configured ticker/ISIN/currency doesn't match Trading 212's metadata (D30)."""


# ---- models ----


@dataclass(frozen=True)
class PositionPrice:
    ticker: str
    price: Decimal          # currentPrice, instrument currency, per share
    quantity: Decimal
    currency: str
    received_at: datetime   # when we received it (T212 gives no timestamp)


@dataclass(frozen=True)
class CashBalance:
    available_to_trade: Decimal
    reserved_for_orders: Decimal
    currency: str
    received_at: datetime


@dataclass(frozen=True)
class InstrumentInfo:
    ticker: str
    isin: str
    currency: str
    name: str
    type: str
    working_schedule_id: int


# ---- transport ----


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class Transport(Protocol):
    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse: ...


def urllib_get(url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse:
    """Default transport: HTTPS GET via the standard library. Raises OSError on network failure."""
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return HttpResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
    except urllib.error.HTTPError as e:
        return HttpResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")


@dataclass(frozen=True)
class Clock:
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    wall: Callable[[], float] = time.time          # Unix seconds, for x-ratelimit-reset
    utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)


# Documented per-account limits, expressed as minimum spacing between calls (seconds).
_MIN_SPACING = {
    "/equity/positions": 1.0,
    "/equity/account/summary": 5.0,
    "/equity/metadata/instruments": 50.0,
    "/equity/metadata/exchanges": 30.0,
}


class T212Client:
    MAX_ATTEMPTS = 3
    BACKOFF_BASE_S = 1.0
    MAX_RATE_LIMIT_WAIT_S = 60.0

    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_secret: str,
        *,
        transport: Transport = urllib_get,
        clock: Clock | None = None,
        jitter: Callable[[], float] = random.random,
        timeout_s: float = 15.0,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("Trading 212 base URL must be HTTPS")
        self._base = base_url.rstrip("/")
        token = base64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
        self._headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
        self._transport = transport
        self._clock = clock or Clock()
        self._jitter = jitter
        self._timeout = timeout_s
        self._last_call: dict[str, float] = {}

    def __repr__(self) -> str:  # never show headers
        return f"T212Client(base_url={self._base!r})"

    # ---- public read-only API ----

    def get_position_price(self, ticker: str, expected_currency: str) -> PositionPrice:
        data = self._get("/equity/positions", {"ticker": ticker})
        if not isinstance(data, list):
            raise T212BadResponse("positions: expected a list")
        for item in data:
            inst = _obj(item, "positions[]").get("instrument") or {}
            if _obj(inst, "positions[].instrument").get("ticker") != ticker:
                continue
            currency = _str(inst, "currency", "positions[].instrument")
            if currency != expected_currency:
                raise T212BadResponse(f"positions: {ticker} currency {currency}, expected {expected_currency}")
            price = _dec(item, "currentPrice", "positions[]")
            if price <= 0:
                raise T212BadResponse(f"positions: non-positive currentPrice for {ticker}")
            return PositionPrice(
                ticker=ticker,
                price=price,
                quantity=_dec(item, "quantity", "positions[]"),
                currency=currency,
                received_at=self._clock.utc_now(),
            )
        raise PositionNotFound(f"no open position for {ticker}; Trading 212 provides no price without one")

    def get_cash(self, expected_currency: str) -> CashBalance:
        data = _obj(self._get("/equity/account/summary"), "account summary")
        currency = _str(data, "currency", "account summary")
        if currency != expected_currency:
            raise T212BadResponse(f"account currency {currency}, expected {expected_currency}")
        cash = _obj(data.get("cash"), "account summary.cash")
        return CashBalance(
            available_to_trade=_dec(cash, "availableToTrade", "cash"),
            reserved_for_orders=_dec(cash, "reservedForOrders", "cash"),
            currency=currency,
            received_at=self._clock.utc_now(),
        )

    def get_instrument(self, ticker: str) -> InstrumentInfo:
        data = self._get("/equity/metadata/instruments")
        if not isinstance(data, list):
            raise T212BadResponse("instruments: expected a list")
        for item in data:
            if isinstance(item, dict) and item.get("ticker") == ticker:
                schedule_id = item.get("workingScheduleId")
                if not isinstance(schedule_id, (int, Decimal)) or isinstance(schedule_id, bool):
                    raise T212BadResponse(f"instruments: {ticker} has no workingScheduleId")
                return InstrumentInfo(
                    ticker=ticker,
                    isin=_str(item, "isin", "instrument"),
                    currency=_str(item, "currencyCode", "instrument"),
                    name=str(item.get("name") or ""),
                    type=str(item.get("type") or ""),
                    working_schedule_id=int(schedule_id),
                )
        raise InstrumentMismatch(f"ticker {ticker} not found in Trading 212 instrument metadata")

    def verify_instrument(self, ticker: str, isin: str, currency: str) -> InstrumentInfo:
        """D30: ticker + ISIN + currency must all match, else the bot must not run."""
        info = self.get_instrument(ticker)
        problems = []
        if info.isin != isin:
            problems.append(f"ISIN {info.isin} != configured {isin}")
        if info.currency != currency:
            problems.append(f"currency {info.currency} != configured {currency}")
        if problems:
            raise InstrumentMismatch(f"{ticker}: " + "; ".join(problems))
        return info

    def get_schedule(self, working_schedule_id: int) -> MarketSchedule:
        data = self._get("/equity/metadata/exchanges")
        if not isinstance(data, list):
            raise T212BadResponse("exchanges: expected a list")
        for exchange in data:
            for ws in _obj(exchange, "exchanges[]").get("workingSchedules") or []:
                if _obj(ws, "workingSchedules[]").get("id") != working_schedule_id:
                    continue
                events = []
                for ev in ws.get("timeEvents") or []:
                    ev = _obj(ev, "timeEvents[]")
                    try:
                        at = datetime.fromisoformat(_str(ev, "date", "timeEvents[]"))
                    except ValueError as e:
                        raise T212BadResponse(f"exchanges: bad event date {ev.get('date')!r}") from e
                    if at.tzinfo is None:
                        raise T212BadResponse("exchanges: event date without timezone")
                    events.append(MarketEvent(at.astimezone(timezone.utc), _str(ev, "type", "timeEvents[]")))
                return MarketSchedule(
                    exchange=str(exchange.get("name") or ""),
                    schedule_id=working_schedule_id,
                    events=tuple(sorted(events, key=lambda e: e.at)),
                    fetched_at=self._clock.utc_now(),
                )
        raise T212BadResponse(f"exchanges: working schedule {working_schedule_id} not found")

    # ---- HTTP core (GET only) ----

    def _get(self, path: str, params: Mapping[str, str] | None = None) -> object:
        url = self._base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        last_error: T212Error | None = None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            self._respect_spacing(path)
            try:
                resp = self._transport(url, self._headers, self._timeout)
            except (OSError, TimeoutError) as e:  # URLError is an OSError
                last_error = T212Unavailable(f"GET {path}: network error: {type(e).__name__}")
                self._backoff(attempt)
                continue

            if resp.status == 200:
                try:
                    return json.loads(resp.body.decode("utf-8"), parse_float=Decimal)
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    raise T212BadResponse(f"GET {path}: response is not valid JSON") from e
            if resp.status == 401:
                raise T212AuthError(f"GET {path}: 401 unauthorized (check key/secret)")
            if resp.status == 403:
                raise T212PermissionError(f"GET {path}: 403 forbidden (key lacks scope) {_snippet(resp.body)}")
            if resp.status == 429:
                wait = self._rate_limit_wait(resp.headers, attempt)
                if wait > self.MAX_RATE_LIMIT_WAIT_S:
                    raise T212RateLimited(f"GET {path}: 429, reset in {wait:.0f}s")
                last_error = T212RateLimited(f"GET {path}: 429 rate limited")
                self._clock.sleep(wait)
                continue
            if 500 <= resp.status < 600:
                last_error = T212Unavailable(f"GET {path}: HTTP {resp.status}")
                self._backoff(attempt)
                continue
            raise T212BadResponse(f"GET {path}: HTTP {resp.status} {_snippet(resp.body)}")
        assert last_error is not None
        raise last_error

    def _respect_spacing(self, path: str) -> None:
        spacing = _MIN_SPACING.get(path, 1.0)
        last = self._last_call.get(path)
        now = self._clock.monotonic()
        if last is not None and now - last < spacing:
            self._clock.sleep(spacing - (now - last))
        self._last_call[path] = self._clock.monotonic()

    def _backoff(self, attempt: int) -> None:
        if attempt < self.MAX_ATTEMPTS:
            self._clock.sleep(self.BACKOFF_BASE_S * 2 ** (attempt - 1) + self._jitter())

    def _rate_limit_wait(self, headers: Mapping[str, str], attempt: int) -> float:
        h = {k.lower(): v for k, v in headers.items()}
        try:
            if "x-ratelimit-reset" in h:
                return max(0.0, float(h["x-ratelimit-reset"]) - self._clock.wall()) + 0.5
            if "retry-after" in h:
                return max(0.0, float(h["retry-after"]))
        except ValueError:
            pass
        return self.BACKOFF_BASE_S * 2 ** (attempt - 1) + self._jitter()


# ---- parsing helpers ----


def _obj(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        raise T212BadResponse(f"{where}: expected an object")
    return value


def _str(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise T212BadResponse(f"{where}: missing or invalid {key!r}")
    return value


def _dec(obj: dict, key: str, where: str) -> Decimal:
    value = obj.get(key)
    if isinstance(value, bool) or value is None:
        raise T212BadResponse(f"{where}: missing {key!r}")
    try:
        d = Decimal(str(value))
    except InvalidOperation as e:
        raise T212BadResponse(f"{where}: {key!r} is not a number") from e
    if not d.is_finite():
        raise T212BadResponse(f"{where}: {key!r} is not finite")
    return d


def _snippet(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace").strip()
    return text[:200]
