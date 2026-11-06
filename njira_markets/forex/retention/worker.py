"""DB-driven retention worker.

Reads ``njra_markets.retention_config`` and drops daily partitions older
than the configured window. Runs as a daemon thread inside the ticks engine.
TTL remains the static safety net.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("forex.retention.worker")

_INTERVAL_S = int(os.environ.get("RETENTION_INTERVAL_S", "300"))
_DB = os.environ.get("CLICKHOUSE_DATABASE", "default")


def _client():
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=os.environ.get("CLICKHOUSE_HOST", "indemarkets_db"),
        port=int(os.environ.get("CLICKHOUSE_PORT", "8123")),
        username=os.environ.get("CLICKHOUSE_USER", "admin"),
        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
        database="default",
        connect_timeout=5,
    )


def run_once() -> dict:
    """One idempotent retention pass. Returns a summary dict."""
    try:
        client = _client()
    except Exception as exc:  # noqa: BLE001
        logger.warning("retention: cannot connect: %s", exc)
        return {"error": str(exc)}

    try:
        rows = client.query(
            "SELECT table_name, retention_days, min_days, max_days "
            "FROM njra_markets.retention_config FINAL WHERE enabled = 1"
        ).result_rows
    except Exception as exc:  # noqa: BLE001
        logger.warning("retention: cannot read config: %s", exc)
        return {"error": str(exc)}

    dropped_total = 0
    errors: list[str] = []
    now = datetime.now(timezone.utc)

    for table_name, retention_days, min_days, max_days in rows:
        if retention_days < min_days or retention_days > max_days:
            logger.warning(
                "retention: %s invalid window %s (min %s max %s) - skipped",
                table_name, retention_days, min_days, max_days,
            )
            errors.append(f"{table_name}: invalid window")
            continue

        cutoff = (now - timedelta(days=int(retention_days))).strftime("%Y%m%d")

        try:
            all_parts = client.query(
                "SELECT DISTINCT partition FROM system.parts "
                "WHERE database = 'njra_markets' AND table = %(t)s "
                "AND active = 1",
                parameters={"t": table_name},
            ).result_rows
        except Exception as exc:  # noqa: BLE001
            logger.warning("retention: list partitions failed for %s: %s", table_name, exc)
            errors.append(f"{table_name}: list failed")
            continue

        # Partition keys come as YYYYMMDD, tf_YYYYMMDD or (tf,YYYYMMDD).
        parts = []
        for (partition,) in all_parts:
            clean = str(partition).strip("()")
            date_part = clean.split(",")[-1].strip() if "," in clean else (clean.split("_")[-1] if "_" in clean else clean)
            if len(date_part) == 8 and date_part < cutoff:
                parts.append((partition,))

        for (partition,) in parts:
            try:
                client.command(
                    f"ALTER TABLE njra_markets.`{table_name}` "
                    f"DROP PARTITION IF EXISTS '{partition}'"
                )
                dropped_total += 1
                logger.info("retention: dropped %s.%s", table_name, partition)
                # audit
                try:
                    client.insert(
                        "njra_markets.retention_audit_log",
                        [("worker", "partition_drop", table_name, partition, "success")],
                        column_names=["actor", "action", "table_name", "partition_id", "status"],
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("retention: audit write failed: %s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("retention: drop failed %s.%s: %s", table_name, partition, exc)
                errors.append(f"{table_name}.{partition}: {exc}")

    # heartbeat
    try:
        client.insert(
            "njra_markets.retention_worker_state",
            [(
                "ticks-engine",
                now,
                now if not errors else datetime(1970, 1, 1, tzinfo=timezone.utc),
                "; ".join(errors)[:500],
                0,
                dropped_total,
                0,
                int(now.timestamp() * 1000),
                int(now.timestamp() * 1000),
            )],
            column_names=["worker_id", "last_run_at", "last_success_at", "last_error",
                          "last_run_duration_ms", "partitions_dropped_total",
                          "bytes_freed_total", "config_version", "version"],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("retention: state write failed: %s", exc)

    # audit summary
    try:
        client.insert(
            "njra_markets.retention_audit_log",
            [("worker", "worker_run", "*", "success" if not errors else "failed",
              "; ".join(errors)[:500])],
            column_names=["actor", "action", "table_name", "status", "error_message"],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("retention: audit write failed: %s", exc)

    return {"dropped": dropped_total, "errors": len(errors)}


def worker_loop() -> None:
    logger.info("retention worker started (interval=%ss)", _INTERVAL_S)
    while True:
        try:
            summary = run_once()
            logger.info("retention run: %s", summary)
        except Exception:  # noqa: BLE001
            logger.exception("retention run failed")
        time.sleep(_INTERVAL_S)


def start_background() -> threading.Thread:
    t = threading.Thread(target=worker_loop, name="retention-worker", daemon=True)
    t.start()
    return t