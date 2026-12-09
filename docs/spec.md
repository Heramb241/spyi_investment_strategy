> **Status (2026-12-09):** This is the original specification. Where it conflicts with
> [`decisions.md`](decisions.md), **decisions.md wins**. Notably superseded:
> §3.1 (single budget → two pots), §3.2 (monthly scheduled buy → 7-day fallback),
> §3.6 (7-day fallback is now the default), §3.7 (steep-dip orders have their own cap),
> §3.3/§3.8 (last-price snapshots, no bid/ask), §14 (v1 stops at dry-run; no order code).

# Automated Investment System --- Project Instructions

**Purpose:** Build a reliable, auditable Python application that
monitors selected instruments through the Trading 212 API, applies a
conservative rules-based investment schedule, records every decision and
transaction, and sends operational notifications through Telegram.

**Important:** This document defines software behaviour, not a
recommendation to buy any particular asset. The strategy is experimental
and must be backtested and paper-tested before live execution. The
system must never imply that dip-buying guarantees better returns or
limits losses.

------------------------------------------------------------------------

## 1. Product goals and non-goals

### Goals

1.  Monitor one or more explicitly configured Trading 212 instruments.
2.  Allocate a planned contribution of **€60 per calendar month per
    strategy**.
3.  Make scheduled contributions and rule-based purchases within strict
    budget limits.
4.  Maintain a durable ledger and a separate technical event log.
5.  Notify the operator through Telegram about material events,
    failures, and executed orders.
6.  Recover safely after restarts, API outages, partial failures, and
    duplicate messages.
7.  Make every investment decision explainable from stored data and
    configuration.

### Non-goals for the first version

-   No leverage, margin, options, CFDs, short selling, or borrowing.
-   No portfolio optimisation or machine-learning price predictions.
-   No automatic changes to the strategy based on news or sentiment.
-   No trading multiple instruments from a shared budget until
    per-instrument allocation rules are explicitly designed.
-   No assumption that a displayed live price is an executable price.

------------------------------------------------------------------------

## 2. Core design principles

1.  **Safety before execution.** If the system cannot establish the
    current account, instrument, budget, or order state with sufficient
    confidence, it must not submit a new order.
2.  **One source of truth for money.** The broker's confirmed account
    and order records are authoritative for actual executions. The local
    ledger is the auditable mirror and must be reconciled against the
    broker.
3.  **Separate market state from investment state.** A new market high,
    a dip trigger, a submitted order, and a completed purchase are
    different events.
4.  **No duplicate orders.** Every intended purchase must have a unique
    internal decision ID and an idempotency/reconciliation procedure.
5.  **Explicit limits.** Monthly budget, daily budget, order size, and
    maximum accumulated cash must be configurable hard limits.
6.  **Restart-safe.** Critical state must be persisted in a database,
    not held only in Python variables.
7.  **Explainability.** For every buy decision, store the price,
    reference high, calculated drawdown, rule, budget checks, and final
    outcome.
8.  **Fail closed.** API errors, stale prices, uncertain order status,
    or inconsistent balances block new orders until resolved.

------------------------------------------------------------------------

## 3. Recommended first-version strategy

Use a **hybrid scheduled-contribution plus incremental-dip strategy**.
It avoids relying entirely on market timing while preserving the user's
dip-buying idea.

All amounts below are starting defaults and must be configurable.
Validate them through historical simulation and paper trading before
enabling live orders.

### 3.1 Monthly funding and cash budget

-   Planned contribution: **€60 per calendar month**.
-   Treat this as a strategy budget, not proof that cash has actually
    been deposited with the broker.
-   Track separately:
    -   `planned_budget`: amount allocated by the strategy.
    -   `available_cash`: cash confirmed available at the broker.
    -   `committed_cash`: money reserved for submitted but unresolved
        orders.
    -   `executed_spend`: confirmed purchases.
    -   `unallocated_budget`: strategy allocation not yet spent.
-   Never submit an order unless both the strategy budget and broker
    cash permit it.
-   Carry unused allocation forward, but impose a configurable **cash
    accumulation cap**. Recommended initial cap: **€180 (three monthly
    allocations)**. Once the cap is reached, new monthly allocations
    should not increase the deployable cap; report the excess as
    unallocated rather than silently increasing risk.
-   Do not assume a monthly allocation exists merely because a calendar
    month has started. The operator must configure whether funding is
    considered available only after a deposit is confirmed or whether
    the strategy is allowed to use pre-existing broker cash.
-   Do not spend the same budget twice across months or instruments.

### 3.2 Scheduled contribution

A scheduled purchase prevents the system from waiting indefinitely for a
dip.

Recommended default: - Once per calendar month, consider a **€15
scheduled purchase**. - Run it on a configurable date (default: first
eligible trading day on or after the 5th of the month). - If the system
has insufficient confirmed cash or budget, skip and record the reason;
do not create debt or retry continuously. - A scheduled purchase counts
as an investment for the inactivity timer. - The remaining monthly
allocation is available for dip purchases, subject to all limits.

This scheduled purchase is preferable to a rule that buys €15 every
seven days regardless of market conditions. A seven-day rule can
repeatedly buy during a falling market and rapidly consume the available
budget.

### 3.3 Dip measurement

Use a **rolling market high-water mark** as the primary dip reference.

-   `market_high`: highest valid observed price since the start of the
    current tracking history, or since a deliberately configured reset.

-   Update `market_high` only when a new valid price is confirmed.

-   Do **not** lower `market_high` after a purchase.

-   Drawdown percentage:

    `drawdown_pct = (market_high - current_reference_price) / market_high * 100`

-   Use a consistent price basis and currency. Do not mix bid, ask,
    last-traded, indicative, or adjusted prices.

-   For decision-making, use a fresh, valid quote from the broker.
    Record its timestamp and quote type.

-   A stale quote must never trigger an order.

A second value may be stored for analysis: - `last_execution_price`:
price of the most recently confirmed purchase. - This is informational
and must not replace the market high-water mark for drawdown
calculations.

### 3.4 Incremental dip purchases

Recommended default ladder:

  Drawdown from market high                  Incremental purchase
  --------------------------------- -----------------------------
  At least 1% but below 2%                                     €5
  At least 2% but below 3%                          Additional €5
  At least 3% but below 4%                          Additional €5
  Each further 1 percentage point     No automatic purchase in v1

For the first version, **cap dip purchases at €15 per drawdown cycle**.
Do not extrapolate the ladder indefinitely. A deeper fall may reflect a
major change in the asset's risk, not merely a discount.

Interpret the ladder as incremental tranches, not cumulative target
amounts: - At 1%: one €5 tranche. - At 2%: one additional €5 tranche. -
At 3%: one additional €5 tranche. - Total spent in that cycle: at most
€15.

Each tranche may execute only once per cycle. Store a durable trigger
state such as `dip_cycle_id` and `highest_tranche_fired`. A price
fluctuating around a threshold must not repeatedly trigger the same
tranche.

### 3.5 Dip-cycle reset and recovery

A dip cycle begins when price first falls at least 1% below
`market_high`.

-   The cycle remains active while the market remains below the
    high-water mark.
-   Each tranche can execute at most once in that cycle.
-   Do not reset the cycle merely because a purchase occurs.
-   Reset the dip-cycle tranche counter only after the price has
    recovered to at least the previous `market_high` and remained there
    for a configurable confirmation period (recommended: two consecutive
    valid observations separated by at least the normal polling
    interval).
-   When price exceeds the old high, update `market_high` and begin a
    fresh cycle.
-   Persist the old high, cycle start, fired tranches, and recovery
    state.

This prevents a purchase from artificially moving the reference point
down and making a continuing decline look like a new market cycle.

### 3.6 Inactivity fallback

Do **not** use an unconditional €15 purchase every seven days as the
default. It can cause repeated purchases during a prolonged decline and
consume the budget without regard to risk.

Recommended default: - If no purchase has executed for **30 calendar
days**, the scheduled monthly contribution remains the fallback. - Do
not create an additional purchase solely because seven days have
passed. - If a seven-day fallback is retained as an optional mode, make
it explicitly configurable, require available budget and confirmed
broker cash, limit it to once per seven-day window, and cap it within
the same monthly/daily limits. It must not bypass drawdown or risk
controls. - Record whether an investment was scheduled, dip-triggered,
or manually initiated.

### 3.7 Order and spending limits

Recommended initial guardrails: - Maximum automated spend per calendar
day: **€15**. - Maximum dip spend per cycle: **€15**. - Maximum monthly
strategy allocation: **€60**, plus explicitly permitted rollover subject
to the €180 cap. - Maximum one order: **€15**. - One unresolved order
per instrument at a time. - Do not submit a new order while the previous
order's status is unknown. - Enforce minimum spacing between automated
purchases (default: 12 hours), except where a scheduled purchase is
already pending. - All limits must be configurable and checked
immediately before order submission.

The daily limit and per-cycle limit are independent. The stricter
applicable limit wins.

### 3.8 Price confirmation and minimum order constraints

-   A threshold crossing must be confirmed by two consecutive valid
    observations, with a configurable minimum separation (default: one
    normal polling interval).
-   Never use a threshold crossing from a stale or malformed quote.
-   Check Trading 212 minimum order size, fractional-share support,
    instrument availability, market hours, and currency conversion
    before execution.
-   If the requested amount is below the broker's minimum, do not
    silently increase it. Record the rejection reason and wait for a
    later eligible decision.
-   Consider a configurable spread guard: skip if the observed spread is
    unusually wide compared with its recent normal range.
-   Do not execute outside permitted market sessions unless the broker's
    API and the strategy explicitly support it.

------------------------------------------------------------------------

## 4. Investment decision sequence

Every potential investment must pass this sequence, in order:

1.  System is enabled and not paused.
2.  Instrument is on the approved allowlist.
3.  Broker API is healthy and authenticated.
4.  Quote is valid, fresh, and in the expected currency.
5.  Account and instrument are tradable.
6.  No unresolved order exists for the instrument.
7.  Trigger is valid and has not already fired in the current
    cycle/window.
8.  Price confirmation requirement is met.
9.  Monthly strategy budget is available.
10. Confirmed broker cash is sufficient.
11. Daily, monthly, per-cycle, per-order, and spacing limits pass.
12. Spread and market-session checks pass.
13. Order is submitted and tracked.
14. Execution is confirmed from broker data.
15. Ledger and strategy state are updated transactionally.
16. Telegram notification is sent.

If any check fails, do not submit an order. Record a structured decision
result with the exact reason.

------------------------------------------------------------------------

## 5. System architecture

Use small, independently testable modules. Keep strategy decisions
separate from broker execution and Telegram.

### 5.1 Components

**A. Trading 212 adapter** - Encapsulates all Trading 212 API calls. -
Handles authentication, account selection, instrument lookup, quotes,
cash/balance, order submission, order status, and transaction history
where supported. - Normalises broker responses into internal models. -
Implements timeouts, bounded retries, rate-limit handling, and clear
error types. - Never lets broker-specific response formats leak into
strategy logic.

**B. Market data service** - Retrieves quotes at a configurable polling
interval. - Stores quote timestamp, source, type, currency, bid/ask/last
where available. - Validates freshness and plausibility. - Detects new
highs and calculates drawdown. - Does not submit orders.

**C. Strategy engine** - Pure decision logic where practical: given a
market snapshot, persisted strategy state, and budget state, return a
proposed decision. - Does not call Telegram or the broker directly. -
Explains which rule triggered and which checks passed or failed. -
Supports a dry-run mode.

**D. Risk and budget manager** - Owns monthly allocation, rollover, cash
cap, daily limits, per-cycle limits, order limits, and reservation of
funds for pending orders. - Uses decimal arithmetic for all money. -
Rejects decisions that exceed any limit. - Does not infer broker cash
from local planned allocations.

**E. Execution service** - Converts an approved decision into a broker
order. - Persists an order intent before sending it. - Tracks submitted,
accepted, partially filled, filled, cancelled, rejected, and unknown
states where the API exposes them. - Reconciles uncertain outcomes
before retrying. - Never assumes a request timeout means the order
failed.

**F. Ledger** - Stores immutable financial events and confirmed
executions. - Corrections should be appended as adjustment/reversal
records, not by silently editing historical transactions. - Separates
proposed decisions from confirmed financial transactions.

**G. Event logger** - Records operational and diagnostic events
separately from the ledger. - Uses structured logs with timestamp,
severity, component, correlation ID, and message. - Rotates files and
avoids logging secrets or full authentication headers.

**H. Telegram bot** - Sends concise event notifications. - Provides
read-only status commands and tightly controlled operational commands. -
Does not contain investment logic. - Restricts commands to an
allowlisted Telegram user/chat ID. - Requires confirmation for sensitive
actions such as resume or configuration changes.

**I. Scheduler / process supervisor** - Runs quote polling, monthly
scheduling, reconciliation, health checks, and notification retries. -
Ensures only one strategy worker processes a given instrument at a
time. - Handles graceful shutdown and restart recovery.

### 5.2 High-level flow

``` text
Trading 212 API
      |
      v
Trading 212 Adapter ---> Market Data Service
                              |
                              v
                         Strategy Engine
                              |
                              v
                       Risk / Budget Manager
                              |
                              v
                        Execution Service
                              |
                    +---------+---------+
                    |                   |
                    v                   v
               Trading 212           Database
                    |              /    |     \
                    v             v     v      v
             Order confirmation  Ledger State  Event log
                                      |
                                      v
                                 Telegram Bot
```

------------------------------------------------------------------------

## 6. Database and records

Use SQLite for a single-instance personal deployment. Use database
transactions and migrations. If the application later runs across
multiple machines or workers, reassess PostgreSQL.

Recommended tables:

### `instruments`

-   Internal instrument ID
-   Trading 212 instrument/ticker identifier
-   Display name
-   Trading currency
-   Enabled flag
-   Strategy configuration version

### `quotes`

-   Instrument ID
-   Timestamp from provider
-   Timestamp received
-   Quote type
-   Price fields available from the API
-   Currency
-   Validity/freshness result

### `strategy_state`

-   Instrument ID
-   Market high-water mark
-   High-water mark timestamp
-   Current dip-cycle ID
-   Dip-cycle start
-   Highest tranche fired
-   Recovery confirmation state
-   Last executed investment timestamp
-   Last execution price
-   Strategy enabled/paused state
-   State version

### `budget_periods`

-   Period (year/month)
-   Planned allocation
-   Rollover brought forward
-   Executed spend
-   Pending reservations
-   Remaining allocation
-   Cash accumulation cap status

### `decisions`

-   Unique decision ID
-   Timestamp
-   Instrument ID
-   Trigger type
-   Quote ID
-   Market high
-   Drawdown percentage
-   Proposed amount
-   Budget before and after reservation
-   Checks performed
-   Accepted/rejected result
-   Rejection reason
-   Strategy/configuration version

### `orders`

-   Internal order intent ID
-   Unique decision ID
-   Broker order ID, if returned
-   Instrument ID
-   Requested amount/quantity
-   Order type
-   Submission timestamp
-   Current status
-   Last broker update
-   Failure/reconciliation details

### `executions`

-   Broker execution/deal ID
-   Order ID
-   Execution timestamp
-   Executed quantity
-   Actual execution price
-   Fees/taxes where available
-   Currency
-   Total cost
-   Source record/reference

### `ledger_entries`

-   Immutable entry ID
-   Timestamp
-   Entry type (allocation, reservation, release, execution, fee,
    adjustment, reconciliation)
-   Amount and currency
-   Related decision/order/execution ID
-   Description

### `system_events`

-   Event ID
-   Timestamp
-   Severity
-   Component
-   Correlation ID
-   Event type
-   Structured details

### `notification_outbox`

-   Notification ID
-   Event ID
-   Telegram destination
-   Message body
-   Status (pending, sent, failed)
-   Attempts
-   Last attempt timestamp

Use decimal-safe storage for monetary values. Do not use binary
floating-point for money. Store timestamps in UTC and render them in the
operator's local timezone.

------------------------------------------------------------------------

## 7. Ledger rules

The ledger is the financial audit trail, not a general application log.

Record at least: - Monthly budget allocation. - Rollover. - Cash
reservation for a submitted order. - Reservation release after
cancellation or rejection. - Confirmed execution. - Fees and taxes when
available. - Manual adjustments and reconciliation differences.

Important: - A proposed investment is not an execution. - A submitted
order is not an execution. - A partially filled order records only the
confirmed filled quantity/value. - A rejected or cancelled order must
not appear as completed investment spend. - Never delete or overwrite a
confirmed historical execution. - Reconcile local executions against
broker history regularly.

------------------------------------------------------------------------

## 8. Telegram interface

### Notifications

Send notifications for: - Application started/stopped. - Daily or weekly
health summary (configurable). - New market high. - Dip threshold
confirmed. - Investment decision approved or blocked. - Order
submitted. - Order filled, partially filled, cancelled, or rejected. -
Monthly budget status. - API outage or stale quote. - Reconciliation
mismatch. - Automatic trading paused or resumed.

Avoid sending a message for every price poll. Apply notification
throttling and deduplication.

### Commands

Recommended read-only commands: - `/status` --- application mode,
enabled state, API health, last quote. - `/price` --- latest valid
price, timestamp, currency, drawdown. - `/budget` --- monthly
allocation, rollover, spent, reserved, remaining. - `/history` ---
recent decisions and confirmed executions. - `/rules` --- active
strategy configuration. - `/orders` --- unresolved and recent orders. -
`/health` --- database, broker, scheduler, and notification health.

Recommended control commands: - `/pause` --- disable new automated
orders immediately. - `/resume` --- re-enable only after explicit
confirmation and successful reconciliation. - `/kill` --- emergency
disable of all new order submissions. - `/dryrun` --- switch to
simulation only; never silently switch from dry-run to live. - `/help`
--- command list.

Security: - Allowlist Telegram user IDs and chat IDs. - Ignore commands
from all other users. - Do not expose API credentials, account
identifiers, or sensitive account data in messages. - Log all control
commands and their initiator. - Require a confirmation token/button or
second command for `/resume` and any live-mode change. - Telegram outage
must not cause duplicate orders or corrupt strategy state.

------------------------------------------------------------------------

## 9. Reliability, recovery, and failure handling

### API and network failures

-   Use request timeouts.
-   Retry only safe read operations automatically, with bounded
    exponential backoff and jitter.
-   Respect broker rate limits and `Retry-After` responses where
    available.
-   Do not blindly retry order submissions.
-   On an order submission timeout, mark the order `UNKNOWN` and
    reconcile with broker orders/history before any retry.

### Restart recovery

At startup: 1. Acquire a single-instance lock. 2. Load configuration and
persisted state. 3. Connect to the broker. 4. Fetch account and
instrument information. 5. Reconcile open orders and recent executions.
6. Resolve pending reservations. 7. Validate local budget against broker
cash and history. 8. Validate last known quote freshness. 9. Resume
monitoring. 10. Permit live execution only if reconciliation succeeds.

### Reconciliation

Run at startup and periodically: - Compare local open orders with broker
open orders. - Compare local executions with broker transactions. -
Compare reserved funds with unresolved orders. - Compare available cash
with broker cash. - Record any discrepancy and pause live execution
until resolved.

### Process safety

-   Single active execution worker per instrument.
-   Database transactions around state transitions.
-   Unique constraints on decision IDs, broker execution IDs, and order
    references.
-   Graceful shutdown.
-   Backups of the SQLite database.
-   No automatic deletion of audit data.

------------------------------------------------------------------------

## 10. Configuration

Keep strategy parameters outside the code in a validated configuration
file. Suggested settings:

  Setting                                                  Initial default
  ------------------------------------- ----------------------------------
  Monthly planned allocation                                           €60
  Scheduled monthly purchase                                           €15
  Scheduled purchase date                 5th or next eligible trading day
  Dip tranche 1                                                    1% / €5
  Dip tranche 2                                         2% / €5 additional
  Dip tranche 3                                         3% / €5 additional
  Maximum dip spend per cycle                                          €15
  Maximum daily automated spend                                        €15
  Maximum single order                                                 €15
  Minimum spacing between purchases                               12 hours
  Quote confirmation                      2 consecutive valid observations
  Rollover                                                         Enabled
  Maximum accumulated strategy budget                                 €180
  Seven-day unconditional fallback                                Disabled
  Live trading                                         Disabled by default
  Dry-run                                               Enabled by default

Validate configuration at startup. Reject unknown or contradictory
settings. Record a configuration version/hash with each investment
decision.

------------------------------------------------------------------------

## 11. Security

-   Keep API keys and Telegram bot tokens in environment variables or a
    secrets manager.
-   Never commit secrets to source control.
-   Restrict file and database permissions.
-   Redact secrets from logs and exception messages.
-   Use HTTPS/TLS for external API connections.
-   Restrict Telegram commands by immutable user/chat IDs.
-   Provide a documented credential rotation procedure.
-   Do not store more personal or account information than required.

------------------------------------------------------------------------

## 12. Testing and release gates

Do not go directly from development to live trading.

### Stage 1 --- Unit tests

Test: - Drawdown calculation. - High-water mark updates. - Dip-cycle
state transitions. - One-time tranche behaviour. - Monthly budget and
rollover. - Daily and per-cycle caps. - Stale quote rejection. -
Duplicate decision prevention. - Decimal rounding and currency
handling. - Order state transitions.

### Stage 2 --- Historical simulation

-   Replay historical prices through the exact strategy rules.
-   Include realistic transaction costs, spreads, FX costs, market
    closures, and broker minimums where data is available.
-   Compare against simple periodic investing.
-   Measure total contributions, cash left unused, number of purchases,
    average purchase price, maximum cash deployment, and drawdowns.
-   Avoid look-ahead bias and use the same price availability
    assumptions the live system will have.

### Stage 3 --- Dry-run / paper mode

-   Run against live quotes but do not submit orders.
-   Generate proposed decisions and hypothetical ledger entries in a
    separate simulation namespace.
-   Check that the system behaves correctly through price volatility,
    restarts, and API outages.

### Stage 4 --- Broker integration validation

-   Verify instrument identifiers, account type, currency,
    fractional-share support, minimum order size, market sessions, order
    types, rate limits, and execution-history availability against
    current Trading 212 documentation.
-   Test order lifecycle handling with the safest available non-live
    method.
-   Never assume an endpoint or feature exists without verifying it.

### Stage 5 --- Limited live pilot

-   Require explicit operator enablement.
-   Start with the smallest permitted order size and a tightly limited
    budget.
-   Review every execution and reconciliation result.
-   Keep emergency pause/kill controls available.
-   Increase limits only after a documented period of correct operation.

### Release blockers

Live trading must remain disabled if any of the following is true: -
Broker API behaviour or permissions are unverified. - Account or
instrument cannot be identified unambiguously. - Price is stale or
currency is unexpected. - Budget reconciliation fails. - An order has
unknown status. - Duplicate-order protection is not tested. - Database
recovery has not been tested. - Telegram access control is not tested. -
Dry-run results are not reviewed.

------------------------------------------------------------------------

## 13. Metrics and reports

Provide a daily/weekly summary containing: - Current instrument price
and quote timestamp. - Market high-water mark and current drawdown. -
Current dip-cycle and tranches already used. - Monthly planned
allocation. - Rollover and accumulated budget. - Executed spend and
pending reservations. - Broker cash available, if supported. - Number of
decisions, orders, fills, failures, and skipped triggers. - Current
system mode: dry-run, paused, or live. - Any reconciliation discrepancy.

Do not present unrealised profit/loss as a strategy success metric
without also showing contributions, fees, and the relevant time period.

------------------------------------------------------------------------

## 14. Implementation milestones

Build in this order:

1.  Confirm current Trading 212 API capabilities and account
    constraints.
2.  Define instrument configuration and strategy parameters.
3.  Implement database schema and migrations.
4.  Implement broker adapter in read-only mode.
5.  Implement quote validation and market-state tracking.
6.  Implement pure strategy and budget decision logic.
7.  Implement ledger and structured event logging.
8.  Implement dry-run execution and reports.
9.  Implement Telegram notifications and access-controlled commands.
10. Implement order submission, lifecycle tracking, and reconciliation.
11. Complete tests and failure simulations.
12. Enable a limited live pilot only after all release gates pass.

------------------------------------------------------------------------

## 15. Decisions that must remain explicit

Do not silently invent behaviour for these cases. Put them in
configuration or ask the operator:

-   Which instrument(s) are allowed?
-   Is €60 per month per instrument or shared across the whole
    portfolio?
-   Is the €60 actually deposited monthly, or is it an allocation from
    existing broker cash?
-   Which Trading 212 account type and API permissions are being used?
-   Which quote field is the official trigger price?
-   What happens if the instrument is suspended, delisted, or its ticker
    changes?
-   What is the maximum total amount the operator is willing to hold in
    this strategy?
-   Is live execution permitted, and who can enable it?
-   What is the policy for currency conversion and fees?

If a required answer is missing, keep the system in dry-run mode.

------------------------------------------------------------------------

## 16. Instructions to the AI coding assistant

When implementing this project:

1.  Read this document fully before proposing code or architecture
    changes.
2.  Do not start by generating the entire application in one file. Work
    in small, reviewable milestones.
3.  Before implementation, inspect the current official Trading 212 API
    documentation and verify every required endpoint, permission, order
    type, rate limit, and data field. Clearly distinguish verified
    features from assumptions.
4.  Do not fabricate API endpoints, response fields, streaming support,
    or order behaviour.
5.  Keep strategy logic independent of Trading 212 and Telegram so it
    can be tested without external services.
6.  Use `Decimal` for monetary values and explicit currency handling.
7.  Persist all state needed to prevent duplicate orders and survive
    restarts.
8.  Treat uncertain order outcomes as unknown and reconcile before
    retrying.
9.  Add unit tests for every strategy rule and state transition.
10. Keep dry-run enabled and live trading disabled by default.
11. Never enable live trading, increase limits, or place a real order
    without explicit operator authorisation.
12. Explain material design changes and update this document when the
    agreed strategy changes.
13. If requirements conflict, prioritise capital protection,
    auditability, and fail-closed behaviour; ask for clarification
    rather than guessing.
14. Do not claim that a backtest or simulation predicts future returns.

**Definition of done:** The system can explain every proposed purchase,
prove that all limits were checked, distinguish decisions from confirmed
executions, recover safely after a restart, reconcile its records with
the broker, and remain safely disabled when critical information is
uncertain.
