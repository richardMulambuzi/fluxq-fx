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
        pnl = (d.payload or {}).get("pnl_usd")
        try:
            pnl_val = float(pnl)
        except (TypeError, ValueError):
            continue
        if pnl_val < 0:
            loss += abs(pnl_val)
    return loss >= config.max_daily_loss_usd


def evaluate_signal(signal: dict[str, Any], config: AutoTradeConfig) -> tuple[bool, str]:
    symbol = _symbol(signal)
    side = _side(signal)
    if side not in {"BUY", "SELL"}:
        return False, "invalid_side"
    if config.symbol_allowlist and symbol not in config.symbol_allowlist:
        return False, "symbol_not_allowed"
    if not config.symbol_allowlist and config.enabled and not config.dry_run:
        return False, "symbol_allowlist_required"
    spread = _spread_pips(signal)
    if spread is not None and config.max_spread_pips > 0 and spread > config.max_spread_pips:
        return False, "spread_too_wide"
    from forex.models import AutoTradeDecision

    if AutoTradeDecision.objects.filter(signal_id=_signal_id(signal)).exclude(status=AutoTradeDecision.STATUS_FAILED).exists():
        return False, "duplicate_signal"
    if config.enabled and not config.dry_run:
        executed_today = AutoTradeDecision.objects.filter(
            status=AutoTradeDecision.STATUS_EXECUTED,
            created_at__date=datetime.now(timezone.utc).date(),
        ).count()
        if executed_today >= config.max_open_positions:
            return False, "max_open_positions"
        if _daily_loss_exceeded(config):
            return False, "daily_loss_limit"
        return True, "ready_for_execution"
    if not config.enabled:
        return True, "disabled_dry_run"
    return True, "dry_run"


def _record(signal: dict[str, Any], status: str, reason: str, config: AutoTradeConfig, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    from forex.models import AutoTradeDecision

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
    return {"id": row.id, "status": status, "reason": reason, "symbol": row.symbol, "side": row.side}


def _execute_live(signal: dict[str, Any], config: AutoTradeConfig) -> dict[str, Any]:
    from forex.pepperstone.execution_engine import TradeExecutor

    volume_cents = int(round(config.volume_units * 100))
    executor = TradeExecutor()
    result = executor.execute_order(_symbol(signal), _side(signal), volume_cents)
    return result


def process_signal(signal: dict[str, Any], config: AutoTradeConfig) -> dict[str, Any]:
    ok, reason = evaluate_signal(signal, config)
    if not ok:
        return _record(signal, "SKIPPED", reason, config)
    if config.dry_run or not config.enabled:
        return _record(signal, "DRY_RUN", reason, config)
    result = _execute_live(signal, config)
    if result.get("status") == "success":
        return _record(signal, "EXECUTED", "order_sent", config, {"execution": result})
    return _record(signal, "FAILED", str(result.get("message") or "execution_failed"), config, {"execution": result})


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
