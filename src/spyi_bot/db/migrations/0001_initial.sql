-- 0001: initial schema (spec §6, adapted per docs/decisions.md).
--
-- Column type conventions (see db/connection.py):
--   DECTEXT  exact decimal stored as TEXT (money, prices, quantities, percentages). Never REAL.
--   UTCTEXT  ISO-8601 UTC timestamp stored as TEXT.
-- Both names contain "TEXT" so SQLite gives them TEXT affinity and never converts to float.
-- The typeof() CHECKs are only a backstop: affinity turns numbers into text before CHECK runs,
-- so floats are refused in Python (db/connection.py) before they reach SQLite.
-- Never SUM() money in SQL (SQLite would use floats); sum Decimals in Python.
--
-- Dry-run and live use separate database files (db_meta.mode), so simulated decisions and
-- hypothetical ledger entries can never mix with real ones.

CREATE TABLE db_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE instruments (
    id          INTEGER PRIMARY KEY,
    ticker      TEXT NOT NULL UNIQUE,
    isin        TEXT NOT NULL,
    name        TEXT,
    currency    TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    config_hash TEXT NOT NULL,
    created_at  UTCTEXT NOT NULL
);

-- Every price the bot looked at, valid or not, with the reason it was (in)valid.
CREATE TABLE price_observations (
    id              INTEGER PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
    source          TEXT NOT NULL CHECK (source IN ('t212_position', 'external', 'external_history')),
    price           DECTEXT NOT NULL CHECK (typeof(price) = 'text'),
    currency        TEXT NOT NULL,
    received_at     UTCTEXT NOT NULL,
    provider_ts     UTCTEXT,                 -- NULL when the source gives no timestamp (T212 positions)
    market_open     INTEGER NOT NULL CHECK (market_open IN (0, 1)),
    validity        TEXT NOT NULL CHECK (validity IN ('valid', 'stale', 'market_closed', 'mismatch', 'malformed')),
    validity_reason TEXT
);
CREATE INDEX ix_price_obs_instrument_time ON price_observations (instrument_id, received_at);

-- A dip cycle starts at the first confirmed >= 1% drawdown and ends on a new confirmed high.
CREATE TABLE dip_cycles (
    id             INTEGER PRIMARY KEY,
    instrument_id  INTEGER NOT NULL REFERENCES instruments(id),
    reference_high DECTEXT NOT NULL CHECK (typeof(reference_high) = 'text'),
    started_at     UTCTEXT NOT NULL,
    ended_at       UTCTEXT,
    end_reason     TEXT,
    CHECK ((ended_at IS NULL) = (end_reason IS NULL))
);
-- At most one open cycle per instrument.
CREATE UNIQUE INDEX ux_dip_cycles_one_open ON dip_cycles (instrument_id) WHERE ended_at IS NULL;

-- Current per-instrument strategy state. Mutable, guarded by state_version (optimistic locking).
CREATE TABLE strategy_state (
    instrument_id            INTEGER PRIMARY KEY REFERENCES instruments(id),
    market_high              DECTEXT CHECK (market_high IS NULL OR typeof(market_high) = 'text'),
    market_high_at           UTCTEXT,
    market_high_seeded       INTEGER NOT NULL DEFAULT 0 CHECK (market_high_seeded IN (0, 1)),
    current_dip_cycle_id     INTEGER REFERENCES dip_cycles(id),
    pending_threshold        TEXT,           -- e.g. 'small:1' or 'new_high' awaiting confirmation
    pending_confirmations    INTEGER NOT NULL DEFAULT 0,
    pending_last_obs_id      INTEGER REFERENCES price_observations(id),
    last_bot_buy_at          UTCTEXT,        -- drives the 7-day fallback timer (D16-D17)
    last_execution_price     DECTEXT CHECK (last_execution_price IS NULL OR typeof(last_execution_price) = 'text'),
    paused                   INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    pause_reason             TEXT,
    state_version            INTEGER NOT NULL DEFAULT 0,
    updated_at               UTCTEXT NOT NULL
);

-- Every proposed investment, approved or rejected, with everything needed to explain it. Immutable.
CREATE TABLE decisions (
    id                   TEXT PRIMARY KEY,   -- UUID
    created_at           UTCTEXT NOT NULL,
    instrument_id        INTEGER NOT NULL REFERENCES instruments(id),
    trigger_type         TEXT NOT NULL CHECK (trigger_type IN ('small_dip', 'steep_dip', 'fallback', 'manual')),
    pot                  TEXT NOT NULL CHECK (pot IN ('regular', 'reserve')),
    dip_cycle_id         INTEGER REFERENCES dip_cycles(id),
    tranche_index        INTEGER,
    price_observation_id INTEGER REFERENCES price_observations(id),
    price                DECTEXT CHECK (price IS NULL OR typeof(price) = 'text'),
    market_high          DECTEXT CHECK (market_high IS NULL OR typeof(market_high) = 'text'),
    drawdown_pct         DECTEXT CHECK (drawdown_pct IS NULL OR typeof(drawdown_pct) = 'text'),
    proposed_amount      DECTEXT NOT NULL CHECK (typeof(proposed_amount) = 'text'),
    pot_balance_before   DECTEXT NOT NULL CHECK (typeof(pot_balance_before) = 'text'),
    pot_balance_after    DECTEXT NOT NULL CHECK (typeof(pot_balance_after) = 'text'),
    checks_json          TEXT NOT NULL,      -- ordered list of {check, passed, detail}
    outcome              TEXT NOT NULL CHECK (outcome IN ('approved', 'rejected')),
    rejection_reason     TEXT,
    config_hash          TEXT NOT NULL,
    CHECK ((outcome = 'rejected') = (rejection_reason IS NOT NULL)),
    CHECK ((trigger_type IN ('small_dip', 'steep_dip')) = (dip_cycle_id IS NOT NULL AND tranche_index IS NOT NULL))
);
CREATE INDEX ix_decisions_instrument_time ON decisions (instrument_id, created_at);

-- Which tranches fired in which cycle. The unique key makes "once per cycle" a database guarantee.
CREATE TABLE cycle_tranches (
    dip_cycle_id  INTEGER NOT NULL REFERENCES dip_cycles(id),
    kind          TEXT NOT NULL CHECK (kind IN ('small', 'steep')),
    tranche_index INTEGER NOT NULL,
    decision_id   TEXT NOT NULL UNIQUE REFERENCES decisions(id),
    fired_at      UTCTEXT NOT NULL,
    PRIMARY KEY (dip_cycle_id, kind, tranche_index)
);

-- Order intents (persisted before any broker call) and their lifecycle. One order per decision.
CREATE TABLE orders (
    id                    TEXT PRIMARY KEY,  -- UUID
    decision_id           TEXT NOT NULL UNIQUE REFERENCES decisions(id),
    broker_order_id       TEXT UNIQUE,
    instrument_id         INTEGER NOT NULL REFERENCES instruments(id),
    requested_amount      DECTEXT NOT NULL CHECK (typeof(requested_amount) = 'text'),
    requested_quantity    DECTEXT CHECK (requested_quantity IS NULL OR typeof(requested_quantity) = 'text'),
    order_type            TEXT NOT NULL CHECK (order_type IN ('market')),
    status                TEXT NOT NULL CHECK (status IN (
                              'intent', 'submitted', 'unknown', 'new', 'partially_filled',
                              'filled', 'cancelled', 'rejected', 'simulated')),
    created_at            UTCTEXT NOT NULL,
    submitted_at          UTCTEXT,
    last_broker_update_at UTCTEXT,
    details_json          TEXT
);
-- At most one unresolved order per instrument (spec §3.7).
CREATE UNIQUE INDEX ux_orders_one_unresolved ON orders (instrument_id)
    WHERE status IN ('intent', 'submitted', 'unknown', 'new', 'partially_filled');

-- Confirmed fills from the broker (or simulated fills in a dry-run database). Immutable.
CREATE TABLE executions (
    id              INTEGER PRIMARY KEY,
    broker_fill_id  TEXT NOT NULL UNIQUE,
    order_id        TEXT NOT NULL REFERENCES orders(id),
    executed_at     UTCTEXT NOT NULL,
    quantity        DECTEXT NOT NULL CHECK (typeof(quantity) = 'text'),
    price           DECTEXT NOT NULL CHECK (typeof(price) = 'text'),
    fees            DECTEXT NOT NULL CHECK (typeof(fees) = 'text'),
    total_cost      DECTEXT NOT NULL CHECK (typeof(total_cost) = 'text'),
    currency        TEXT NOT NULL,
    source_ref      TEXT,
    recorded_at     UTCTEXT NOT NULL
);

-- Monthly opening snapshot per pot.
CREATE TABLE budget_periods (
    period             TEXT NOT NULL CHECK (period GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]'),
    pot                TEXT NOT NULL CHECK (pot IN ('regular', 'reserve')),
    allocated          DECTEXT NOT NULL CHECK (typeof(allocated) = 'text'),
    carried_in         DECTEXT NOT NULL CHECK (typeof(carried_in) = 'text'),
    cap                DECTEXT NOT NULL CHECK (typeof(cap) = 'text'),
    excess_unallocated DECTEXT NOT NULL CHECK (typeof(excess_unallocated) = 'text'),
    config_hash        TEXT NOT NULL,
    created_at         UTCTEXT NOT NULL,
    PRIMARY KEY (period, pot)
);

-- Financial audit trail. Append-only (triggers below). Pot balance = sum of amounts per pot.
-- Sign convention: positive adds to the pot, negative removes from it.
CREATE TABLE ledger_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   UTCTEXT NOT NULL,
    pot          TEXT NOT NULL CHECK (pot IN ('regular', 'reserve')),
    entry_type   TEXT NOT NULL CHECK (entry_type IN (
                     'allocation', 'rollover', 'excess', 'reservation', 'release',
                     'execution', 'fee', 'adjustment', 'reconciliation')),
    amount       DECTEXT NOT NULL CHECK (typeof(amount) = 'text'),
    currency     TEXT NOT NULL,
    period       TEXT,
    decision_id  TEXT REFERENCES decisions(id),
    order_id     TEXT REFERENCES orders(id),
    execution_id INTEGER REFERENCES executions(id),
    description  TEXT NOT NULL
);
CREATE INDEX ix_ledger_pot ON ledger_entries (pot, id);

-- Operational/diagnostic log, separate from the ledger.
CREATE TABLE system_events (
    id             INTEGER PRIMARY KEY,
    created_at     UTCTEXT NOT NULL,
    severity       TEXT NOT NULL CHECK (severity IN ('debug', 'info', 'warning', 'error', 'critical')),
    component      TEXT NOT NULL,
    correlation_id TEXT,
    event_type     TEXT NOT NULL,
    details_json   TEXT
);
CREATE INDEX ix_events_time ON system_events (created_at);

CREATE TABLE notification_outbox (
    id              INTEGER PRIMARY KEY,
    event_id        INTEGER REFERENCES system_events(id),
    dedup_key       TEXT NOT NULL UNIQUE,
    destination     TEXT NOT NULL,
    body            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at UTCTEXT,
    created_at      UTCTEXT NOT NULL
);

-- Immutability of audit tables (spec §7, CLAUDE.md rule 7). Corrections are new rows.
CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END;
CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END;

CREATE TRIGGER executions_no_update BEFORE UPDATE ON executions
BEGIN SELECT RAISE(ABORT, 'executions are immutable'); END;
CREATE TRIGGER executions_no_delete BEFORE DELETE ON executions
BEGIN SELECT RAISE(ABORT, 'executions are immutable'); END;

CREATE TRIGGER decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions are immutable'); END;
CREATE TRIGGER decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions are immutable'); END;

CREATE TRIGGER price_obs_no_update BEFORE UPDATE ON price_observations
BEGIN SELECT RAISE(ABORT, 'price_observations are immutable'); END;

CREATE TRIGGER cycle_tranches_no_update BEFORE UPDATE ON cycle_tranches
BEGIN SELECT RAISE(ABORT, 'cycle_tranches are immutable'); END;
CREATE TRIGGER cycle_tranches_no_delete BEFORE DELETE ON cycle_tranches
BEGIN SELECT RAISE(ABORT, 'cycle_tranches are immutable'); END;
