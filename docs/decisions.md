# Decisions log

Agreed between the operator and Claude on 2026-12-09. **These override `docs/spec.md` wherever they conflict.**
Every value marked *(config)* lives in the config file and can change without code changes.

## Account and instrument

| ID | Decision |
|---|---|
| D1 | Single instrument: **SPYI** (exact Trading 212 ticker to be verified from the API, never guessed). |
| D2 | Trading 212 **Invest** account, base currency **EUR**. SPYI trades in EUR → no FX conversion expected. Verify the instrument currency from the API at startup; if it is not EUR, block orders. |
| D3 | Operator already holds 42 SPYI units. The T212 position `currentPrice` is therefore available from day one. |
| D4 | Operator deposits €180 at the start of each month. **€60/month is allocated to SPYI.** The other €120 is invested manually by the operator and is **outside this system** — the bot must never spend it. |
| D5 | T212 AutoInvest for SPYI is disabled by the operator. The bot is the only automated SPYI buyer. |

## Prices

| ID | Decision |
|---|---|
| D6 | No bid/ask needed. Decisions use **last-price snapshots** polled during Xetra hours (approx. 09:00–17:30 Europe/Berlin, weekdays). *(config: poll interval, session hours)* |
| D7 | Primary price source: external market data (e.g. Yahoo, SPYI on Xetra, EUR) — also used for history. Secondary: T212 position `currentPrice`. If they differ by more than a tolerance, no order. *(config: tolerance)* |
| D8 | Freshness: never evaluate outside session hours; treat a price unchanged for too long during session hours as stale. Stale → no order. *(config: staleness window)* |
| D9 | `market_high` is seeded on first run from the **52-week high** of price history, then only rises with confirmed observations. Never lowered by a purchase. |
| D10 | `drawdown_pct = (market_high - price) / market_high * 100`. Price above `market_high` = rise → new high, dip cycle closes. Daily % change is reported but never drives buying. |
| D11 | The logged price is the decision basis only. The ledger records the actual fill price/cost from Trading 212. |

## Budget: two pots (replaces spec §3.1 single budget)

The €60/month is split every month:

| Pot | Monthly | Used for |
|---|---|---|
| **Regular pot** | **€45** *(config)* | Small dip tranches + 7-day fallback |
| **Reserve pot** | **€15** *(config)*, capped at **€180** *(config)* | Steep-dip rule only |

| ID | Decision |
|---|---|
| D12 | Pots never borrow from each other. An empty pot means the buy is skipped and logged with the reason. |
| D13 | Reserve above its €180 cap is not added to the reserve; the excess is reported as unallocated. |
| D14 | Unspent regular-pot money at month end **stays in the regular pot** (no transfer to reserve). Decided 2026-12-09. Regular pot capped at **€90** *(config)*; excess reported as unallocated, not added. |
| D15 | Local pot balances are the real spending limit. Broker free cash is a secondary check: if broker cash < order amount, skip (operator's manual buys can reduce it at any time). |

## Buying rules

**Small dip tranches** (regular pot), once each per dip cycle, confirmed on 2 consecutive valid polls:

| Drawdown from `market_high` | Buy *(config)* |
|---|---|
| ≥ 1% | €5 |
| ≥ 2% | €5 more |
| ≥ 3% | €5 more |

**7-day fallback** (regular pot) — replaces spec §3.2 monthly scheduled buy and §3.6:

| ID | Decision |
|---|---|
| D16 | If no SPYI purchase by the bot has executed for **7 days** *(config)*, buy **€15** *(config)*. |
| D17 | **Any** bot purchase (dip tranche, steep-dip, or fallback) resets the 7-day timer to zero. |
| D18 | Fallback needs regular-pot budget and the normal freshness/session checks. In a 31-day month the 4th fallback will usually be skipped (pot exhausted) — expected. |
| D19 | The spec's separate €15 monthly scheduled buy on the 5th is **dropped** (fallback covers it). |

**Steep-dip rule** (reserve pot), once each per dip cycle:

| Drawdown | Buy *(config)* |
|---|---|
| ≥ 5% | 25% of reserve balance at that moment |
| ≥ 10% | 50% of the reserve balance remaining at that moment |

| ID | Decision |
|---|---|
| D20 | Both steep tranches re-arm only after a new confirmed `market_high`. |
| D21 | Steep-dip orders are **exempt from the €15 per-order and €15 per-day caps**; they have their own hard cap of **€100 per order** *(config)*. |
| D22 | Skipped small tranches (e.g. price jumps from −0.5% to −3.2% inside the 12 h spacing): **catch up later**, each only if price is still at or below its threshold when it fires. |

## Scope and safety

| ID | Decision |
|---|---|
| D23 | **v1 = dry-run only. No order-submission code exists in v1.** Real orders are v2, after the operator reviews dry-run results. |
| D24 | The API key lives only in `.env` (gitignored), entered by the operator. v1 uses a **read-only** key. |
| D25 | Runs on the operator's Windows PC (kept on), Python 3.12, PyCharm. |
| D26 | Telegram: operator creates the bot via @BotFather and provides token + chat ID when milestone 9 starts. |

## Changes after API check (2026-12-09, see `t212_api_notes.md`)

| ID | Decision |
|---|---|
| D27 | Trading 212 has no quote endpoint. **T212 position `currentPrice` is the decision price**; external data seeds the 52-week high and cross-checks (overrides D7's source order). |
| D28 | Market hours come from T212 `/equity/metadata/exchanges` working schedule, not hard-coded (refines D6). |
| D29 | Orders (v2) are quantity-based: € amount → quantity at decision time; ledger records actual fill cost. |
| D30 | Instrument is pinned by **ticker `SPYId_EQ` + ISIN `IE00B3YLTY66` + currency EUR**. At startup all three must match the API, else block. Another ETF shares shortName "SPYI" (`SPYIl_EQ`, GBX) — never look up by shortName. |

## Trading 212 only (2026-12-09, formulas in `formulas.md`)

| ID | Decision |
|---|---|
| D31 | **Only the Trading 212 API and Telegram.** No Yahoo or other price source. Overrides D7 (cross-check) and D27's external part. |
| D32 | `market_high` start: optional `prices.initial_market_high` typed by the operator (from the T212 app's 52-week high); otherwise the first valid observed price. Overrides D9's history seed. **Operator's choice (2026-12-09): no initial high — start from the first valid price.** |
| D33 | Price validity without a second source: market open per T212 schedule, stale if unchanged for `stale_after_minutes`, **jump guard** (move > `max_jump_pct` between polls is held until the next poll confirms it), N-poll confirmation. |
| D34 | New highs are confirmed on N polls and set to the lowest of the confirming prices. |
| D35 | Money rounds down to cents. |
| D36 | Historical backtest (spec stage 2) uses the bot's own recorded prices plus synthetic scenarios (crash, rally, chop), since T212 has no price history. |

## Decision engine rules (2026-12-09, milestone 6)

| ID | Decision |
|---|---|
| D37 | **At most one purchase per poll.** Candidates in priority order: steep dip → small dip → 7-day fallback; the first that passes every check is approved. |
| D38 | Only the **lowest unfired** tranche of each kind is a candidate (catch-up, D22). The `catch_up` config switch was removed: catch-up is always on. |
| D39 | Amounts are never shrunk to fit a pot or limit; the decision is rejected instead (spec §3.8). |
| D40 | Steep buys keep the 12 h spacing **against other steep buys only** (regular-pot spacing doesn't apply to them, D21). **Confirmed by operator 2026-12-09.** |
| D41 | Fallback needs a valid price and an open market but no confirmation. Its timer starts at the bot's start if it has never bought. |
| D42 | A rejected candidate is still returned with every check and the failing reason, for the decision log. |

## Ledger rules (2026-12-09, milestone 7)

| ID | Decision |
|---|---|
| D43 | The month's €45/€15 is allocated on the first poll of each Berlin month, including the month the bot starts. The real check that money exists is broker cash at decision time (D15). |
| D44 | Dry-run fills are simulated at the decision price with zero fees; quantity rounded down to 8 decimals. Real fills (v2) will differ. |
| D45 | A rejected decision is recorded only when its failing check differs from the previous decision for the same trigger/tranche/cycle; approved decisions are always recorded. |
| D46 | Regular spend today counts filled cost plus the full amount of unresolved orders; steep buys don't count toward it (D21). |

## Telegram rules (2026-12-09, milestone 9)

| ID | Decision |
|---|---|
| D47 | Notifications: month allocation, market high set/new high, dip cycle opened, approved (dry-run) purchases, blocked decisions except "awaiting 2nd poll" (`price_confirmed`), price problems (max one per type per hour), start/stop, daily summary on weekdays after 17:45 Berlin. No per-poll messages, no cash amounts or account IDs. |
| D48 | `/resume` needs `/confirm <6-digit code>` within 5 min; one attempt per code. `/pause` and `/kill` act immediately. `/dryrun` only reports the mode. |
| D49 | Commands are answered through the same outbox; replies may wait up to ~10 s (long polling between ticks). |

## Automatic daily sessions (2026-12-09, branch feature/auto-session)

| ID | Decision |
|---|---|
| D50 | Operator chose "stop after close". `--session` reads today's session from the T212 exchange schedule (holidays, half-days, DST included): no session today → one Telegram line, exit 0; before the open → wait (commands answered); after the close → exit quietly; schedule unreadable or unclear → no run, exit 3. It exits `session.exit_after_close_minutes` (20) after the close, sending the daily summary first even on early closes. The market close is not a `/pause` (no confirmation code needed each morning). |
| D51 | Windows Task Scheduler starts it (`scripts/install_schedule.ps1`, run by the operator): weekdays 08:50 local time plus at logon, start when available, ignore a second instance, optional wake from sleep. `scripts/run_session.ps1` retries exit code 3 up to 3 times, 5 min apart, and writes `logs/session-<date>.txt`. Telegram commands sent while the bot is stopped are answered at the next start; unconfirmed `/resume` codes expire. |

## Still open

- Behaviour on SPYI suspension / delisting / ticker change (default: block orders, notify).
- Long bear market: is €15 of small tranches per cycle + reserve enough? Revisit after backtest.
