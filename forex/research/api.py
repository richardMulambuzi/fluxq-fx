from __future__ import annotations

import csv
import io
import json

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from forex.clickhouse.connection import get_clickhouse_client
from forex.models import AutoTradeDecision, BacktestResult, TradeFill
from forex.research.metrics import compute_metrics, fixed_fractional_size, kelly_fraction, report_to_csv
from forex.ctrader.pnl import net_pnl as _net_pnl
from forex.common import normalize_symbol


def _safe_client():
    try:
        client = get_clickhouse_client()
        client.ping()
        return client
    except Exception:
        return None


def _pnls_from_backtests(limit: int, symbol: str | None):
    qs = BacktestResult.objects.all().order_by("-created_at")
    if symbol:
        qs = qs.filter(symbol=symbol)
    rows = list(qs[:limit])
    pnls = []
    trades = []
    for r in rows:
        for t in (r.trades or []):
            if isinstance(t, dict):
                pnl = t.get("pnl", t.get("net_pnl", t.get("profit", t.get("result"))))
                if pnl is None:
                    continue
                try:
                    val = float(pnl)
                except (TypeError, ValueError):
                    continue
                pnls.append(val)
                trades.append({
                    "source": "backtest",
                    "symbol": r.symbol,
                    "strategy": t.get("strategy", t.get("name", "")),
                    "side": t.get("side", t.get("direction", "")),
                    "pnl": val,
                    "opened_at": t.get("opened_at", t.get("entry_time", t.get("time", ""))),
                    "closed_at": t.get("closed_at", t.get("exit_time", "")),
                })
        if not r.trades and r.total_pnl is not None:
            try:
                pnls.append(float(r.total_pnl))
                trades.append({"source": "backtest_summary", "symbol": r.symbol, "strategy": r.best_strategy, "side": "", "pnl": float(r.total_pnl), "opened_at": str(r.created_at), "closed_at": str(r.created_at)})
            except (TypeError, ValueError):
                pass
    return pnls, trades, rows


def _pnls_from_autotrade(limit: int, symbol: str | None):
    qs = AutoTradeDecision.objects.all().order_by("-created_at")
    if symbol:
        qs = qs.filter(symbol=symbol)
    rows = list(qs[:limit])
    pnls = []
    trades = []
    for r in rows:
        payload = r.payload if isinstance(r.payload, dict) else {}
        pnl = payload.get("pnl")
        gross = payload.get("gross_pnl")
        if pnl is None and gross is None:
            continue
        try:
            if gross is not None:
                val = _net_pnl(gross, payload.get("commission", 0), payload.get("swap", 0), payload.get("spread_cost", 0))
            else:
                val = float(pnl)
        except (TypeError, ValueError):
            continue
        pnls.append(val)
        trades.append({"source": "autotrade", "symbol": r.symbol, "strategy": r.strategy, "side": r.side, "pnl": val, "opened_at": str(r.created_at), "closed_at": ""})
    return pnls, trades, rows


def _signal_rows(limit: int, symbol: str | None):
    client = _safe_client()
    signals = []
    if client:
        try:
            from forex.clickhouse.schema import get_signals_v2
            signals = get_signals_v2(client, symbol, limit)
        except Exception:
            signals = []
    return signals


@csrf_exempt
@require_http_methods(["GET"])
def research_performance(request):
    source = (request.GET.get("source") or "backtests").strip().lower()
    symbol = request.GET.get("symbol")
    symbol = normalize_symbol(symbol) if symbol else None
    try:
        limit = int(request.GET.get("limit", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 5000))
    try:
        starting_equity = float(request.GET.get("starting_equity", 10000))
    except (TypeError, ValueError):
        starting_equity = 10000.0

    note = ""
    trades = []
    pnls = []
    if source == "autotrade":
        pnls, trades, _ = _pnls_from_autotrade(limit, symbol)
        note = "PnL from autotrade decisions with recorded outcome. No outcomes yet means no equity curve."
    elif source == "signals":
        signals = _signal_rows(limit, symbol)
        for s in signals:
            rr = s.get("risk_reward_ratio")
            side = (s.get("direction") or s.get("side") or "").upper()
            if rr is None:
                continue
            try:
                rr = float(rr)
            except (TypeError, ValueError):
                continue
            proxy = rr if side == "BUY" else rr
            pnls.append(proxy)
            trades.append({"source": "signal_rr_proxy", "symbol": s.get("symbol"), "strategy": s.get("strategy"), "side": side, "pnl": proxy, "opened_at": s.get("created_at", ""), "closed_at": ""})
        note = "Proxy series from signal risk/reward ratio (not realized PnL). Use backtests/autotrade outcomes for real performance."
    else:
        source = "backtests"
        pnls, trades, _ = _pnls_from_backtests(limit, symbol)
        note = "Realized PnL from stored backtest trades when available."

    report = compute_metrics(pnls, starting_equity=starting_equity)
    report["source"] = source
    report["symbol"] = symbol or ""
    report["source_note"] = note
    report["trade_rows"] = trades[:500]

    fmt = (request.GET.get("format") or "json").lower()
    if fmt == "csv":
        resp = HttpResponse(report_to_csv(report), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="fluxq-performance-{source}.csv"'
        return resp
    return JsonResponse(report, status=200)


@csrf_exempt
@require_http_methods(["GET"])
def research_export(request):
    kind = (request.GET.get("kind") or "signals").strip().lower()
    fmt = (request.GET.get("format") or "json").strip().lower()
    symbol = request.GET.get("symbol")
    symbol = normalize_symbol(symbol) if symbol else None
    try:
        limit = int(request.GET.get("limit", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 5000))

    rows = []
    filename = f"fluxq-{kind}.json"
    if kind == "candles":
        timeframe = (request.GET.get("timeframe") or "M5").upper()
        from forex.market_api.views import _TIMEFRAME_SECONDS, _safe_client as _sc, CANDLES_LIMIT_MAX, CANDLES_LIMIT_MIN
        from forex.clickhouse.schema import get_candles_from_ch
        symbol = normalize_symbol(symbol) if symbol else "EURUSD"
        tf = _TIMEFRAME_SECONDS.get(timeframe, 300)
        client = _sc()
        raw = get_candles_from_ch(client, symbol, tf, limit) if client else []
        rows = [
            {"time": int(c["open_time"].timestamp()), "symbol": symbol, "timeframe": timeframe,
             "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"],
             "volume": c.get("volume_ticks", 0)} for c in raw
        ]
        filename = f"fluxq-candles-{symbol}-{timeframe}.{ 'csv' if fmt=='csv' else 'json'}"
    elif kind == "autotrade":
        qs = AutoTradeDecision.objects.all().order_by("-created_at")
        if symbol:
            qs = qs.filter(symbol=symbol)
        for r in qs[:limit]:
            fill = r.fills.order_by("-created_at").first()
            payload = r.payload if isinstance(r.payload, dict) else {}
            rows.append({
                "created_at": r.created_at.isoformat(),
                "symbol": r.symbol,
                "side": r.side,
                "strategy": r.strategy,
                "signal_id": r.signal_id,
                "status": r.status,
                "reason": r.reason,
                "volume": r.volume,
                "price": r.price,
                "fill_price": fill.fill_price if fill else None,
                "filled_volume": fill.filled_volume if fill else None,
                "order_id": fill.broker_order_id if fill else "",
                "fill_status": fill.status if fill else "",
                "fee": fill.fee if fill else None,
                "slippage": fill.slippage if fill else None,
                "pnl": payload.get("pnl", payload.get("pnl_usd")),
                "outcome": payload.get("outcome"),
                "spread_pips": r.spread_pips,
                "matched": bool(r.signal_id and fill and fill.fill_price is not None),
            })
        filename = f"fluxq-autotrade.{'csv' if fmt=='csv' else 'json'}"
    else:
        kind = "signals"
        rows = _signal_rows(limit, symbol)
        filename = f"fluxq-signals.{'csv' if fmt=='csv' else 'json'}"

    if fmt == "csv":
        out = io.StringIO()
        if rows:
            keys = list(rows[0].keys())
            w = csv.DictWriter(out, fieldnames=keys)
            w.writeheader()
            for row in rows:
                w.writerow({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in row.items()})
        resp = HttpResponse(out.getvalue(), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp
    return JsonResponse({"kind": kind, "count": len(rows), "rows": rows}, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def research_size(request):
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    account_balance = data.get("account_balance", 10000)
    risk_pct = data.get("risk_pct", 1.0)
    stop_distance = data.get("stop_distance", 0.0010)
    value_per_unit = data.get("value_per_unit", 100000)
    win_rate_pct = data.get("win_rate_pct", 50)
    avg_win = data.get("avg_win", 1.0)
    avg_loss = data.get("avg_loss", 1.0)
    kelly = kelly_fraction(win_rate_pct, avg_win, avg_loss)
    fixed = fixed_fractional_size(account_balance, risk_pct, stop_distance, value_per_unit)
    return JsonResponse({
        "fixed_fractional_units": round(fixed, 8),
        "kelly_fraction": round(kelly, 6),
        "kelly_fraction_half": round(kelly / 2.0, 6),
        "risk_amount": round(max(0.0, float(account_balance)) * max(0.0, float(risk_pct)) / 100.0, 6),
    }, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def research_monte_carlo(request):
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    from forex.research.metrics import monte_carlo_equity_r
    out = monte_carlo_equity_r(
        p_win=float(data.get("p_win", 0.5)),
        win_r=float(data.get("win_r", 1.0)),
        loss_r=float(data.get("loss_r", 1.0)),
        fee_r=float(data.get("fee_r", 0.0)),
        n_trades=int(data.get("n_trades", 500)),
        n_paths=int(data.get("n_paths", 2000)),
        risk_pct=float(data.get("risk_pct", 0.01)),
        seed=int(data.get("seed", 42)),
    )
    return JsonResponse(out, status=200)
