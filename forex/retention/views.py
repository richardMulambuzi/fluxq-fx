"""Django views for the retention admin API + pages."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from forex.dashboard_view import _gate, _is_authed, _page


_TF_NAMES = {"60": "1m", "300": "5m", "900": "15m", "3600": "1h", "14400": "4h", "86400": "1d"}


def _tf_name(tf: str) -> str:
    return _TF_NAMES.get(tf, tf + "s")


def _client():
    from forex.clickhouse.connection import get_clickhouse_client

    return get_clickhouse_client()


def _json_ok(data):
    return JsonResponse({"data": data, "meta": {"ts": datetime.now(timezone.utc).isoformat()}})


def _json_err(msg, status=400):
    return JsonResponse({"error": {"code": "retention_error", "message": msg}}, status=status)


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@require_http_methods(["GET"])
def api_retention_config(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)
    rows = client.query(
        "SELECT table_name, display_name, retention_days, min_days, max_days, "
        "enabled, updated_by, updated_at, notes "
        "FROM njra_markets.retention_config FINAL ORDER BY table_name"
    ).result_rows
    tables = []
    for r in rows:
        # partition stats
        try:
            pstats = client.query(
                "SELECT countDistinct(partition), min(partition), max(partition), "
                "sum(bytes_on_disk) FROM system.parts "
                "WHERE database='njra_markets' AND table=%(t)s AND active=1",
                parameters={"t": r[0]},
            ).result_rows[0]
            part_count, oldest, newest, bytes_on_disk = pstats
        except Exception:  # noqa: BLE001
            part_count, oldest, newest, bytes_on_disk = 0, None, None, 0
        tables.append({
            "table_name": r[0],
            "display_name": r[1],
            "retention_days": r[2],
            "min_days": r[3],
            "max_days": r[4],
            "enabled": bool(r[5]),
            "updated_by": r[6],
            "updated_at": r[7].isoformat() if hasattr(r[7], "isoformat") else str(r[7]),
            "notes": r[8],
            "partitions": part_count,
            "oldest_partition": oldest,
            "newest_partition": newest,
            "bytes_on_disk": bytes_on_disk,
        })
    return _json_ok({"tables": tables})


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
def api_retention_config_detail(request: HttpRequest, table: str) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)

    if request.method == "GET":
        rows = client.query(
            "SELECT table_name, display_name, retention_days, min_days, max_days, "
            "enabled, updated_by, updated_at, notes "
            "FROM njra_markets.retention_config FINAL WHERE table_name = %(t)s",
            parameters={"t": table},
        ).result_rows
        if not rows:
            return _json_err("not found", 404)
        r = rows[0]
        return _json_ok({
            "table_name": r[0], "display_name": r[1], "retention_days": r[2],
            "min_days": r[3], "max_days": r[4], "enabled": bool(r[5]),
            "updated_by": r[6],
            "updated_at": r[7].isoformat() if hasattr(r[7], "isoformat") else str(r[7]),
            "notes": r[8],
        })

    # PATCH
    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return _json_err("invalid json", 400)
    new_days = body.get("retention_days")
    notes = body.get("notes")
    if new_days is None:
        return _json_err("retention_days required", 400)

    rows = client.query(
        "SELECT retention_days, min_days, max_days FROM njra_markets.retention_config FINAL "
        "WHERE table_name = %(t)s",
        parameters={"t": table},
    ).result_rows
    if not rows:
        return _json_err("not found", 404)
    old_days, min_days, max_days = rows[0]
    if new_days < min_days or new_days > max_days:
        return _json_err(f"retention_days must be between {min_days} and {max_days}", 422)

    # confirm-shrink check
    if new_days < old_days:
        confirm = request.headers.get("X-Confirm-Shrink", "").lower() == "true"
        if not confirm:
            # compute preview
            cutoff = (datetime.now(timezone.utc) - timedelta(days=int(new_days))).strftime("%Y%m%d")
            try:
                parts = client.query(
                    "SELECT count(), sum(bytes_on_disk) FROM system.parts "
                    "WHERE database='njra_markets' AND table=%(t)s AND active=1 AND partition < %(c)s",
                    parameters={"t": table, "c": cutoff},
                ).result_rows[0]
                part_count, bytes_free = parts
            except Exception:  # noqa: BLE001
                part_count, bytes_free = 0, 0
            return JsonResponse({
                "error": {
                    "code": "requires_confirmation",
                    "message": "Shrinking requires X-Confirm-Shrink: true header",
                    "details": {
                        "old": old_days, "new": new_days,
                        "partitions_to_drop": part_count,
                        "bytes_to_free": bytes_free,
                    },
                }
            }, status=409)

    from clickhouse_connect import get_client as _gc  # noqa: F401

    # Apply config change
    version = int(datetime.now(timezone.utc).timestamp() * 1000)
    client.insert(
        "njra_markets.retention_config",
        [(table, body.get("display_name", ""), new_days, min_days, max_days,
          1, request.user.username if hasattr(request, "user") and request.user.is_authenticated else "operator",
          datetime.now(timezone.utc), version, notes or "")],
        column_names=["table_name", "display_name", "retention_days", "min_days", "max_days",
                      "enabled", "updated_by", "updated_at", "updated_version", "notes"],
    )
    # audit
    try:
        client.insert(
            "njra_markets.retention_audit_log",
            [("operator", "config_change", table, str(old_days), str(new_days), "success")],
            column_names=["actor", "action", "table_name", "old_value", "new_value", "status"],
        )
    except Exception:  # noqa: BLE001
        pass

    return _json_ok({"table_name": table, "retention_days": new_days, "old": old_days})


@csrf_exempt
@require_http_methods(["POST"])
def api_retention_preview(request: HttpRequest, table: str) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)
    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return _json_err("invalid json", 400)
    new_days = body.get("retention_days")
    if new_days is None:
        return _json_err("retention_days required", 400)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(new_days))).strftime("%Y%m%d")
    try:
        all_parts = client.query(
            "SELECT partition, sum(bytes_on_disk) FROM system.parts "
            "WHERE database='njra_markets' AND table=%(t)s AND active=1 "
            "GROUP BY partition ORDER BY partition",
            parameters={"t": table},
        ).result_rows
    except Exception:  # noqa: BLE001
        all_parts = []
    partitions = []
    for p in all_parts:
        clean = str(p[0]).strip("()")
        date_part = clean.split(",")[-1].strip() if "," in clean else (clean.split("_")[-1] if "_" in clean else clean)
        if len(date_part) == 8 and date_part < cutoff:
            partitions.append({"partition": p[0], "bytes": p[1]})
    total_bytes = sum(p["bytes"] for p in partitions)
    return _json_ok({
        "table": table,
        "retention_days": new_days,
        "cutoff": cutoff,
        "partitions_to_drop": len(partitions),
        "bytes_to_free": total_bytes,
        "partitions": partitions,
    })


@require_http_methods(["GET"])
def api_retention_audit(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)
    limit = min(int(request.GET.get("limit", 50)), 200)
    offset = int(request.GET.get("offset", 0))
    table_filter = request.GET.get("table", "")
    action_filter = request.GET.get("action", "")
    status_filter = request.GET.get("status", "")

    where = "WHERE 1=1"
    params = {"lim": limit, "off": offset}
    if table_filter:
        where += " AND table_name = %(tf)s"
        params["tf"] = table_filter
    if action_filter:
        where += " AND action = %(af)s"
        params["af"] = action_filter
    if status_filter:
        where += " AND status = %(sf)s"
        params["sf"] = status_filter

    rows = client.query(
        f"SELECT event_time, actor, action, table_name, partition_id, "
        f"old_value, new_value, status, error_message, duration_ms "
        f"FROM njra_markets.retention_audit_log {where} "
        f"ORDER BY event_time DESC LIMIT %(lim)s OFFSET %(off)s",
        parameters=params,
    ).result_rows
    items = []
    for r in rows:
        items.append({
            "event_time": r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0]),
            "actor": r[1], "action": r[2], "table_name": r[3],
            "partition_id": r[4], "old_value": r[5], "new_value": r[6],
            "status": r[7], "error_message": r[8], "duration_ms": r[9],
        })
    return _json_ok({"items": items, "limit": limit, "offset": offset})


@require_http_methods(["GET"])
def api_retention_health(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)
    try:
        state_rows = client.query(
            "SELECT worker_id, last_run_at, last_success_at, last_error, "
            "partitions_dropped_total, bytes_freed_total "
            "FROM njra_markets.retention_worker_state FINAL"
        ).result_rows
    except Exception:  # noqa: BLE001
        state_rows = []
    state = None
    if state_rows:
        r = state_rows[0]
        state = {
            "worker_id": r[0],
            "last_run_at": r[1].isoformat() if hasattr(r[1], "isoformat") else str(r[1]),
            "last_success_at": r[2].isoformat() if hasattr(r[2], "isoformat") else str(r[2]),
            "last_error": r[3],
            "partitions_dropped_total": r[4],
            "bytes_freed_total": r[5],
        }

    # drift detection
    drift = []
    try:
        cfg_rows = client.query(
            "SELECT table_name, retention_days FROM njra_markets.retention_config FINAL WHERE enabled = 1"
        ).result_rows
        for tname, rdays in cfg_rows:
            try:
                pstats = client.query(
                    "SELECT min(partition), max(partition) FROM system.parts "
                    "WHERE database='njra_markets' AND table=%(t)s AND active=1",
                    parameters={"t": tname},
                ).result_rows[0]
                oldest, newest = pstats
                if oldest and newest:
                    from datetime import datetime as _dt
                    o = _dt.strptime(str(oldest), "%Y%m%d").date()
                    n = _dt.strptime(str(newest), "%Y%m%d").date()
                    actual_age = (n - o).days
                    drift.append({
                        "table": tname, "configured_days": rdays,
                        "actual_age_days": actual_age,
                        "drift_days": actual_age - rdays,
                        "drifting": actual_age > rdays + 2,
                    })
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass

    return _json_ok({"worker": state, "drift": drift})


@require_http_methods(["GET"])
def api_retention_partitions(request: HttpRequest, table: str) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    client = _client()
    if client is None:
        return _json_err("clickhouse unreachable", 503)
    try:
        rows = client.query(
            "SELECT partition, sum(rows), sum(bytes_on_disk), min(min_time), max(max_time) "
            "FROM system.parts "
            "WHERE database='njra_markets' AND table=%(t)s AND active=1 "
            "GROUP BY partition ORDER BY partition",
            parameters={"t": table},
        ).result_rows
    except Exception:  # noqa: BLE001
        rows = []
    items = []
    for r in rows:
        part = str(r[0])
        # Friendly name: "(14400,20261027)" -> "4h · 2026-10-27"
        clean = part.strip("()")
        if "," in clean:
            tf_str, date_str = clean.split(",")
        else:
            tf_str, date_str = clean, ""
        tf_name = _tf_name(tf_str.strip())
        friendly = f"{tf_name} · {date_str[:4]}-{date_str[4:6]}-{date_str[6:]}" if len(date_str.strip()) == 8 else part
        items.append({
            "partition": part,
            "partition_friendly": friendly,
            "rows": r[1],
            "bytes": r[2],
            "min_time": str(r[3])[:19] if r[3] is not None else None,
            "max_time": str(r[4])[:19] if r[4] is not None else None,
        })
    return _json_ok({"table": table, "partitions": items})


@csrf_exempt
@require_http_methods(["POST"])
def api_retention_run_now(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    try:
        from forex.retention.worker import run_once
        summary = run_once()
        return _json_ok({"summary": summary})
    except Exception as exc:  # noqa: BLE001
        return _json_err(str(exc), 500)


# ---------------------------------------------------------------------------
# HTML pages
# ---------------------------------------------------------------------------

def retention_overview(request: HttpRequest) -> HttpResponse:
    return _page(request, "retention_overview.html", "retention")


def retention_detail(request: HttpRequest, table: str) -> HttpResponse:
    from forex.dashboard_view import _gate, NAV, _pusher_config
    import json
    return render(
        request,
        "retention_detail.html",
        {**_gate(request), "nav": NAV, "active": "retention",
         "pusher": json.dumps(_pusher_config()), "table": table},
    )


def retention_audit_page(request: HttpRequest) -> HttpResponse:
    return _page(request, "retention_audit.html", "retention")


def retention_health_page(request: HttpRequest) -> HttpResponse:
    return _page(request, "retention_health.html", "retention")