# Trading 212 API — verified notes (milestone 1)

Checked 2026-12-09 against https://docs.trading212.com/api and its OpenAPI bundle
(`https://docs.trading212.com/_bundle/api.yaml`). The API is **beta** ("under active development"),
so re-check before v2.

Legend: ✅ verified in official docs · ⚠️ seen only in a partial/summarised read, re-verify ·
❓ not documented, must be tested with the operator's key.

## Basics

| Item | Finding | |
|---|---|---|
| Base URLs | Live `https://live.trading212.com/api/v0`, demo `https://demo.trading212.com/api/v0` | ✅ |
| Auth | HTTP Basic: username = API key, password = API secret → `Authorization: Basic base64(KEY:SECRET)`. A legacy header-key scheme also exists; we use key+secret. | ✅ |
| Scopes | Keys have scopes (403 errors name e.g. `account`, `history:orders`, `history:dividends`). Full list and a "read-only" preset are **not documented**. | ❓ |
| IP restriction | Keys can optionally be restricted to IP addresses. | ✅ |
| Account types | Invest and Stocks ISA only. Orders only in primary account currency. | ✅ |

## Endpoints we need

| Purpose | Endpoint | Rate limit | Notes | |
|---|---|---|---|---|
| Cash | `GET /equity/account/summary` | 1 / 5 s | `cash.availableToTrade`, `cash.reservedForOrders`, `currency`. No timestamp. | ✅ |
| Positions / **price** | `GET /equity/positions?ticker=` | 1 / 1 s | `currentPrice` (instrument currency, per share), `quantity`, `averagePricePaid`. **No timestamp on the price.** | ✅ |
| Instrument metadata | `GET /equity/metadata/instruments` | 1 / 50 s | `ticker` (format like `AAPL_US_EQ`), `currencyCode`, `isin`, `type`, `maxOpenQuantity`, `workingScheduleId`. | ✅ |
| Market hours | `GET /equity/metadata/exchanges` | 1 / 30 s | Working schedules with `OPEN`/`CLOSE`/`BREAK_*` time events. | ✅ |
| Order history | `GET /equity/history/orders?ticker=&cursor=&limit=` | 20 / min | Items `{order, fill}`; fill has `price`, `quantity`, `filledAt`, `walletImpact.taxes[]`. Cursor paging, `limit` ≤ 50, follow `nextPagePath`. | ✅ |
| Transactions | `GET /equity/history/transactions` | 20 / min | Deposits, withdrawals, fees. | ✅ |
| Market order (v2) | `POST /equity/orders/market` `{ticker, quantity, extendedHours}` | 50 / min ⚠️ | **Quantity only** — "The API currently only supports placing orders by QUANTITY." | ✅ |
| Order status (v2) | `GET /equity/orders/{id}`, `GET /equity/orders` | 1 / 1 s, 1 / 5 s | Status enum: LOCAL, UNCONFIRMED, CONFIRMED, NEW, CANCELLING, CANCELLED, PARTIALLY_FILLED, FILLED, REJECTED, REPLACING, REPLACED. | ✅ |

Rate limits are **per account**. Headers: `x-ratelimit-limit`, `-period`, `-remaining`, `-reset`, `-used`.

## Not available / not documented

- **No quote endpoint.** The only broker price is `currentPrice` on a held position. Fine for us (operator holds SPYI), but there's no price before the first buy, and no timestamp.
- **No idempotency key / client order ID** on order submission; POSTs described as not idempotent ⚠️.
- **Minimum order quantity / value** not documented ❓.
- Fractional quantities: examples use `0.1`, no explicit statement ❓.
- Whether demo supports all order types ❓.

## Consequences for the design

1. **`.env` needs key + secret.** `.env.example` updated.
2. **Price:** T212 `currentPrice` (positions, polled ≤ 1/s — we'll poll every few minutes) is the
   decision price; external data (Yahoo) seeds the 52-week high and cross-checks. Supersedes the
   "external primary" wording in D7 → recorded as D27.
3. **Freshness without timestamps:** only evaluate inside the SPYI exchange's working schedule from
   `/metadata/exchanges` (not hard-coded Xetra hours), plus the cross-check against external data.
4. **v2 orders:** convert € → quantity (`amount / price`, rounded down to allowed precision);
   the ledger records actual cost from the fill. Duplicate protection relies on our persisted
   intent + order history lookup, since there is no client order ID.
5. **Fees:** read from `fill.walletImpact.taxes[]`.

## Verified with the operator's key (2026-12-09, `scripts/check_t212.py`, since replaced by `python -m spyi_bot --probe`, live, read-only)

| Item | Result |
|---|---|
| Account currency | EUR |
| **Instrument** | `SPYId_EQ` — "SPDR MSCI All Country World Investable Market (Acc)", ISIN `IE00B3YLTY66`, currency EUR, type ETF, `workingScheduleId` 166 (Deutsche Börse Xetra), `extendedHours` false |
| ⚠️ Name clash | A **different fund** also has shortName `SPYI`: `SPYIl_EQ`, "Infrastructure Capital S&P 500 Option Income (Dist)", ISIN `IE000SKTEI24`, GBX, LSE. Never select by shortName. |
| Position | Readable; fractional quantity (44.16…), `currentPrice` 11.518 EUR |
| Xetra schedule | Today: OPEN 08:00:03 UTC, CLOSE 16:30:00 UTC (09:00–17:30 Berlin) |
| Scopes present | account, portfolio/positions, metadata |
| Scopes missing | `history/orders` → 403, `history/transactions` → 403 |
| `currentPrice` after close | At 19:26 UTC (≈3 h after close) the endpoint **still returns a price** (11.518). So a price is returned outside hours and must not be treated as live — gating on the schedule is required. |

## Still open

- [ ] Re-run during market hours: confirm `currentPrice` moves intra-day (and how often).
- [ ] Grant the key read-only **history** scopes (orders, transactions). Not needed for dry-run decisions,
      but needed for the ledger to import real fills/fees and for reconciliation.
- [ ] Fractional precision and minimum order (needs demo account, v2).
