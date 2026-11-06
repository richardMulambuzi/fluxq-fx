-- ============================================================================
-- Migrate forex_ticks from unpartitioned to daily partitions.
-- Steps: create v2 → migrate data → rename → (manual) drop old.
-- Run manually; NOT applied by ensure_schema.
-- ============================================================================

-- 1. Create partitioned table
CREATE TABLE IF NOT EXISTS njra_markets.forex_ticks_v2
(
    provider  String DEFAULT 'pepperstone',
    symbol    String,
    bid       Float64,
    ask       Float64,
    spread    Float32,
    digits    UInt8,
    timestamp DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = MergeTree()
PARTITION BY toYYYYMMDD(timestamp)
ORDER BY (symbol, timestamp)
TTL toDateTime(timestamp) + INTERVAL 90 DAY DELETE;

-- 2. Migrate data (idempotent: only if v2 is empty)
INSERT INTO njra_markets.forex_ticks_v2 (provider, symbol, bid, ask, spread, digits, timestamp)
SELECT provider, symbol, bid, ask, spread, digits, timestamp
FROM njra_markets.forex_ticks
WHERE (SELECT count() FROM njra_markets.forex_ticks_v2) = 0;

-- 3. Rename (run after stopping the ingestion service)
-- RENAME TABLE njra_markets.forex_ticks TO njra_markets.forex_ticks_old,
--              njra_markets.forex_ticks_v2 TO njra_markets.forex_ticks;

-- 4. After verifying row counts match, drop the old table:
-- DROP TABLE IF EXISTS njra_markets.forex_ticks_old;