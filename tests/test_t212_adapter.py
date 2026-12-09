"""Trading 212 adapter tests against a fake transport. Response shapes follow the documented
schemas and the real responses seen in milestone 1 (docs/t212_api_notes.md)."""

import base64
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from spyi_bot.adapters.t212 import (
    Clock,
    HttpResponse,
    InstrumentMismatch,
    PositionNotFound,
    T212AuthError,
    T212BadResponse,
    T212Client,
    T212PermissionError,
    T212RateLimited,
    T212Unavailable,
)

BASE = "https://live.trading212.com/api/v0"
KEY, SECRET = "fake-key", "fake-secret"
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

POSITIONS = [{
    "averagePricePaid": 10.9,
    "createdAt": "2025-01-01T10:00:00.000Z",
    "currentPrice": 11.518,
    "instrument": {"currency": "EUR", "isin": "IE00B3YLTY66", "name": "SPDR MSCI ACWI IMI", "ticker": "SPYId_EQ"},
    "quantity": 44.16299281,
    "quantityAvailableForTrading": 44.16299281,
    "quantityInPies": 0,
}]
SUMMARY = {"cash": {"availableToTrade": 180.25, "inPies": 0, "reservedForOrders": 0}, "currency": "EUR",
           "id": 123, "totalValue": 700.1}
INSTRUMENTS = [
    {"ticker": "SPYId_EQ", "shortName": "SPYI", "isin": "IE00B3YLTY66", "currencyCode": "EUR", "type": "ETF",
     "name": "SPDR MSCI All Country World Investable Market (Acc)", "workingScheduleId": 166, "extendedHours": False},
    {"ticker": "SPYIl_EQ", "shortName": "SPYI", "isin": "IE000SKTEI24", "currencyCode": "GBX", "type": "ETF",
     "name": "Infrastructure Capital S&P 500 Option Income (Dist)", "workingScheduleId": 70, "extendedHours": False},
]
EXCHANGES = [{
    "id": 1, "name": "Deutsche Börse Xetra",
    "workingSchedules": [{"id": 166, "timeEvents": [
        {"date": "2026-12-09T08:00:03.000Z", "type": "OPEN"},
        {"date": "2026-12-09T16:30:00.000Z", "type": "CLOSE"},
        {"date": "2026-12-10T08:00:00.000Z", "type": "OPEN"},
        {"date": "2026-12-10T11:00:00.000Z", "type": "BREAK_START"},
        {"date": "2026-12-10T11:05:00.000Z", "type": "BREAK_END"},
        {"date": "2026-12-10T16:30:00.000Z", "type": "CLOSE"},
    ]}],
}]


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s

    def wall(self):
        return 1_800_000_000.0 + self.t

    def clock(self):
        return Clock(monotonic=self.monotonic, sleep=self.sleep, wall=self.wall, utc_now=lambda: NOW)


class FakeTransport:
    """Returns queued responses per path; records every request."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers)))
        path = url.removeprefix(BASE).split("?")[0]
        queue = self.routes[path]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item


def ok(payload) -> HttpResponse:
    return HttpResponse(200, {}, json.dumps(payload).encode())


def make(routes):
    fc = FakeClock()
    tr = FakeTransport(routes)
    client = T212Client(BASE, KEY, SECRET, transport=tr, clock=fc.clock(), jitter=lambda: 0.0)
    return client, tr, fc


# ---- happy paths ----

def test_position_price_is_exact_decimal():
    client, tr, _ = make({"/equity/positions": [ok(POSITIONS)]})
    p = client.get_position_price("SPYId_EQ", "EUR")
    assert p.price == Decimal("11.518") and isinstance(p.price, Decimal)
    assert p.quantity == Decimal("44.16299281")
    assert p.received_at == NOW
    assert "ticker=SPYId_EQ" in tr.calls[0][0]


def test_basic_auth_header_and_no_secret_in_repr():
    client, tr, _ = make({"/equity/positions": [ok(POSITIONS)]})
    client.get_position_price("SPYId_EQ", "EUR")
    expected = "Basic " + base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()
    assert tr.calls[0][1]["Authorization"] == expected
    assert KEY not in repr(client) and SECRET not in repr(client)


def test_cash_balance():
    client, _, _ = make({"/equity/account/summary": [ok(SUMMARY)]})
    c = client.get_cash("EUR")
    assert c.available_to_trade == Decimal("180.25") and c.reserved_for_orders == Decimal("0")


def test_verify_instrument_picks_exact_ticker_not_shortname():
    client, _, _ = make({"/equity/metadata/instruments": [ok(INSTRUMENTS)]})
    info = client.verify_instrument("SPYId_EQ", "IE00B3YLTY66", "EUR")
    assert info.working_schedule_id == 166 and info.currency == "EUR"


def test_schedule_parsing_and_open_state():
    client, _, _ = make({"/equity/metadata/exchanges": [ok(EXCHANGES)]})
    s = client.get_schedule(166)
    assert s.exchange == "Deutsche Börse Xetra" and len(s.events) == 6
    assert s.is_open(datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)) is True
    assert s.is_open(datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)) is False


# ---- fail-closed paths ----

def test_not_held_raises_position_not_found():
    client, _, _ = make({"/equity/positions": [ok([])]})
    with pytest.raises(PositionNotFound):
        client.get_position_price("SPYId_EQ", "EUR")


def test_wrong_currency_rejected():
    bad = json.loads(json.dumps(POSITIONS))
    bad[0]["instrument"]["currency"] = "GBX"
    client, _, _ = make({"/equity/positions": [ok(bad)]})
    with pytest.raises(T212BadResponse, match="currency"):
        client.get_position_price("SPYId_EQ", "EUR")


@pytest.mark.parametrize("price", [0, -1, None, "abc", True])
def test_bad_price_rejected(price):
    bad = json.loads(json.dumps(POSITIONS))
    bad[0]["currentPrice"] = price
    client, _, _ = make({"/equity/positions": [ok(bad)]})
    with pytest.raises(T212BadResponse):
        client.get_position_price("SPYId_EQ", "EUR")


@pytest.mark.parametrize(("isin", "currency", "match"), [
    ("IE000SKTEI24", "EUR", "ISIN"),
    ("IE00B3YLTY66", "GBX", "currency"),
])
def test_instrument_mismatch(isin, currency, match):
    client, _, _ = make({"/equity/metadata/instruments": [ok(INSTRUMENTS)]})
    with pytest.raises(InstrumentMismatch, match=match):
        client.verify_instrument("SPYId_EQ", isin, currency)


def test_unknown_ticker_is_mismatch():
    client, _, _ = make({"/equity/metadata/instruments": [ok(INSTRUMENTS)]})
    with pytest.raises(InstrumentMismatch, match="not found"):
        client.verify_instrument("SPYI_EQ", "IE00B3YLTY66", "EUR")


def test_malformed_json():
    client, _, _ = make({"/equity/positions": [HttpResponse(200, {}, b"<html>")]})
    with pytest.raises(T212BadResponse, match="JSON"):
        client.get_position_price("SPYId_EQ", "EUR")


def test_401_not_retried():
    client, tr, _ = make({"/equity/positions": [HttpResponse(401, {}, b"")]})
    with pytest.raises(T212AuthError):
        client.get_position_price("SPYId_EQ", "EUR")
    assert len(tr.calls) == 1


def test_403_not_retried_and_message_has_no_secret():
    client, tr, _ = make({"/equity/history/orders": [HttpResponse(403, {}, b"Scope( history:orders ) missing")]})
    with pytest.raises(T212PermissionError) as exc:
        client._get("/equity/history/orders")
    assert len(tr.calls) == 1
    assert "history:orders" in str(exc.value)
    assert KEY not in str(exc.value) and SECRET not in str(exc.value)


# ---- retries and rate limits ----

def test_5xx_retried_then_succeeds():
    client, tr, fc = make({"/equity/positions": [HttpResponse(503, {}, b""), ok(POSITIONS)]})
    assert client.get_position_price("SPYId_EQ", "EUR").price == Decimal("11.518")
    assert len(tr.calls) == 2
    assert 1.0 in fc.sleeps  # backoff


def test_5xx_gives_up_after_bounded_attempts():
    client, tr, _ = make({"/equity/positions": [HttpResponse(500, {}, b"")]})
    with pytest.raises(T212Unavailable):
        client.get_position_price("SPYId_EQ", "EUR")
    assert len(tr.calls) == T212Client.MAX_ATTEMPTS


def test_network_error_retried_then_unavailable():
    client, tr, _ = make({"/equity/positions": [TimeoutError("slow")]})
    with pytest.raises(T212Unavailable, match="network"):
        client.get_position_price("SPYId_EQ", "EUR")
    assert len(tr.calls) == T212Client.MAX_ATTEMPTS


def test_429_waits_for_reset_header():
    fc_probe = FakeClock()
    reset = fc_probe.wall() + 4
    client, tr, fc = make({"/equity/positions": [HttpResponse(429, {"x-ratelimit-reset": str(reset)}, b""),
                                                 ok(POSITIONS)]})
    client.get_position_price("SPYId_EQ", "EUR")
    assert any(3.9 <= s <= 5 for s in fc.sleeps)
    assert len(tr.calls) == 2


def test_429_with_long_reset_gives_up():
    fc_probe = FakeClock()
    client, _, _ = make({"/equity/positions": [
        HttpResponse(429, {"x-ratelimit-reset": str(fc_probe.wall() + 600)}, b"")]})
    with pytest.raises(T212RateLimited):
        client.get_position_price("SPYId_EQ", "EUR")


def test_client_side_spacing_between_calls():
    client, _, fc = make({"/equity/account/summary": [ok(SUMMARY)]})
    client.get_cash("EUR")
    client.get_cash("EUR")
    assert fc.sleeps and abs(sum(fc.sleeps) - 5.0) < 1e-9  # documented 1 req / 5 s


def test_https_required():
    with pytest.raises(ValueError):
        T212Client("http://live.trading212.com/api/v0", KEY, SECRET)


# ---- v1 hard rule ----

def test_adapter_contains_no_write_requests():
    src = (Path(__file__).resolve().parents[1] / "src" / "spyi_bot" / "adapters" / "t212.py").read_text(encoding="utf-8")
    code = re.sub(r'""".*?"""', "", src, flags=re.S)  # ignore docstrings
    for verb in ("POST", "PUT", "PATCH", "DELETE"):
        assert verb not in code, f"v1 adapter must be read-only, found {verb}"
    assert "/orders/" not in code
