-- ============================================================================
-- njra_markets retention tables - source of truth for dynamic retention
-- Idempotent: safe to re-run.
-- ============================================================================

CREATE TABLE IF NOT EXISTS njra_markets.retention_config
(
    table_name        String,
    display_name      String DEFAULT '',
    retention_days    UInt16,
    min_days          UInt16 DEFAULT 7,
    max_days          UInt16 DEFAULT 730,
    enabled           UInt8  DEFAULT 1,
    updated_by        String DEFAULT '',
    updated_at        DateTime64(3) DEFAULT now64(3),
    updated_version   UInt64 DEFAULT toUnixTimestamp64Milli(now64(3)),
    notes             String DEFAULT ''
)
ENGINE = ReplacingMergeTree(updated_version)
ORDER BY (table_name);

CREATE TABLE IF NOT EXISTS njra_markets.retention_audit_log
(
    event_time      DateTime64(3) DEFAULT now64(3),
    actor           String,
    action          LowCardinality(String),
    table_name      String,
    partition_id    String DEFAULT '',
    old_value       String DEFAULT '',
    new_value       String DEFAULT '',
    status          LowCardinality(String),
    error_message   String DEFAULT '',
    duration_ms     UInt32 DEFAULT 0
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(event_time)
ORDER BY (event_time, action, table_name)
TTL toDateTime(event_time) + INTERVAL 365 DAY;

CREATE TABLE IF NOT EXISTS njra_markets.retention_worker_state
(
    worker_id                String,
    last_run_at              DateTime64(3),
    last_success_at          DateTime64(3),
    last_error               String DEFAULT '',
    last_run_duration_ms     UInt32 DEFAULT 0,
    partitions_dropped_total UInt64 DEFAULT 0,
    bytes_freed_total        UInt64 DEFAULT 0,
    config_version           UInt64 DEFAULT 0,
    version                  UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (worker_id);

-- ============================================================================
-- forex_ticks: daily partitions + 90-day safety-net TTL
-- ============================================================================
-- NOTE: If the table already exists WITHOUT daily partitions, use
-- 03_migrate_partitions.sql to migrate. This DDL only applies to fresh installs.
CREATE TABLE IF NOT EXISTS njra_markets.forex_ticks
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