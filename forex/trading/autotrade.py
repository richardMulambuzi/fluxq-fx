from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from forex.clickhouse.connection import get_clickhouse_client
from forex.clickhouse.schema import get_signals_v2


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_symbols(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {s.strip().upper() for s in raw.split(",") if s.strip()}


def _trading_env() -> str:
    # Single source of truth: navbar toggle (RuntimeConfig), fallback env.
    try:
        from forex.models import RuntimeConfig
        row = RuntimeConfig.objects.filter(key="TRADING_ENV").first()
        if row:
            mode = str((row.value or {}).get("value") or "").lower().strip()
            if mode in {"demo", "live"}:
                return mode
    except Exception:
        pass
    raw = (os.environ.get("CTRADER_ENVIRONMENT") or os.environ.get("CTRADER_ENVIRONMENT") or os.environ.get("TRADING_MODE") or "demo").lower().strip()
    return "live" if raw == "live" else "demo"


def _clickhouse_online() -> bool:
    try:
        client = get_clickhouse_client()
        client.query("SELECT 1")
        return True
    except Exception:
        return False


def _live_funds_available() -> tuple[bool, str]:
    # Conservative: live auto-trading requires a positive known balance.
    try:
        from forex.runtime_env import apply_runtime_env
        from forex.broker.factory import TradingProviderFactory
        apply_runtime_env()
        TradingProviderFactory.reset()
        provider = TradingProviderFactory.get_active()
        balance = provider.get_balance()
        bal = float(getattr(balance, "balance", 0.0) or 0.0)
        if bal > 0:
            return True, "funds_ok"
        return False, "no_funds_signals_only"
    except Exception:
        pass
    # Unknown balance => signals only (safe).
    return False, "funds_unknown_signals_only"


@dataclass
class AutoTradeConfig:
    enabled: bool
    dry_run: bool
    poll_seconds: int
    symbol_allowlist: set[str]
    max_open_positions: int
    max_daily_loss_usd: float
    max_spread_pips: float
    volume_units: float
    default_sl_pips: float
    default_tp_pips: float
    quant_gate: bool
    min_quant_confidence: float
    kill_switch: bool
    max_consecutive_losses: int

    @classmethod
    def from_env(cls) -> "AutoTradeConfig":
        return cls(
            enabled=_env_bool("AUTOTRADE_ENABLED", False),
            dry_run=_env_bool("AUTOTRADE_DRY_RUN", True),
            poll_seconds=max(5, _env_int("AUTOTRADE_POLL_SECONDS", 30)),
            symbol_allowlist=_env_symbols("AUTOTRADE_SYMBOL_ALLOWLIST"),
            max_open_positions=max(1, _env_int("AUTOTRADE_MAX_OPEN_POSITIONS", 1)),
            max_daily_loss_usd=max(0.0, _env_float("AUTOTRADE_MAX_DAILY_LOSS_USD", 50.0)),
            max_spread_pips=max(0.0, _env_float("AUTOTRADE_MAX_SPREAD_PIPS", 2.0)),
            volume_units=max(0.01, _env_float("AUTOTRADE_VOLUME_UNITS", 0.01)),
            default_sl_pips=max(0.0, _env_float("AUTOTRADE_SL_PIPS", 20.0)),
            default_tp_pips=max(0.0, _env_float("AUTOTRADE_TP_PIPS", 20.0)),
            quant_gate=_env_bool("AUTOTRADE_QUANT_GATE", False),
            min_quant_confidence=max(0.0, min(1.0, _env_float("AUTOTRADE_MIN_QUANT_CONFIDENCE", 0.55))),
            kill_switch=_env_bool("AUTOTRADE_KILL_SWITCH", False),
            max_consecutive_losses=max(1, _env_int("AUTOTRADE_MAX_CONSECUTIVE_LOSSES", 3)),
        )


def _signal_id(signal: dict[str, Any]) -> str:
    for key in ("signal_id", "id", "event_id"):
        value = signal.get(key)
        if value:
            return str(value)
    parts = [str(signal.get("symbol", "")), str(signal.get("side", "")), str(signal.get("strategy", "")), str(signal.get("created_at", "")), str(signal.get("price", ""))]
    return "|".join(parts)


def _side(signal: dict[str, Any]) -> str:
    return str(signal.get("side") or signal.get("direction") or "").upper()


def _symbol(signal: dict[str, Any]) -> str:
    return str(signal.get("symbol") or "").upper()


def _spread_pips(signal: dict[str, Any]) -> float | None:
    for key in ("spread_pips", "spread"):
        value = signal.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _daily_loss_exceeded(config: AutoTradeConfig) -> bool:
    from forex.models import AutoTradeDecision

    today = datetime.now(timezone.utc).date()
    decisions = AutoTradeDecision.objects.filter(created_at__date=today, status=AutoTradeDecision.STATUS_EXECUTED)
    loss = 0.0
    for d in decisions:
        payload = d.payload or {}
        pnl = payload.get("pnl")
        if pnl is None:
            pnl = payload.get("pnl_usd")
        if pnl is None:
            pnl = payload.get("net_pnl")
        try:
            pnl_val = float(pnl)
        except (TypeError, ValueError):
            continue
        if pnl_val < 0:
            loss += abs(pnl_val)
    return loss >= config.max_daily_loss_usd


def _quant_gate(signal: dict[str, Any], config: AutoTradeConfig) -> tuple[bool, str, dict[str, Any]]:
    if not config.quant_gate:
        return True, "quant_gate_disabled", {}
    symbol = _symbol(signal)
    side = _side(signal)
    try:
        from forex.research.quant_api import _candles
        from forex.research.quant import latest_signal_score, build_features
    except Exception as e:
        return False, f"quant_gate_unavailable:{type(e).__name__}", {}
    try:
        candles = _candles(symbol, 300, 1200)
    except Exception:
        return False, "quant_gate_data_unavailable", {}
    if not candles or len(candles) < 120:
        return False, "quant_gate_insufficient_data", {"rows": 0 if not candles else len(candles)}
    df = build_features(candles)
    score = latest_signal_score(df)
    if not score.get("ok"):
        return False, "quant_gate_no_score", score
    qside = str(score.get("side") or "").upper()
    conf = float(score.get("confidence") or 0.0)
    if qside not in {"BUY", "SELL"}:
        return False, "quant_gate_flat", score
    if qside != side:
        return False, "quant_gate_side_mismatch", score
    if conf < config.min_quant_confidence:
        return False, "quant_gate_low_confidence", score
    dq = score.get("data_quality") or {}
    if dq.get("suspect_artifact"):
        return False, "quant_gate_suspect_data_artifact", score
    # block when in-sample test is missing but also block obvious no-edge stats if present
    stats = (score.get("statistics") or {}).get("accuracy_test_vs_p0_0_5") or {}
    if stats.get("verdict") == "inconclusive" and int(stats.get("n") or 0) >= 300:
        return False, "quant_gate_inconclusive_edge", score
    return True, "quant_gate_pass", score


def _consecutive_losses_exceeded(config: AutoTradeConfig) -> bool:
    from forex.models import AutoTradeDecision
    limit = max(0, int(getattr(config, "max_consecutive_losses", 0) or 0))
    if limit <= 0:
        return False
    rows = list(AutoTradeDecision.objects.filter(status=AutoTradeDecision.STATUS_EXECUTED).order_by("-created_at")[:limit])
    if len(rows) < limit:
        return False
    for row in rows:
        payload = row.payload or {}
        pnl = payload.get("pnl") if payload.get("pnl") is not None else payload.get("realized_pnl")
        try:
            pnl = float(pnl)
        except (TypeError, ValueError):
            return False
        if pnl >= 0:
            return False
    return True


def evaluate_signal(signal: dict[str, Any], config: AutoTradeConfig) -> tuple[bool, str, dict[str, Any]]:
    symbol = _symbol(signal)
    side = _side(signal)
    env = _trading_env()
    if not _clickhouse_online():
        return False, "clickhouse_offline_everything_off", {"trading_env": env}
    if config.kill_switch:
        return False, "kill_switch", {"trading_env": env}
    if not symbol:
        return False, "missing_symbol", {"trading_env": env}
    if side not in {"BUY", "SELL"}:
        return False, "invalid_side", {"trading_env": env}
    if not str(signal.get("strategy") or "").strip():
        return False, "missing_strategy", {"trading_env": env}
    price = signal.get("price")
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    if price is None or price <= 0:
        return False, "invalid_price", {"trading_env": env}
    if config.symbol_allowlist and symbol not in config.symbol_allowlist:
        return False, "symbol_not_allowed", {"trading_env": env}
    if not config.symbol_allowlist and config.enabled and not config.dry_run:
        return False, "symbol_allowlist_required", {"trading_env": env}
    spread = _spread_pips(signal)
    if spread is not None and config.max_spread_pips > 0 and spread > config.max_spread_pips:
        return False, "spread_too_wide", {"trading_env": env}
    # stale signal guard
    ts = signal.get("created_at") or signal.get("time") or signal.get("timestamp")
    if ts:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt).total_seconds()
            if age > max(300, config.poll_seconds * 10):
                return False, "stale_signal", {"trading_env": env, "age_seconds": age}
        except Exception:
            pass
    if _consecutive_losses_exceeded(config):
        return False, "max_consecutive_losses", {"trading_env": env}
    from forex.models import AutoTradeDecision

    if AutoTradeDecision.objects.filter(signal_id=_signal_id(signal)).exclude(status=AutoTradeDecision.STATUS_FAILED).exists():
        return False, "duplicate_signal", {"trading_env": env}
    qok, qreason, qscore = _quant_gate(signal, config)
    if not qok:
        return False, qreason, {"quant": qscore, "trading_env": env}
    extra = {"quant": qscore, "trading_env": env} if qscore else {"trading_env": env}

    # Demo: signals + auto trading + auto record (respect risk guards).
    if env == "demo":
        if _daily_loss_exceeded(config):
            return False, "daily_loss_limit", extra
        return True, "demo_auto_trade_and_record", extra

    # Live: live signals; live trading only if account has funds, else signals only.
    funds_ok, funds_reason = _live_funds_available()
    extra["funds"] = funds_reason
    if not funds_ok:
        return True, "live_signals_only_no_funds", extra
    if config.kill_switch:
        return False, "kill_switch", extra
    executed_today = AutoTradeDecision.objects.filter(
        status=AutoTradeDecision.STATUS_EXECUTED,
        created_at__date=datetime.now(timezone.utc).date(),
    ).count()
    if executed_today >= config.max_open_positions:
        return False, "max_open_positions", extra
    if _daily_loss_exceeded(config):
        return False, "daily_loss_limit", extra
    return True, "live_ready_for_execution", extra


def _record(signal: dict[str, Any], status: str, reason: str, config: AutoTradeConfig, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    from forex.models import AutoTradeDecision, TradeFill

    payload = dict(signal)
    if extra:
        payload.update(extra)
    row = AutoTradeDecision.objects.create(
        symbol=_symbol(signal),
        side=_side(signal),
        strategy=str(signal.get("strategy") or ""),
        signal_id=_signal_id(signal),
        status=status,
        reason=reason,
        volume=config.volume_units,
        price=signal.get("price"),
        spread_pips=_spread_pips(signal),
        payload=payload,
    )
    fill_status = {
        "EXECUTED": TradeFill.STATUS_PENDING,
        "DRY_RUN": TradeFill.STATUS_RECONCILED,
        "FAILED": TradeFill.STATUS_REJECTED,
    }.get(status)
    if fill_status:
        execution = (extra or {}).get("execution") or {}
        broker_id = str(
            execution.get("order_id")
            or execution.get("deal_id")
            or execution.get("position_id")
            or execution.get("broker_order_id")
            or ""
        )
        requested = row.price
        raw_fill = execution.get("fill_price") or execution.get("price")
        if fill_status == TradeFill.STATUS_REJECTED:
            filled_volume = 0.0
            fill_price = None
        else:
            filled_volume = (
                execution.get("filled_volume")
                or execution.get("volume")
                or row.volume
            )
            try:
                filled_volume = float(filled_volume)
            except (TypeError, ValueError):
                filled_volume = row.volume
            fill_price = float(raw_fill) if raw_fill is not None else requested
        raw_fee = execution.get("commission")
        if raw_fee is None:
            raw_fee = execution.get("fee")
        try:
            fee = float(raw_fee or 0.0)
        except (TypeError, ValueError):
            fee = 0.0
        raw_slip = execution.get("slippage")
        if raw_slip is None and fill_price is not None and requested is not None:
            try:
                raw_slip = (
                    (float(fill_price) - float(requested))
                    if row.side == "BUY"
                    else (float(requested) - float(fill_price))
                )
            except (TypeError, ValueError):
                raw_slip = 0.0
        try:
            slip = float(raw_slip or 0.0)
        except (TypeError, ValueError):
            slip = 0.0
        TradeFill.objects.create(
            decision=row,
            symbol=row.symbol,
            side=row.side,
            status=fill_status,
            requested_volume=row.volume,
            filled_volume=filled_volume,
            requested_price=requested,
            fill_price=fill_price,
            fee=fee,
            slippage=slip,
            broker_order_id=broker_id,
            payload={
                "reason": reason,
                "execution": execution,
                "signal_id": row.signal_id,
                "order_id": broker_id,
                "dry_run": status == "DRY_RUN",
            },
        )
    return {"id": row.id, "status": status, "reason": reason, "symbol": row.symbol, "side": row.side}


def _execute_live(signal: dict[str, Any], config: AutoTradeConfig) -> dict[str, Any]:
    from forex.ctrader.execution_engine import TradeExecutor

    volume_cents = int(round(config.volume_units * 100))
    executor = TradeExecutor()
    result = executor.execute_order(_symbol(signal), _side(signal), volume_cents)
    return result


def process_signal(signal: dict[str, Any], config: AutoTradeConfig) -> dict[str, Any]:
    lifecycle = str(signal.get("lifecycle_axis") or signal.get("lifecycle") or "").lower()
    if lifecycle == "pending":
        return _record(signal, "SKIPPED", "pending_watch_no_order", config, {"lifecycle": lifecycle})
    ok, reason, extra = evaluate_signal(signal, config)
    if not ok:
        return _record(signal, "SKIPPED", reason, config, extra)

    env = (extra or {}).get("trading_env") or _trading_env()

    # Live but no funds: signals only, no order.
    if reason == "live_signals_only_no_funds":
        return _record(signal, "DRY_RUN", reason, config, extra)

    # Demo mode: auto trade + auto record (demo). Respect global kill switch.
    if env == "demo" or reason == "demo_auto_trade_and_record":
        if config.kill_switch:
            return _record(signal, "SKIPPED", "kill_switch", config, extra)
        result = _execute_live(signal, config)
        merged = dict(extra)
        merged["execution"] = result
        merged["mode"] = "demo"
        if result.get("status") == "success":
            return _record(signal, "EXECUTED", "demo_order_sent", config, merged)
        # if execution unavailable, still record decision for backtesting/audit
        merged["execution_error"] = result
        return _record(signal, "DRY_RUN", "demo_recorded_execution_unavailable", config, merged)

    # Live mode with funds: execute only when explicitly enabled and not dry-run.
    if config.dry_run or not config.enabled:
        return _record(signal, "DRY_RUN", reason, config, extra)
    result = _execute_live(signal, config)
    merged = dict(extra)
    merged["execution"] = result
    merged["mode"] = "live"
    if result.get("status") == "success":
        return _record(signal, "EXECUTED", "live_order_sent", config, merged)
    return _record(signal, "FAILED", str(result.get("message") or "execution_failed"), config, merged)


def fetch_latest_signals(limit: int = 20) -> list[dict[str, Any]]:
    try:
        client = get_clickhouse_client()
    except Exception:
        return []
    try:
        return get_signals_v2(client, None, limit) or []
    except Exception:
        return []


def run_once(limit: int = 20, config: AutoTradeConfig | None = None) -> list[dict[str, Any]]:
    cfg = config or AutoTradeConfig.from_env()
    signals = fetch_latest_signals(limit=limit)
    results = []
    for signal in signals:
        results.append(process_signal(signal, cfg))
    return results
