"""Milestone 1: read-only Trading 212 API check.

Answers the open questions in docs/t212_api_notes.md using only GET requests:
  - exact SPYI ticker, ISIN, currency, working schedule
  - whether we can read the SPYI position price
  - account currency
  - which scopes the key has (by which GETs return 403)
  - today's market open/close events for SPYI's exchange

Never prints the key/secret, account ID or cash amounts. Places no orders.
Run from the project root:  python scripts/check_t212.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URLS = {
    "live": "https://live.trading212.com/api/v0",
    "demo": "https://demo.trading212.com/api/v0",
}
TIMEOUT_S = 20
SEARCH = "SPYI"


def load_env(path: Path) -> None:
    """Minimal .env reader (KEY=VALUE lines). Real loader comes in milestone 2."""
    if not path.exists():
        sys.exit(f"{path} not found. Copy .env.example to .env and fill in the key and secret.")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


class Api:
    def __init__(self) -> None:
        key = os.environ.get("T212_API_KEY", "")
        secret = os.environ.get("T212_API_SECRET", "")
        env = os.environ.get("T212_ENV", "live").strip().lower()
        if not key or not secret:
            sys.exit("T212_API_KEY and T212_API_SECRET must both be set in .env.")
        if env not in BASE_URLS:
            sys.exit(f"T212_ENV must be one of {sorted(BASE_URLS)}.")
        self.env = env
        self.base = BASE_URLS[env]
        token = base64.b64encode(f"{key}:{secret}".encode()).decode()
        self._auth = f"Basic {token}"

    def get(self, path: str) -> tuple[int, object]:
        req = urllib.request.Request(
            self.base + path,
            headers={"Authorization": self._auth, "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            return e.code, body
        except (urllib.error.URLError, TimeoutError) as e:
            return 0, f"network error: {e}"


def report(name: str, status: int, body: object) -> bool:
    ok = status == 200
    print(f"[{'OK' if ok else 'FAIL'}] {name}: HTTP {status}")
    if not ok:
        print(f"       {body}")
    return ok


def main() -> None:
    load_env(Path(".env"))
    api = Api()
    print(f"Environment: {api.env}  ({api.base})\n")

    # 1. Account currency (scope: account). Only the currency is printed.
    status, summary = api.get("/equity/account/summary")
    if report("account summary", status, summary) and isinstance(summary, dict):
        print(f"       account currency: {summary.get('currency')}")
        cash = summary.get("cash") or {}
        print(f"       cash fields readable: {sorted(cash) if isinstance(cash, dict) else 'n/a'}")

    # 2. Instrument metadata -> SPYI candidates.
    status, instruments = api.get("/equity/metadata/instruments")
    matches: list[dict] = []
    if report("instrument metadata", status, "(large list)" if status == 200 else instruments):
        for inst in instruments if isinstance(instruments, list) else []:
            if SEARCH in str(inst.get("shortName", "")).upper() or str(inst.get("ticker", "")).upper().startswith(SEARCH):
                matches.append(inst)
        print(f"       instruments matching '{SEARCH}': {len(matches)}")
        for m in matches:
            print(
                f"       - ticker={m.get('ticker')} shortName={m.get('shortName')} name={m.get('name')!r}\n"
                f"         isin={m.get('isin')} currency={m.get('currencyCode')} type={m.get('type')} "
                f"workingScheduleId={m.get('workingScheduleId')} extendedHours={m.get('extendedHours')}"
            )

    # 3. Positions -> SPYI price.
    status, positions = api.get("/equity/positions")
    held: list[dict] = []
    if report("positions", status, positions):
        tickers = {m.get("ticker") for m in matches}
        for p in positions if isinstance(positions, list) else []:
            inst = p.get("instrument") or {}
            t = inst.get("ticker") or p.get("ticker")
            if t in tickers or SEARCH in str(t).upper():
                held.append(p)
        print(f"       SPYI positions found: {len(held)}")
        for p in held:
            inst = p.get("instrument") or {}
            print(
                f"       - ticker={inst.get('ticker') or p.get('ticker')} quantity={p.get('quantity')} "
                f"currentPrice={p.get('currentPrice')} {inst.get('currency', '')}"
            )
        print(f"       checked at {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
              "(re-run outside market hours to see if currentPrice freezes)")

    # 4. Exchange schedule for SPYI -> today's events.
    schedule_ids = {m.get("workingScheduleId") for m in matches if m.get("workingScheduleId") is not None}
    status, exchanges = api.get("/equity/metadata/exchanges")
    if report("exchanges", status, exchanges if status != 200 else "") and schedule_ids:
        today = datetime.now(timezone.utc).date().isoformat()
        for ex in exchanges if isinstance(exchanges, list) else []:
            for ws in ex.get("workingSchedules") or []:
                if ws.get("id") in schedule_ids:
                    events = [e for e in ws.get("timeEvents") or [] if str(e.get("date", "")).startswith(today)]
                    print(f"       exchange={ex.get('name')!r} scheduleId={ws.get('id')} events today (UTC):")
                    for e in events or [{"date": "-", "type": "none today"}]:
                        print(f"         {e.get('date')}  {e.get('type')}")

    # 5. History endpoints (scope check only; nothing printed from content).
    for name, path in [
        ("order history", "/equity/history/orders?limit=1"),
        ("transactions", "/equity/history/transactions?limit=1"),
    ]:
        status, body = api.get(path)
        report(name, status, body)

    print("\nDone. Paste this output to Claude (it contains no key, account ID or cash amounts).")


if __name__ == "__main__":
    main()
