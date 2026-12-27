-- ============================================================================
-- Seed retention_config with default windows.
-- Idempotent: only inserts if the table is empty.
-- ============================================================================

INSERT INTO njra_markets.retention_config
    (table_name, display_name, retention_days, min_days, max_days, updated_by, notes)
SELECT * FROM (
    SELECT 'forex_ticks' AS table_name, 'Raw ticks' AS display_name, toUInt16(90) AS retention_days, toUInt16(7) AS min_days, toUInt16(730) AS max_days, 'bootstrap' AS updated_by, 'rolling raw ticks' AS notes
    UNION ALL
    SELECT 'forex_candles_1m', '1-minute candles', 730, 30, 3650, 'bootstrap', 'long-lived for backtests'
    UNION ALL
    SELECT 'forex_candles_5m', '5-minute candles', 730, 30, 3650, 'bootstrap', ''
    UNION ALL
    SELECT 'forex_candles_15m', '15-minute candles', 730, 30, 3650, 'bootstrap', ''
    UNION ALL
    SELECT 'forex_candles_1h', '1-hour candles', 730, 30, 3650, 'bootstrap', ''
    UNION ALL
    SELECT 'forex_candles_1d', 'Daily candles', 3650, 30, 3650, 'bootstrap', 'permanent - 10y'
)
WHERE (SELECT count() FROM njra_markets.retention_config) = 0;