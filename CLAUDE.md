# SPYI dip-buying bot — instructions for Claude

Python 3.12 app that watches **SPYI** on a Trading 212 Invest account (EUR), decides small
rule-based buys from a €60/month budget, keeps an auditable ledger, and reports via Telegram.

**Read first, every session:** `docs/decisions.md` (agreed rules — they win) then `docs/spec.md`
(original spec, for everything decisions.md doesn't cover).

## Hard rules (never break, even if asked mid-task — stop and ask the operator instead)

1. **v1 is dry-run only.** Do not write order-submission code until the operator explicitly opens v2.
2. Never enable live trading, raise a limit, or place an order. Live mode needs a config flag **and**
   an env var that only the operator sets.
3. Never read, print, log, or ask for the API key / Telegram token. They live only in `.env`
   (gitignored). Code reads them from the environment; logs redact them.
4. Never fabricate Trading 212 endpoints, fields, ticker names, or limits. Verify against the
   current official API docs; label anything unverified as an assumption in code comments and docs.
5. Money is `Decimal`, never float. Timestamps stored in UTC, shown in Europe/Berlin.
6. Fail closed: stale price, source mismatch, API error, unknown state → no buy decision, log why.
7. Ledger entries are append-only. Corrections are new adjustment entries.
8. The bot only spends its own SPYI pots. Broker cash belongs mostly to the operator's manual investing.

## Strategy in one screen (details and IDs in docs/decisions.md)

- **Data: Trading 212 API + Telegram only. No external price sources (D31).** Exact formulas: `docs/formulas.md`.
- `drawdown_pct = (market_high - price) / market_high * 100`; `market_high` starts from optional
  `initial_market_high` (operator-typed) or the first valid T212 price, rises only on N-poll confirmation.
- **Regular pot €45/mo:** €5 at −1%, −2%, −3% (once each per cycle, 2-poll confirmation, catch-up
  allowed) + **€15 if no bot buy for 7 days**; any buy resets the 7-day timer.
- **Reserve pot €15/mo, cap €180:** −5% → 25% of reserve; −10% → 50% of remaining reserve.
  Own cap €100/order, exempt from the €15 order/day caps.
- Cycle ends (all tranches re-arm) only on a new confirmed high.
- All numbers are config, not constants.

## How to work

- Small, reviewable milestones (order below). Finish + test one before starting the next.
- Strategy engine is **pure**: no network, DB, Telegram, or clock calls inside — inputs in, decision out.
  Broker, market data, DB, Telegram are separate adapters.
- Every strategy rule and state transition gets a unit test (pytest). Run tests before saying done.
- When a rule changes, update `docs/decisions.md` (new dated entry) in the same change.
- Ask rather than guess when a requirement is ambiguous; prefer capital protection and auditability.
- Never claim a backtest predicts returns.

## Milestones

1. Verify Trading 212 API: auth, Invest account, SPYI ticker/currency, position price, cash,
   history, rate limits, fractional/min order. **Done** — `docs/t212_api_notes.md`. Instrument is
   `SPYId_EQ` / ISIN `IE00B3YLTY66` (D30). Small follow-ups listed under "Still open" there.
2. Project skeleton, config file + validation, `.env` loading. **Done.**
3. SQLite schema + migrations. **Done.**
4. Read-only Trading 212 adapter (positions price, cash, schedule, instrument check). **Done.**
5. Price validation (market hours, staleness, jump guard) and market-high tracking. **Done.**
6. Pure strategy + two-pot budget logic, with full unit tests. **Done** — `strategy/engine.py`
   (`evaluate(Snapshot, Settings) -> Evaluation`), `strategy/budget.py` (monthly pots).
7. Ledger + structured event log. **Done** — `ledger.py`, `events.py`.
8. Dry-run loop + reports; backtest on recorded + synthetic prices vs plain weekly buying (D36).
   **Done** — `runner.py` (`Bot.tick`), `reports.py`, `backtest.py`; results in `docs/backtest_results.md`.
9. Telegram notifications + allowlisted commands. **Done** — `adapters/telegram.py`, `notifications.py`,
   `commands.py`.
10. *(v2, operator must open)* order submission, lifecycle, reconciliation.

## Commands (from project root, venv in `.venv`)

```
.venv/Scripts/python -m pip install -e ".[dev]"   # setup
.venv/Scripts/python -m pytest                    # tests
.venv/Scripts/python -m spyi_bot                  # validate config + credentials, print summary
.venv/Scripts/python -m spyi_bot --probe          # + live read-only T212 check (instrument, market, price)
.venv/Scripts/python -m spyi_bot --poll-once      # one recorded market-data poll (no decisions)
.venv/Scripts/python -m spyi_bot --run            # dry-run loop until Ctrl+C (single-instance lock)
.venv/Scripts/python -m spyi_bot --report         # summary report from the database
.venv/Scripts/python -m spyi_bot.backtest         # synthetic backtest (~2 min); --replay <db> for recorded
.venv/Scripts/python -m spyi_bot --telegram-setup # list chat/user IDs that messaged the bot
.venv/Scripts/python -m spyi_bot --session        # today's market session only, exits after close (D50)
powershell -ExecutionPolicy Bypass -File scripts\install_schedule.ps1   # operator runs: weekday auto-start task
```

Telegram: messages go through `notification_outbox` (unique `dedup_key`) and `flush()` with backoff;
a Telegram failure must never raise into the loop or touch strategy state. Commands
(`commands.py`) answer only the allowlisted chat + user (`TELEGRAM_CHAT_ID`, optional
`TELEGRAM_ALLOWED_USER_ID`); others are ignored and logged. Control commands can only pause/kill or
resume via a one-time `/confirm` code; nothing can enable live mode or change limits from Telegram.
The update offset persists in `db_meta.telegram_offset`.

Loop (`src/spyi_bot/runner.py`): `Bot.tick` = month allocation → `MarketMonitor.poll_once` → cash →
`build_snapshot` (all from DB) → `evaluate` → `apply_evaluation`. Evaluation only when the poll observed
a price. Daily DB backup in the `--run` loop. Backtests drive the same `Bot` through `PathSource` and a
fake clock — keep it that way so backtests test the real rules.

Strategy (pure, `src/spyi_bot/strategy/`): `formulas.py` (drawdown, trigger price, rounding),
`price_validation.py` (open/stale/jump → validity; 'mismatch' = jump guard), `market_high.py`
(N-poll confirmation, min gap, never lowers). Service: `src/spyi_bot/market.py` `MarketMonitor.poll_once`
(no price call when closed; one transaction per poll; optimistic lock via `db/state_repo.py`).
`initial_market_high` only applies when the instrument row is first created.

Ledger (`src/spyi_bot/ledger.py`): pot balance = Decimal sum of `ledger_entries` per pot. Month
allocated once per Berlin month (`ensure_month_allocated`). `apply_evaluation` (inside a transaction)
writes cycle open/close, the decision (repeat rejections failing the same check are skipped), fired
tranche, and in dry-run a `simulated` order + fill with ledger reservation → release + execution.
It refuses non-dry-run. Spend/spacing figures come from recorded orders (`buy_stats`).
Events (`src/spyi_bot/events.py`): `record_event` → `system_events` + rotating `logs/spyi_bot.jsonl`;
`register_secret` + `redact` keep secrets out of both.

Trading 212 adapter: `src/spyi_bot/adapters/t212.py` — **GET only** (a test fails if POST/PUT/
PATCH/DELETE or `/orders/` appears). Returns frozen models with Decimal; all failures are `T212Error`
subclasses → treat as unknown state, no decision. Tests use a fake transport + fake clock; never
hit the real API in tests. Market hours: `adapters/schedule.py` (`is_open` → True/False/None).

Config: `config/settings.toml` (TOML floats parsed as Decimal; unknown keys rejected; v1 refuses
live mode). Loader: `src/spyi_bot/config.py`. Secrets: `src/spyi_bot/credentials.py` (SecretStr).

Database: `src/spyi_bot/db/`. SQLite file per mode (`data/spyi_dryrun.db`; a DB refuses to open in
the other mode). Schema changes = **new** numbered file in `db/migrations/` — never edit an applied
one (checksum check refuses). Money columns are `DECTEXT` (Decimal as text), times `UTCTEXT`
(aware UTC); floats and naive datetimes are refused. **Never `SUM()` money in SQL** — sum Decimals
in Python. Ledger, decisions, executions, cycle_tranches are append-only (triggers). Use
`with transaction(conn):` for multi-row changes.

## Layout (planned)

```
src/spyi_bot/   adapters/ (t212, telegram)  strategy/  budget/  ledger/  db/  app.py
tests/          config/settings.toml  docs/  .env (operator only)
```
