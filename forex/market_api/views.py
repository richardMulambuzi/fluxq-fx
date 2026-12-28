"""
Market-data API endpoints for the Next.js dashboard.

Four read-only endpoints, all backed entirely by REAL ClickHouse data (no
fabricated values). They are co-located with the ctrader pipeline views
(``forex.ticks_views``) and registered in the same urlconf as
``/api/chart-data/``.

    GET /api/market/candles/?symbol=EURUSD&timeframe=15m&limit=200
    GET /api/market/analyze/<symbol>/
    GET /api/signals/live/
    GET /api/signals/history/?limit=50
    GET /api/strategies/performance/

Contract notes:
    * Responses are plain JSON matching the fixed contract (no DRF
      ``{status, message, data, errors}`` envelope) so the dashboard can
      consume them directly.
    * Reads are best-effort: when ClickHouse is unreachable or a table is
      empty/missing, endpoints return the contract's empty shape
      (e.g. ``{"candles": []}``) instead of an error, so the UI renders an
      empty state rather than crashing.
    * Symbol normalization strips the legacy ``frx``/``FRX`` prefix and
      upper-cases (see ``forex.common.normalize_symbol``).
    * Inputs are validated: symbol allowlist regex, timeframe whitelist,
      limit clamped to 1..1000.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from functools import lru_cache

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from forex.clickhouse.connection import get_clickhouse_client
from forex.clickhouse.schema import TICKS_TABLE, get_candles_from_ch, get_signals_v2
from forex.common import is_valid_symbol, normalize_symbol
from forex.models import ChartDrawing
from forex.realtime import broadcast_event
from forex.analysis.signal_lifecycle import (
    SignalState,
    Signal,
    SignalLifecycleManager,
    _STATUS_V1_BY_STATE,
    _SIGNAL_TYPE_BY_STRATEGY,
    instrument_for_symbol,
    execution_defaults,
    risk_defaults,
    compute_rr,
    validation_for_signal,
    get_global_lifecycle,
)

logger = logging.getLogger("forex.market_api")


# ---------------------------------------------------------------------------
# Trading symbol / asset configuration (env-driven, per-process cached)
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _load_trading_config() -> dict:
    """
    Resolve the trading symbol list and asset metadata from the environment.

    ``TRADING_SYMBOLS`` is the primary source (comma-separated), falling back
    to ``CTRADER_SYMBOLS`` and legacy ``PEPPERSTONE_SYMBOLS``. ``TRADING_ASSETS`` is a JSON array of
    metadata objects; on any parse failure it degrades to an empty list rather
    than raising, so the endpoint always returns a valid contract shape.

    Cached per-process (``lru_cache``) because the values are static for the
    lifetime of a worker.
    """
    symbols_raw = (
        os.environ.get("TRADING_SYMBOLS")
        or os.environ.get("CTRADER_SYMBOLS")
        or os.environ.get("PEPPERSTONE_SYMBOLS", "")
    )
    symbols = [s.strip().upper() for s in symbols_raw.split(",") if s.strip()]

    assets: list = []
    assets_raw = os.environ.get("TRADING_ASSETS", "")
    if assets_raw:
        try:
            parsed = json.loads(assets_raw)
            if isinstance(parsed, list):
                assets = parsed
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning("TRADING_ASSETS is not valid JSON, using []: %s", exc)
            assets = []

    return {"symbols": symbols, "assets": assets}

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------
# Timeframe label -> bucket size in minutes (for ClickHouse INTERVAL).
# Whitelisted per contract: "1m","5m","15m","1h","4h".
TIMEFRAME_MINUTES: dict[str, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "1h": 60,
    "4h": 240,
}

CANDLES_LIMIT_MIN = 1
CANDLES_LIMIT_MAX = 1000
CANDLES_LIMIT_DEFAULT = 200

# Number of 15m buckets used for SMA20/SMA50 in /api/market/analyze/.
ANALYZE_BUCKETS = 200

SIGNALS_LIVE_LIMIT = 50
SIGNALS_HISTORY_DEFAULT = 50
SIGNALS_HISTORY_MAX = 1000

# ClickHouse signals table - v2 is the only signals store.
SIGNALS_V2_TABLE = os.environ.get(
    "CLICKHOUSE_SIGNALS_V2_TABLE", "njra_markets.trading_signals_v2"
)


# ---------------------------------------------------------------------------
# ClickHouse helpers (best-effort; never raise to the caller)
# ---------------------------------------------------------------------------
def _safe_client():
    """
    Return a ClickHouse client or ``None`` when one cannot be obtained.

    Wrapping ``get_clickhouse_client`` lets the endpoints degrade to the
    contract's empty shape when ClickHouse is unreachable or unconfigured,
    instead of returning a 500.
    """
    try:
        return get_clickhouse_client()
    except Exception as exc:  # noqa: BLE001 - best-effort, degrade gracefully
        logger.warning("ClickHouse client unavailable: %s", exc)
        return None


def _fetch_ohlc(client, symbol: str, minutes: int, limit: int) -> list[dict]:
    """
    Aggregate OHLC bars for ``symbol`` from the ticks table, bucketed into
    ``minutes`` intervals, most-recent ``limit`` bars, in chronological order.

    Uses the ``bid`` column for OHLC (consistent with
    ``forex.clickhouse.schema.get_ohlc_bars``). ``time`` is returned as an
    epoch-seconds integer. Returns ``[]`` on any failure.
    """
    # TICKS_TABLE is a trusted environment constant (never user input); the
    # symbol is bound via parameters.
    sql = (
        "SELECT "
        "toUnixTimestamp(toStartOfInterval(timestamp, "
        "INTERVAL {tf:UInt32} MINUTE)) AS time, "
        "argMin(bid, timestamp) AS open, "
        "max(bid) AS high, "
        "min(bid) AS low, "
        "argMax(bid, timestamp) AS close "
        f"FROM {TICKS_TABLE} "
        "WHERE symbol = {sym:String} "
        "GROUP BY time "
        "ORDER BY time DESC "
        "LIMIT {lim:UInt32}"
    )
    try:
        result = client.query(
            sql, parameters={"tf": minutes, "sym": symbol, "lim": limit}
        )
    except Exception as exc:  # noqa: BLE001 - best-effort read, never crash
        logger.warning("Could not read OHLC candles for %s: %s", symbol, exc)
        return []
    candles: list[dict] = []
    # Query returns newest-first; reverse for chronological order.
    for time_epoch, o, h, l, c in reversed(result.result_set):
        candles.append(
            {
                "time": int(time_epoch),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
            }
        )
    return candles


def _fetch_signals(client, limit: int) -> list[dict]:
    """
    Read the most recent ``limit`` rows from the v2 signals table.
    No legacy fallback - v2 is the only signals store.
    Returns ``[]`` when the table is missing/empty or the query fails.
    """
    sql = (
        "SELECT signal_id, symbol, direction, state, created_at, "
        "entry, stop_loss, take_profit, strategy, confidence_score, "
        "confidence_evidence, explanation, timeframe, market_regime, risk_reward_ratio "
        f"FROM {SIGNALS_V2_TABLE} "
        "ORDER BY created_at DESC "
        "LIMIT {lim:UInt32}"
    )
    try:
        result = client.query(sql, parameters={"lim": limit})
    except Exception as exc:  # noqa: BLE001 - best-effort read, never crash
        logger.warning("Could not read signals from %s: %s", SIGNALS_V2_TABLE, exc)
        return []
    signals: list[dict] = []
    for row in result.result_set:
        stamp = row[4].isoformat() if hasattr(row[4], "isoformat") else str(row[4])
        signals.append(
            {
                # Canonical names first: the console reads symbol/direction/time,
                # and the legacy pair/signal/timestamp keys are kept for the
                # older consumers that still ask for them.
                "symbol": row[1],
                "direction": row[2],
                "state": row[3],
                "time": stamp,
                "confidence": float(row[9]) if row[9] is not None else None,
                "signal_id": row[0],
                "timestamp": stamp,
                "pair": row[1],
                "signal": row[2],
                "entry": float(row[5]) if row[5] is not None else None,
                "stop_loss": float(row[6]) if row[6] is not None else None,
                "take_profit": float(row[7]) if row[7] is not None else None,
                "strategy": row[8] or "",
                "confidence_score": float(row[9]) if row[9] is not None else None,
                "confidence_evidence": row[10],
                "explanation": row[11] or "",
                "timeframe": row[12] or "",
                "market_regime": row[13] or "",
                "risk_reward_ratio": (float(row[14]) if row[14] is not None else None),
                "entry_zone_low": None,
                "entry_zone_high": None,
                "created_at": stamp,
            }
        )
    return signals


def _fetch_strategy_performance(client) -> list[dict]:
    """
    Count signals per individual strategy name. ``trading_signals_v2.strategy``
    is a comma-joined list, so the split happens here rather than in SQL.
    No legacy fallback - v2 is the only signals store.
    Returns ``[]`` when there are no signals or the query fails.
    """
    sql = (
        "SELECT strategy, symbol, direction "
        f"FROM {SIGNALS_V2_TABLE}"
    )
    try:
        result = client.query(sql)
    except Exception as exc:  # noqa: BLE001 - best-effort read, never crash
        logger.warning(
            "Could not read strategy performance from %s: %s", SIGNALS_V2_TABLE, exc
        )
        return []

    # ``strategy`` is a comma-joined list of every strategy that fired for a
    # signal, so grouping in SQL counts permutations instead of strategies.
    # Split first, then count the real names.
    counts: dict[str, dict] = {}
    for joined, symbol, direction in result.result_set:
        for name in str(joined or "").split(","):
            name = name.strip()
            if not name:
                continue
            bucket = counts.setdefault(
                name, {"strategy": name, "signals": 0, "symbols": set(), "buy": 0, "sell": 0}
            )
            bucket["signals"] += 1
            if symbol:
                bucket["symbols"].add(symbol)
            side = str(direction or "").upper()
            if side == "BUY":
                bucket["buy"] += 1
            elif side == "SELL":
                bucket["sell"] += 1

    strategies = [
        {
            "strategy": b["strategy"],
            "signals": b["signals"],
            "symbols": len(b["symbols"]),
            "buy": b["buy"],
            "sell": b["sell"],
        }
        for b in counts.values()
    ]
    strategies.sort(key=lambda s: (-s["signals"], s["strategy"]))
    return strategies


# Malaysian SNR analyzers that should be included in the SNR endpoint
SNR_ANALYZERS = frozenset({"snr", "breakout", "marriage", "engulfing", "flip", "qml", "confluence"})


def _signal_dict_to_v1(sig: dict) -> dict:
    """Convert a raw signal dict (from get_signals_v2) to v1 envelope format."""
    # Parse confidence_evidence JSON if it's a string
    evidence = sig.get("confidence_evidence", {})
    if isinstance(evidence, str):
        import json
        try:
            evidence = json.loads(evidence)
        except (json.JSONDecodeError, TypeError):
            evidence = {}

    # Determine the signal type from strategy
    strategy = (sig.get("strategy") or "").strip().lower()
    signal_type = _SIGNAL_TYPE_BY_STRATEGY.get(strategy, strategy or "price_breakout")

    # Build setup key for idempotency
    setup = f"{sig['symbol']}:{sig['direction']}:{strategy or 'unknown'}"

    # Parse created_at
    created_at_str = sig.get("created_at", "")
    try:
        from datetime import datetime
        if isinstance(created_at_str, str):
            created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        else:
            created_at = datetime.now(timezone.utc)
    except Exception:
        created_at = datetime.now(timezone.utc)

    # Convert to UTC and format with Z suffix
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    created_z = created_at.isoformat().replace("+00:00", "Z")
    unix_ts = int(created_at.timestamp())

    # Map state to v1 status
    state_val = sig.get("state", "CANDIDATE")
    try:
        state_enum = SignalState(state_val)
    except ValueError:
        state_enum = SignalState.CANDIDATE
    status = _STATUS_V1_BY_STATE.get(state_enum, "PENDING")

    # Instrument
    inst = instrument_for_symbol(sig["symbol"])
    precision = int(inst.get("precision", 5))

    # Execution defaults
    ex = execution_defaults(created_at)

    # Risk defaults
    rk = risk_defaults()

    # RR
    rr = sig.get("risk_reward_ratio") or compute_rr(
        sig.get("entry", 0), sig.get("stop_loss", 0), sig.get("take_profit", 0)
    )

    # Timeframe
    timeframe = (sig.get("timeframe") or "").strip() or "multi"

    # Source tags
    tags = list(dict.fromkeys(
        t for t in [sig.get("strategy"), sig.get("timeframe"), sig.get("market_regime")] if t
    ))

    return {
        "schemaVersion": "1.0",
        "id": sig["signal_id"],
        "idempotencyKey": f"{setup}:{timeframe}:{unix_ts}",
        "createdAt": created_z,
        "status": status,
        "source": {
            "platform": "fluxq_fx",
            "signalType": signal_type,
            "tags": tags,
        },
        "target": {
            "platform": "fluxq_fx",
            "account": "default",
            "clientOrderId": sig["signal_id"],
        },
        "instrument": {
            "coin": inst.get("coin"),
            "symbol": inst.get("symbol"),
            "exchange": inst.get("exchange"),
            "pricePrecision": precision,
            "quantityPrecision": 6 if inst.get("exchange") == "binance" else 2,
        },
        "bias": {
            "direction": sig["direction"],
            "side": sig["direction"],
            "confidence": sig.get("confidence_score", 0),
            "strength": sig.get("strength") or "NORMAL",
        },
        "execution": {
            "orderType": ex.get("orderType"),
            "limitPrice": sig.get("entry", 0),
            "estimatedEntryTime": created_z,
            "timeInForce": ex.get("timeInForce"),
            "expiresAt": str(ex.get("expiresAt")).replace("+00:00", "Z"),
            "postOnly": ex.get("postOnly"),
            "reduceOnly": False,
        },
        "risk": {
            "stopLoss": sig.get("stop_loss", 0),
            "takeProfit": sig.get("take_profit", 0),
            "riskRewardRatio": rr,
            "leverage": rk.get("leverage"),
            "positionSize": rk.get("positionSize"),
            "positionSizeType": rk.get("positionSizeUnit"),
            "maxSlippageBps": rk.get("maxSlippageBps"),
        },
        "validation": validation_for_signal(
            sig["direction"],
            sig.get("entry", 0),
            sig.get("stop_loss", 0),
            sig.get("take_profit", 0),
            rr,
        ),
    }


def _fetch_snr_signals(client, symbol: str | None, limit: int) -> list[dict]:
    """
    Fetch recent signals and filter for Malaysian SNR analyzers.
    Returns signals in v1 envelope format.
    """
    from forex.clickhouse.schema import get_signals_v2

    # Fetch more signals to filter down (SNR signals may be interspersed)
    raw_signals = get_signals_v2(client, symbol, limit * 5) if client else []

    # Filter for SNR analyzers via confidence_evidence.analyzer
    snr_signals = []
    for sig in raw_signals:
        evidence = sig.get("confidence_evidence", {})
        if isinstance(evidence, str):
            import json
            try:
                evidence = json.loads(evidence)
            except (json.JSONDecodeError, TypeError):
                evidence = {}

        analyzer = (evidence.get("analyzer") or "").lower()
        # Also check source_strategies for combined signals
        source_strategies = sig.get("source_strategies", [])
        if isinstance(source_strategies, str):
            import json
            try:
                source_strategies = json.loads(source_strategies)
            except (json.JSONDecodeError, TypeError):
                source_strategies = []

        is_snr = analyzer in SNR_ANALYZERS or any(s in SNR_ANALYZERS for s in source_strategies)
        if is_snr:
            snr_signals.append(sig)

    # Limit to requested count
    snr_signals = snr_signals[:limit]

    # Convert to v1 format
    return [_signal_dict_to_v1(s) for s in snr_signals]


def _sma(values: list[float], period: int) -> float | None:
    """Simple moving average of the last ``period`` values, or ``None``."""
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _trend(sma20: float | None, sma50: float | None) -> str:
    """Derive trend from the two SMAs; ``None`` inputs yield ``"flat"``."""
    if sma20 is None or sma50 is None:
        return "flat"
    if sma20 > sma50:
        return "up"
    if sma20 < sma50:
        return "down"
    return "flat"


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@api_view(["GET"])
@permission_classes([AllowAny])
def market_candles(request):
    """
    GET /api/market/candles/?symbol=EURUSD&timeframe=15m&limit=200

    Aggregated OHLC candles from the ticks table. Unknown symbol / no data /
    unreachable ClickHouse -> 200 with ``"candles": []`` (UI empty state).
    Invalid symbol or unsupported timeframe -> 400.
    """
    symbol = normalize_symbol(request.query_params.get("symbol", ""))
    if not is_valid_symbol(symbol):
        return Response({"error": "invalid symbol"}, status=400)

    timeframe = request.query_params.get("timeframe", "15m")
    if timeframe not in TIMEFRAME_MINUTES:
        return Response({"error": "unsupported timeframe"}, status=400)

    try:
        limit = int(request.query_params.get("limit", CANDLES_LIMIT_DEFAULT))
    except (TypeError, ValueError):
        limit = CANDLES_LIMIT_DEFAULT
    limit = max(CANDLES_LIMIT_MIN, min(limit, CANDLES_LIMIT_MAX))

    client = _safe_client()
    candles = _fetch_ohlc(client, symbol, TIMEFRAME_MINUTES[timeframe], limit) if client else []

    return Response(
        {"symbol": symbol, "timeframe": timeframe, "candles": candles},
        status=200,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def market_analyze(request, symbol: str):
    """
    GET /api/market/analyze/<symbol>/

    Computes SMA20/SMA50 over the last ~200 15m buckets and a trend label.
    No data / unreachable ClickHouse -> 200 with nulls and ``"flat"`` trend.
    Invalid symbol -> 400.
    """
    sym = normalize_symbol(symbol)
    if not is_valid_symbol(sym):
        return Response({"error": "invalid symbol"}, status=400)

    client = _safe_client()
    bars = (
        _fetch_ohlc(client, sym, TIMEFRAME_MINUTES["15m"], ANALYZE_BUCKETS)
        if client
        else []
    )
    closes = [float(b["close"]) for b in bars]
    sma20 = _sma(closes, 20)
    sma50 = _sma(closes, 50)
    last_close = closes[-1] if closes else None

    return Response(
        {
            "symbol": sym,
            "last_close": last_close,
            "sma20": sma20,
            "sma50": sma50,
            "trend": _trend(sma20, sma50),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
        status=200,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def signals_live(request):
    """
    GET /api/signals/live/

    Most recent signals (default 50). Missing/empty table -> ``{"signals": []}``.
    """
    client = _safe_client()
    signals = _fetch_signals(client, SIGNALS_LIVE_LIMIT) if client else []
    return Response({"signals": signals}, status=200)


@api_view(["GET"])
@permission_classes([AllowAny])
def signals_history(request):
    """
    GET /api/signals/history/?limit=50

    Most recent ``limit`` signals (clamped 1..1000). Missing/empty table ->
    ``{"signals": []}``.
    """
    try:
        limit = int(request.query_params.get("limit", SIGNALS_HISTORY_DEFAULT))
    except (TypeError, ValueError):
        limit = SIGNALS_HISTORY_DEFAULT
    limit = max(1, min(limit, SIGNALS_HISTORY_MAX))

    client = _safe_client()
    signals = _fetch_signals(client, limit) if client else []
    return Response({"signals": signals}, status=200)


@api_view(["GET"])
@permission_classes([AllowAny])
def strategies_performance(request):
    """
    GET /api/strategies/performance/

    Per-strategy signal counts with honest wins/losses (0 - the signals table
    has no outcome column). No signals -> ``{"strategies": []}``.
    """
    client = _safe_client()
    strategies = _fetch_strategy_performance(client) if client else []
    return Response({"strategies": strategies}, status=200)


@api_view(["GET"])
@permission_classes([AllowAny])
def symbols_config(request):
    """
    GET /api/symbols/

    Returns the provider-independent trading symbol list and asset metadata
    consumed by the dashboard (symbol selector, asset cards). Both values are
    resolved from ``TRADING_SYMBOLS`` / ``TRADING_ASSETS`` (with
    ``CTRADER_SYMBOLS`` / legacy ``PEPPERSTONE_SYMBOLS`` fallback) and cached per-process.

    Contract: ``{"symbols": ["EURUSD", ...], "assets": [<TRADING_ASSETS>]}``.
    """
    cfg = _load_trading_config()
    return Response(
        {"symbols": cfg["symbols"], "assets": cfg["assets"]},
        status=200,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def realtime_test(request):
    """
    GET /api/realtime/test/

    Debug endpoint: broadcasts a ``ping`` event with ``{"message": "test"}`` on
    the ``fluxq-market`` channel and reports whether Pusher accepted it. Used to
    prove the Pusher credentials + auth signature are wired correctly. Returns
    ``{"sent": true|false}`` (never raises on broadcast failure).
    """
    sent = broadcast_event("fluxq-market", "ping", {"message": "test"})
    return Response(
        {
            "sent": sent,
            "hint": "subscribe to channel 'fluxq-market', events 'tick'",
        },
        status=200,
    )


# ---------------------------------------------------------------------------
# Chart drawings (TradingView-style annotations, persisted per symbol)
# ---------------------------------------------------------------------------
# ponytail: global per-symbol drawings (no user scoping) - this deployment is
# single-tenant; add a FK to the user when multi-user workspaces are needed.

_DRAWING_KINDS = {ChartDrawing.KIND_TREND, ChartDrawing.KIND_RECT}
_MAX_SHAPES_PER_SYMBOL = 500


def _shape_from_payload(raw: dict) -> dict | None:
    """Validate one shape dict; return a clean field dict or ``None``."""
    try:
        kind = str(raw.get("kind", ""))
        if kind not in _DRAWING_KINDS:
            return None
        coords = [float(raw[k]) for k in ("t1", "p1", "t2", "p2")]
        if any(c != c or c in (float("inf"), float("-inf")) for c in coords):
            return None
    except (TypeError, ValueError):
        return None
    return {"kind": kind, "t1": coords[0], "p1": coords[1], "t2": coords[2], "p2": coords[3]}


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def chart_drawings(request):
    """
    GET  /api/chart-drawings/?symbol=EURUSD  -> {"drawings": [<shape>...]}
    POST /api/chart-drawings/                body: {"symbol": "...", "shapes": [...]}

    Replace-all semantics: a POST stores exactly the submitted shape list for
    the symbol (clearing = POST an empty list). Invalid shapes are dropped;
    if none survive, the symbol's stored set is cleared (the client is the
    source of truth). Malformed requests -> 400.
    """
    symbol = normalize_symbol(request.data.get("symbol", "") if request.method == "POST"
                              else request.query_params.get("symbol", ""))
    if not is_valid_symbol(symbol):
        return Response({"error": "invalid symbol"}, status=400)

    if request.method == "GET":
        rows = ChartDrawing.objects.filter(symbol=symbol)
        return Response(
            {"symbol": symbol,
             "drawings": [
                 {"kind": r.kind, "t1": r.t1, "p1": r.p1, "t2": r.t2, "p2": r.p2}
                 for r in rows
             ]},
            status=200,
        )

    raw_shapes = request.data.get("shapes")
    if not isinstance(raw_shapes, list) or len(raw_shapes) > _MAX_SHAPES_PER_SYMBOL:
        return Response({"error": "shapes must be a list (max %d)" % _MAX_SHAPES_PER_SYMBOL}, status=400)

    cleaned = [s for s in (_shape_from_payload(r) for r in raw_shapes
                           if isinstance(r, dict)) if s is not None]
    ChartDrawing.objects.filter(symbol=symbol).delete()
    ChartDrawing.objects.bulk_create(
        [ChartDrawing(symbol=symbol, **s) for s in cleaned]
    )
    return Response({"symbol": symbol, "saved": len(cleaned)}, status=200)


# ---------------------------------------------------------------------------
# Phase 5: Enhanced endpoints for the new candle engine + signal engine
# ---------------------------------------------------------------------------

# Timeframe label → seconds (for the new candles table which stores tf as uint32)
_TIMEFRAME_SECONDS: dict[str, int] = {
    "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400,
}


@api_view(["GET"])
@permission_classes([AllowAny])
def market_candles_v2(request):
    """
    GET /api/market/candles-v2/?symbol=EURUSD&timeframe=15m&limit=200

    Only 1-minute candles are stored in ClickHouse.  Higher timeframes
    are aggregated on-the-fly from 1m candles.
    """
    symbol = normalize_symbol(request.query_params.get("symbol", ""))
    if not is_valid_symbol(symbol):
        return Response({"error": "invalid symbol"}, status=400)

    timeframe = request.query_params.get("timeframe", "15m")
    if timeframe not in _TIMEFRAME_SECONDS:
        return Response({"error": "unsupported timeframe"}, status=400)

    try:
        limit = int(request.query_params.get("limit", CANDLES_LIMIT_DEFAULT))
    except (TypeError, ValueError):
        limit = CANDLES_LIMIT_DEFAULT
    limit = max(CANDLES_LIMIT_MIN, min(limit, CANDLES_LIMIT_MAX))

    client = _safe_client()
    raw = get_candles_from_ch(client, symbol, _TIMEFRAME_SECONDS[timeframe], limit) if client else []
    candles = [
        {"time": int(c["open_time"].timestamp()), "open": c["open"],
         "high": c["high"], "low": c["low"], "close": c["close"],
         "volume": c.get("volume_ticks", 0)}
        for c in raw
    ]

    return Response(
        {"symbol": symbol, "timeframe": timeframe, "candles": candles},
        status=200,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def signals_live_v2(request):
    """
    GET /api/signals/live-v2/?symbol=EURUSD&limit=20

    Reads confirmed signals from the ``trading_signals_v2`` table.
    No legacy fallback.
    """
    symbol = request.query_params.get("symbol", "")
    symbol = normalize_symbol(symbol) if symbol else None

    try:
        limit = int(request.query_params.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 100))

    client = _safe_client()
    signals = []
    if client:
        from forex.clickhouse.schema import get_signals_v2
        signals = get_signals_v2(client, symbol, limit)

    return Response({"signals": signals}, status=200)


# ---------------------------------------------------------------------------
# Strategy detail - precise, engine-derived "how it works" steps.
# ---------------------------------------------------------------------------
# Every step below is a faithful, condensed rendering of the real logic in
# ``forex/analysis/signal_engine.py`` and the strategy adapters. Nothing here
# is fabricated: thresholds, offsets, gate names and evaluation order mirror
# the engine so the console shows the *actual* decision path, not a paraphrase.
# Dynamic live counts come from ClickHouse (trading_signals_v2) via
# ``_fetch_strategy_performance`` so "how it works" stays grounded in what's
# actually firing live.

_STRATEGY_SPECS: dict[str, dict] = {
    "malysian": {
        "name": "Malaysian SNR",
        "description": (
            "Top-down support/resistance (SNR) strategy across 4H (decision) and "
            "15M (verification). Detects fresh SNRs, validates rejection at N+3, "
            "checks book step-2 (MISS), then requires a 15M engulfing + breakout "
            "and a retest before entering. Storyline (weekly vs daily) and session "
            "gates run before any draft is scored."
        ),
        "analyzers": ["snr", "breakout", "marriage", "engulfing", "flip", "qml", "confluence"],
        "min_confidence": 60.0,
        "min_rr": 1.5,
        "max_rr": 3.0,
        "preconditions": [
            "4H candles available (≥8 bars) and 15M candles available (≥8 bars)",
            "HTF bias computed (4H EMA50 over last 50 closes)",
            "Storyline gate allows the setup side (weekly vs daily)",
            "Entry time inside a home trading session",
        ],
        "confirmations": [
            "Tradable SNR trendline (fresh support or resistance)",
            "15M engulfing candle touching the HTF line within the rejection window",
            "15M breakout close beyond the zone",
            "15M retest wick into the zone + close back beyond",
        ],
        "invalidations": [
            "Body-first touch of the level (rule 2)",
            "Rule-3 failure: candle after rejection closes beyond the level",
            "Not MISS-fresh (book validation dropped)",
            "Stale setup: 15M open time beyond SNR_STALE_BARS",
        ],
        "steps": [
            {
                "id": "snr-1",
                "title": "Compute HTF bias",
                "condition": "4H EMA50 over last 50 closes",
                "threshold": "pct=(close−EMA50)/EMA50 > +0.002 → BUY; < −0.002 → SELL; else neutral",
                "note": "Sets the directional filter for every downstream draft.",
            },
            {
                "id": "snr-2",
                "title": "Detect tradable SNR trendlines",
                "condition": "Scan last SNR_LEVEL_SCAN candles backward for support/resistance anchors",
                "threshold": "Resistance: bullish close then bearish close off the same level; support is the mirror. GAP SNRs never connect to trendlines.",
                "note": "Only FRESH (untouched since formation) levels are tradable.",
            },
            {
                "id": "snr-3",
                "title": "Storyline gate",
                "condition": "weekly vs daily storyline alignment",
                "threshold": "Blocks setups that flip against the change-of-storyline",
                "note": "A change-of-storyline setup is rejected before scoring.",
            },
            {
                "id": "snr-4",
                "title": "Session gate",
                "condition": "entry_time inside home trading session",
                "threshold": "London+NewYork default; Tokyo+Sydney for AUDJPY",
                "note": "Outside-session drafts are dropped (session_dropped).",
            },
            {
                "id": "snr-5",
                "title": "Book validation (Step 2 of the book)",
                "condition": "validation at index + SNR_BOOK_VALIDATION_OFFSET (c+2)",
                "threshold": "BUY: low≤price and close>price; SELL: high≥price and close<price - strict, no tolerance. Must be MISS-fresh.",
                "note": "_snr_book_gate hard-filters: validation_dropped / body_first_dropped / rule3_dropped.",
            },
            {
                "id": "snr-6",
                "title": "Build per-analyzer drafts",
                "condition": "Run all enabled Malaysian analyzers on (4H, 15M)",
                "threshold": "snr_book, snr_engine (15M confirmation), engulfing (H4 gap), marriage (2 SNR levels), breakout, flip (RBS), qml (H&S peak), confluence (2-3 points)",
                "note": "Each draft carries entry / stop / take-profit / confidence / evidence.",
            },
            {
                "id": "snr-7",
                "title": "Apply strength & risk:reward",
                "condition": "strength=(confidence−BASE)/50 clamped 0-1",
                "threshold": "RR per analyzer bucket {snr:PULLBACK, engulfing:REVERSAL, marriage:TREND_CONTINUATION, breakout/flip/confluence:BREAKOUT, qml:REVERSAL}, clamped [SNR_MIN_RR, SNR_MAX_RR] = [1.5, 3.0], capped by nearest structural swing",
                "note": "TP = entry ± risk×RR; reachability P≈risk/(risk+reward) must exceed 0.3 else reward is reduced.",
            },
            {
                "id": "snr-8",
                "title": "Polish + confluence gate",
                "condition": "apply_min_confidence=False for SNR (noise_floor only)",
                "threshold": "DROP→polish_dropped; HOLD→quality-gate/contradiction waiting; PASS→confluence_gate score_signal must meet confluence_required",
                "note": "Confluence gate can drop (confluence_dropped) or pass (confluence_passed).",
            },
            {
                "id": "snr-9",
                "title": "Finalize entry / SL / TP",
                "condition": "Entry = next bar open after retest",
                "threshold": "SL = structural swing floored to SNR_MIN_STOP_PIPS; TP = next fresh SNR level beyond entry",
                "note": "One entry per (direction, round(entry_time)); superseded fingerprints are retired.",
            },
        ],
    },
    "Moving_averages": {
        "name": "Moving Averages (MTF)",
        "description": (
            "Multi-timeframe trend alignment. Checks market alignment with score "
            "across timeframes; if direction is HOLD/None there is no signal. Entry "
            "is the last 1H close with a fixed 0.3% stop and 0.6% take-profit (2:1 "
            "R:R). Polish runs with apply_min_confidence=True so only strong setups "
            "pass."
        ),
        "analyzers": ["moving_averages"],
        "min_confidence": 60.0,
        "min_rr": 2.0,
        "max_rr": 2.0,
        "preconditions": [
            "1H candles available for multi-timeframe alignment",
            "check_market_alignment_with_score returns a non-HOLD direction",
        ],
        "confirmations": [
            "TF bias map agrees on BUY or SELL",
            "Polish passes apply_min_confidence=True",
        ],
        "invalidations": [
            "Alignment returns HOLD or None → no signal",
            "Polish drops the setup below min_confidence",
        ],
        "steps": [
            {
                "id": "mtf-1",
                "title": "Multi-timeframe market alignment",
                "condition": "check_market_alignment_with_score(symbol, candles)",
                "threshold": "direction ∈ {BUY, SELL}; HOLD or None yields no signal",
                "note": "_analyze_mtf gates everything on a confirmed MTF direction.",
            },
            {
                "id": "mtf-2",
                "title": "Set entry / SL / TP",
                "condition": "Entry = last 1H close",
                "threshold": "SL = entry ±0.3% (sl_pip = entry×0.003); TP = entry ±0.6% → fixed 2:1 R:R",
                "note": "Mirrored for SELL (sl above, tp below).",
            },
            {
                "id": "mtf-3",
                "title": "Polish (strict)",
                "condition": "apply_min_confidence=True",
                "threshold": "DROP → no signal; HOLD → quality-gate waiting; PASS → dedup via find_active_setup",
                "note": "Stricter than Malaysian; weak setups never reach CONFIRMED.",
            },
            {
                "id": "mtf-4",
                "title": "Contradiction gate",
                "condition": "WAIT setups re-checked against fresh state",
                "threshold": "TRADE → CONFIRMED; INVALIDATE → INVALIDATED; WAIT stays held",
                "note": "_re_evaluate_waiting runs on every close.",
            },
        ],
    },
    "order_block": {
        "name": "Order Block",
        "description": (
            "Reads active order blocks from context (VALID / PARTIALLY_MITIGATED "
            "with quality_score). Direction comes from the latest active OB. Two "
            "branches: counter-trend fade when price extends beyond the zone with a "
            "rejection candle, and continuation when price recently touched the zone "
            "with bullish/bearish confirmation (displacement, wick, or MSS)."
        ),
        "analyzers": ["order_block"],
        "min_confidence": 22.0,
        "min_rr": 1.0,
        "max_rr": 3.0,
        "preconditions": [
            "context.order_blocks populated for the symbol/timeframe",
            "At least one active OB (VALID or PARTIALLY_MITIGATED)",
        ],
        "confirmations": [
            "Latest active OB direction (BULLISH_OB / BEARISH_OB)",
            "Continuation: recent zone touch + bullish/bearish confirmation",
            "Fade: price beyond zone + rejection candle",
        ],
        "invalidations": [
            "No active OB → inactive",
            "OB state MITIGATED / INVALIDATED / EXPIRED",
        ],
        "steps": [
            {
                "id": "ob-1",
                "title": "Load active order blocks",
                "condition": "context.order_blocks for symbol",
                "threshold": "Keep only VALID / PARTIALLY_MITIGATED; reset missing TFs to prevent zone leakage",
                "note": "One engine per timeframe shared across symbols.",
            },
            {
                "id": "ob-2",
                "title": "Pick latest active OB",
                "condition": "Read direction, quality_score, high / low",
                "threshold": "Direction = latest active OB; nearby if price inside zone; confidence = quality_score",
                "note": "candidate_setup carries entry_zone_low / entry_zone_high.",
            },
            {
                "id": "ob-3",
                "title": "Branch: continuation vs fade",
                "condition": "Check recent zone touch + confirmation OR price beyond zone + rejection candle",
                "threshold": "Confirmation = displacement (range ≥ avg×1.2 closed in direction) OR wick beyond OB close back beyond OR MSS_BULLISH/BEARISH",
                "note": "Continuation is trend-following; fade is counter-trend (capped at ~35 confidence, RISKY).",
            },
            {
                "id": "ob-4",
                "title": "Set entry / SL / TP",
                "condition": "Continuation: entry = mid OB zone; SL = zone opposite; TP = max swing 60 / min swing 60 vs OB ±1.5×zone",
                "threshold": "Fade: SL = swing 30 high/low ±zone×0.1; TP = just beyond OB high/low +zone×0.08",
                "note": "_ob_continuation_signal vs _ob_fade_signal.",
            },
        ],
    },
    "fvg": {
        "name": "Fair Value Gap",
        "description": (
            "Reads active FVGs from context (direction, status, lower/upper_boundary, "
            "filled_percentage). The latest FVG sets the bias; price inside the gap "
            "means in-FVG. Confidence scales with how unfilled the gap is."
        ),
        "analyzers": ["fvg"],
        "min_confidence": 40.0,
        "min_rr": 1.5,
        "max_rr": 2.5,
        "preconditions": [
            "context.fvgs populated for the symbol/timeframe",
            "At least one active (unfilled) FVG",
        ],
        "confirmations": [
            "Latest FVG direction",
            "Price inside the FVG boundaries (in_fvg)",
        ],
        "invalidations": [
            "FVG filled (filled_percentage → 100)",
            "No active FVG → inactive",
        ],
        "steps": [
            {
                "id": "fvg-1",
                "title": "Load active FVGs",
                "condition": "context.fvgs for symbol",
                "threshold": "Read direction, status, lower_boundary / upper_boundary, filled_percentage",
                "note": "Latest FVG wins.",
            },
            {
                "id": "fvg-2",
                "title": "Test in-FVG",
                "condition": "price inside lower..upper boundary",
                "threshold": "in_fvg = True → bias = FVG direction",
                "note": "Outside the gap → no trade.",
            },
            {
                "id": "fvg-3",
                "title": "Score confidence",
                "condition": "confidence = (1 − filled_percentage) × 100",
                "threshold": "Fresher (less filled) gaps score higher",
                "note": "Entry zone = FVG boundaries.",
            },
        ],
    },
    "liquidity": {
        "name": "Liquidity Sweep",
        "description": (
            "Reads liquidity sweeps from context (pool_type, price, state SWEPT). "
            "LOW-side pools flip to BULLISH bias; HIGH-side pools flip to BEARISH. "
            "Nominal confidence 50 - a sweep alone is a setup hint, not a full plan."
        ),
        "analyzers": ["liquidity"],
        "min_confidence": 50.0,
        "min_rr": 1.0,
        "max_rr": 2.0,
        "preconditions": [
            "context.liquidity_sweeps populated",
            "At least one sweep in state SWEPT",
        ],
        "confirmations": [
            "LOW pool (EQUAL_LOW, SWING_LOW, PDL, PWL, SESSION_LOW, RANGE_LOW) → BULLISH",
            "HIGH pool (EQUAL_HIGH, SWING_HIGH, PDH, PWH, SESSION_HIGH, RANGE_HIGH) → BEARISH",
        ],
        "invalidations": [
            "Sweep state not SWEPT",
            "No liquidity pool context → inactive",
        ],
        "steps": [
            {
                "id": "liq-1",
                "title": "Load liquidity sweeps",
                "condition": "context.liquidity_sweeps for symbol",
                "threshold": "Read pool_type, price, state",
                "note": "Only SWEPT pools are actionable.",
            },
            {
                "id": "liq-2",
                "title": "Map pool to direction",
                "condition": "LOW pools → BULLISH; HIGH pools → BEARISH",
                "threshold": "Nominal confidence 50",
                "note": "Confirmation still required from price action before entry.",
            },
        ],
    },
    "structure": {
        "name": "Market Structure",
        "description": (
            "Reads market structure / trend context (bull/bear/sideways) via "
            "_bias_to_direction. Optional volatility-regime confirmation. An opposite "
            "bias in multi-timeframe context (CHoCH) invalidates the setup."
        ),
        "analyzers": ["structure"],
        "min_confidence": 40.0,
        "min_rr": 1.5,
        "max_rr": 2.5,
        "preconditions": [
            "context.structure_state or market_structure / trend available",
        ],
        "confirmations": [
            "trend_strength × 100 = confidence",
            "volatility_regime confirmation (optional)",
        ],
        "invalidations": [
            "Opposite bias in multi_timeframe_context (CHoCH)",
            "Sideways/neutral trend",
        ],
        "steps": [
            {
                "id": "str-1",
                "title": "Read trend context",
                "condition": "context.structure_state / market_structure / trend",
                "threshold": "_bias_to_direction: bull/buy → BULLISH; bear/sell → BEARISH",
                "note": "Sideways → no direction.",
            },
            {
                "id": "str-2",
                "title": "Confirm with volatility regime",
                "condition": "Optional volatility_regime check",
                "threshold": "Regime must not contradict the bias",
                "note": "Confidence = trend_strength × 100.",
            },
            {
                "id": "str-3",
                "title": "Invalidation (CHoCH)",
                "condition": "Opposite bias in multi-timeframe context",
                "threshold": "Change of character invalidates the setup",
                "note": "Invalidations only applied when for_signals=True via contradiction engine.",
            },
        ],
    },
}

# ICT leaf adapters share a generic engine path; describe their real adapter contract.
_ICT_SPECS_COMMON = {
    "preconditions": [
        "context (structure/liquidity/OB/FVG/POC) populated for the symbol/timeframe",
        "Price = last close; avg_range = 14-candle average; ATR fallback = price×0.001",
    ],
    "confirmations": [
        "ict_is_actionable() returns True for the record",
        "ict_direction_of() ∈ {BULLISH, BEARISH} (NEUTRAL is skipped)",
    ],
    "invalidations": [
        "Record not actionable → skipped",
        "Direction NEUTRAL → no signal",
        "Engine exceptions are swallowed (debug log only)",
    ],
    "steps": [
        {
            "id": "ict-1",
            "title": "Load ICT records",
            "condition": "strategy._records(symbol, engine) for the mode's timeframe",
            "threshold": "One record per detected ICT setup",
            "note": "Candles fetched from cache at tf_seconds for the symbol.",
        },
        {
            "id": "ict-2",
            "title": "Filter actionable",
            "condition": "ict_is_actionable(record)",
            "threshold": "Non-actionable records are skipped",
            "note": "Generic adapter for every ict_* strategy.",
        },
        {
            "id": "ict-3",
            "title": "Direction + levels",
            "condition": "ict_direction_of(record)",
            "threshold": "entry/sl from record levels/stop; else zone mid ±band×0.5; else price±ATR×1.5",
            "note": "TP from record target; else entry±risk×2.",
        },
        {
            "id": "ict-4",
            "title": "Score + emit",
            "condition": "confidence = ict_confidence_of(record)",
            "threshold": "signal_id = f\"{symbol}-{mode}-{epoch}\"; evidence carries combo + payload",
            "note": "Direct signal (no lifecycle); failures swallowed at debug level.",
        },
    ],
}

_ICT_NAMES = [
    "ict_breaker_reversal", "ict_fvg_entry", "ict_mitigation",
    "ict_order_block_retest", "ict_premium_discount", "ict_premium_discount_entry",
]


def _live_counts(client) -> dict[str, dict]:
    """Best-effort live counts per strategy name from trading_signals_v2."""
    counts: dict[str, dict] = {}
    if not client:
        return counts
    try:
        rows = client.query(
            f"SELECT strategy, symbol, direction FROM {SIGNALS_V2_TABLE}"
        ).result_set
    except Exception:  # noqa: BLE001 - degrade to empty
        return counts
    for joined, symbol, direction in rows:
        for name in str(joined or "").split(","):
            name = name.strip()
            if not name:
                continue
            b = counts.setdefault(name, {"signals": 0, "buy": 0, "sell": 0})
            b["signals"] += 1
            side = str(direction or "").upper()
            if side == "BUY":
                b["buy"] += 1
            elif side == "SELL":
                b["sell"] += 1
    return counts


def _spec_for(name: str) -> dict:
    """Return the step spec for a strategy name.

    Detailed specs live in ``_STRATEGY_SPECS``; every other registered strategy
    (e.g. ``smc``, any ICT variant) gets a generic engine-adapter spec so the
    console never 404s on a live strategy name.
    """
    key = name.strip().lower()
    if key in _STRATEGY_SPECS:
        return _STRATEGY_SPECS[key]
    # Generic ICT / engine adapter for any other registered strategy name.
    return {
        "name": name,
        "description": (
            "Engine adapter for the %s strategy. Evaluates its records per "
            "timeframe, filters actionable setups, reads direction/levels from "
            "each record, and emits a direct signal with combo + payload evidence."
        ) % name,
        "analyzers": [name],
        "min_confidence": 40.0,
        "min_rr": 1.0,
        "max_rr": 2.0,
    } | _ICT_SPECS_COMMON


@api_view(["GET"])
@permission_classes([AllowAny])
def strategies_detail(request):
    """
    GET /api/strategies/detail/?strategy=<name>/

    Returns the precise, engine-derived "how this strategy works" steps for one
    strategy, merged with live signal counts from ClickHouse.

    Contract:
      {"name","description","analyzers","min_confidence","min_rr","max_rr",
       "preconditions","confirmations","invalidations","steps":[...],
       "live":{"signals","buy","sell"}}
    """
    name = request.query_params.get("strategy", "")
    if not name:
        return Response({"error": "strategy query param required"}, status=400)

    spec = _spec_for(name)

    client = _safe_client()
    live = _live_counts(client).get(name, {"signals": 0, "buy": 0, "sell": 0})

    return Response({"live": live, **spec}, status=200)


@api_view(["GET"])
@permission_classes([AllowAny])
def signals_snr(request):
    """
    GET /api/v1/signals/snr/?symbol=EURUSD&limit=20&live=true

    Returns Malaysian SNR strategy signals (snr, breakout, marriage,
    engulfing, flip, qml, confluence) in v1 envelope format.

    Query params:
        symbol: optional filter by symbol
        limit: max signals to return (1..100, default 20)
        live: if "true", return only active in-memory signals from
              SignalLifecycleManager (states: CONFIRMED, WAITING, TRIGGERED),
              ordered newest first, deduped by setup_key. If "false" or omitted,
              fall back to ClickHouse history.
    """
    symbol = request.query_params.get("symbol", "")
    symbol = normalize_symbol(symbol) if symbol else None

    try:
        limit = int(request.query_params.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 100))

    live = request.query_params.get("live", "").lower() == "true"

    if live:
        # Fetch from in-memory SignalLifecycleManager
        lifecycle = get_global_lifecycle()
        if lifecycle:
            live_states = {SignalState.CONFIRMED, SignalState.WAITING, SignalState.TRIGGERED}
            best_by_key = {}
            for sig in lifecycle.get_active(symbol):
                if sig.state not in live_states:
                    continue
                evidence = sig.confidence_evidence or {}
                analyzer = (evidence.get("analyzer") or "").lower()
                source_strategies = sig.source_strategies or []
                is_snr = analyzer in SNR_ANALYZERS or any(s in SNR_ANALYZERS for s in source_strategies)
                if not is_snr:
                    continue
                setup_key = SignalLifecycleManager.setup_key(sig.symbol, sig.direction, sig.strategy)
                current = best_by_key.get(setup_key)
                if (
                    current is None
                    or sig.confidence_score > current.confidence_score
                    or (
                        sig.confidence_score == current.confidence_score
                        and sig.created_at > current.created_at
                    )
                ):
                    best_by_key[setup_key] = sig
            active_signals = sorted(
                best_by_key.values(),
                key=lambda s: s.created_at,
                reverse=True,
            )[:limit]
            return Response(
                {"signals": [sig.to_dict_v1() for sig in active_signals]},
                status=200,
            )

    # Fallback to ClickHouse history
    client = _safe_client()
    signals = _fetch_snr_signals(client, symbol, limit) if client else []

    return Response({"signals": signals}, status=200)

@api_view(["GET"])
@permission_classes([AllowAny])
def autotrade_status(request):
    from forex.trading.autotrade import AutoTradeConfig
    from forex.models import AutoTradeDecision

    cfg = AutoTradeConfig.from_env()
    recent = list(AutoTradeDecision.objects.order_by("-created_at")[:10].values(
        "id", "created_at", "symbol", "side", "strategy", "status", "reason", "volume", "price"
    ))
    counts = {}
    for row in AutoTradeDecision.objects.values_list("status", flat=True):
        counts[row] = counts.get(row, 0) + 1
    return Response({
        "enabled": cfg.enabled,
        "dry_run": cfg.dry_run,
        "poll_seconds": cfg.poll_seconds,
        "symbol_allowlist": sorted(cfg.symbol_allowlist),
        "max_open_positions": cfg.max_open_positions,
        "max_daily_loss_usd": cfg.max_daily_loss_usd,
        "max_spread_pips": cfg.max_spread_pips,
        "volume_units": cfg.volume_units,
        "counts": counts,
        "recent": recent,
    }, status=200)


@api_view(["POST"])
@permission_classes([AllowAny])
def autotrade_run_once(request):
    from forex.trading.autotrade import run_once

    limit = request.data.get("limit", 20) if isinstance(request.data, dict) else 20
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    results = run_once(limit=limit)
    return Response({"evaluated": len(results), "results": results}, status=200)
