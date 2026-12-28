from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from forex.clickhouse.connection import get_clickhouse_client
from forex.clickhouse.schema import get_candles_from_ch
from forex.common import normalize_symbol
from forex.research.quant import ml_capabilities, build_features, latest_signal_score, walk_forward, promotion_decision


def _candles(symbol: str, timeframe: int, limit: int):
    client = get_clickhouse_client()
    if not client:
        return []
    raw = []
    try:
        # Research/quant reads must exclude synthetic weekend gap-fill bars;
        # they would train and score the model on non-traded flat prices.
        raw = get_candles_from_ch(
            client, symbol, timeframe, limit, skip_gap_filled=True
        )
    except Exception:
        raw = []
    if not raw:
        table = f"historical_{str(symbol).lower()}"
        tf = int(timeframe)
        try:
            q = f"""
            SELECT open_time, open, high, low, close, volume
            FROM {table}
            WHERE symbol=%(symbol)s AND timeframe=%(tf)s
            ORDER BY open_time DESC
            LIMIT %(limit)s
            """
            rows = client.query(q, {"symbol": symbol, "tf": tf, "limit": int(limit)}).result_rows
            raw = [{"open_time": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume_ticks": r[5]} for r in reversed(rows)]
        except Exception:
            raw = []
    return [
        {"time": int(c["open_time"].timestamp()) if hasattr(c["open_time"], "timestamp") else int(c["open_time"]), "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"], "volume": c.get("volume_ticks", 0)}
        for c in raw
    ]


@csrf_exempt
@require_http_methods(["GET"])
def quant_score(request):
    symbol = normalize_symbol(request.GET.get("symbol") or "EURUSD")
    try:
        timeframe = int(request.GET.get("timeframe", 300))
    except (TypeError, ValueError):
        timeframe = 300
    try:
        limit = int(request.GET.get("limit", 1000))
    except (TypeError, ValueError):
        limit = 1000
    limit = max(200, min(limit, 5000))
    candles = _candles(symbol, timeframe, limit)
    df = build_features(candles)
    score = latest_signal_score(df)
    score.update({"symbol": symbol, "timeframe": timeframe, "candles": len(candles)})
    return JsonResponse(score)


@csrf_exempt
@require_http_methods(["GET"])
def quant_capabilities(request):
    return JsonResponse(ml_capabilities())


@csrf_exempt
@require_http_methods(["GET"])
def quant_registry(request):
    from forex.models import QuantModelRun
    try:
        limit = max(1, min(int(request.GET.get("limit", 50)), 500))
    except (TypeError, ValueError):
        limit = 50
    runs = []
    for row in QuantModelRun.objects.order_by("-created_at")[:limit]:
        runs.append({
            "id": row.id,
            "created_at": row.created_at.isoformat(),
            "symbol": row.symbol,
            "timeframe": row.timeframe,
            "model_type": row.model_type,
            "status": row.status,
            "accuracy": row.accuracy,
            "n": row.n,
            "promote": row.promote,
            "reasons": row.reasons,
        })
    latest_promoted = QuantModelRun.objects.filter(status=QuantModelRun.STATUS_PROMOTED).order_by("-created_at").first()
    return JsonResponse({
        "runs": runs,
        "latest_promoted": latest_promoted.id if latest_promoted else None,
    })


@csrf_exempt
@require_http_methods(["GET"])
def quant_walkforward(request):
    symbol = normalize_symbol(request.GET.get("symbol") or "EURUSD")
    try:
        timeframe = int(request.GET.get("timeframe", 300))
    except (TypeError, ValueError):
        timeframe = 300
    try:
        limit = int(request.GET.get("limit", 2000))
    except (TypeError, ValueError):
        limit = 2000
    try:
        train_size = int(request.GET.get("train_size", 300))
    except (TypeError, ValueError):
        train_size = 300
    try:
        test_size = int(request.GET.get("test_size", 50))
    except (TypeError, ValueError):
        test_size = 50
    try:
        embargo = int(request.GET.get("embargo", 1))
    except (TypeError, ValueError):
        embargo = 1
    model_type = (request.GET.get("model_type") or "ridge").lower()
    limit = max(300, min(limit, 10000))
    candles = _candles(symbol, timeframe, limit)
    df = build_features(candles)
    report = walk_forward(df, target="target_ret_1", train_size=train_size, test_size=test_size, embargo=embargo, model_type=model_type)
    report["promotion"] = promotion_decision(report)
    report.update({"symbol": symbol, "timeframe": timeframe, "candles": len(candles)})
    return JsonResponse(report)
