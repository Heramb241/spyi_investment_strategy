-- 0002: state for price validation (staleness, jump guard) and new-high confirmation (milestone 5).

ALTER TABLE strategy_state ADD COLUMN last_valid_price DECTEXT;
ALTER TABLE strategy_state ADD COLUMN last_valid_at UTCTEXT;
ALTER TABLE strategy_state ADD COLUMN last_seen_price DECTEXT;
ALTER TABLE strategy_state ADD COLUMN price_unchanged_since UTCTEXT;
ALTER TABLE strategy_state ADD COLUMN jump_candidate DECTEXT;
ALTER TABLE strategy_state ADD COLUMN high_pending_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE strategy_state ADD COLUMN high_pending_min DECTEXT;
ALTER TABLE strategy_state ADD COLUMN high_pending_last_at UTCTEXT;
