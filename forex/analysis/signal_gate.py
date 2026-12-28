from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional

Side = Literal["BUY", "SELL"]
Action = Literal["EXECUTE", "ARM_LIMIT", "DROP"]

MAX_PIPELINE_LAG_SECONDS = 30.0


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: Side
    entry_price: float
    stop_loss: float
    take_profit: float
    bar_close_time: datetime
    emitted_time: datetime
    ttl_seconds: int = 180
    max_slippage_pts: float = 1.5
    max_spread_pts: float = 0.80


@dataclass(frozen=True)
class GateResult:
    action: Action
    reason: str
    age_seconds: float
    drift_pts: float
    pipeline_lag_seconds: float = 0.0
    spread_pts: float = 0.0


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def evaluate_signal(
    sig: Signal,
    now: datetime,
    current_bid: float,
    current_ask: float,
    tp_already_hit: bool = False,
    sl_already_hit: bool = False,
    zone_mitigated: bool = False,
) -> GateResult:
    now_utc = _as_utc(now)
    close_utc = _as_utc(sig.bar_close_time)
    emit_utc = _as_utc(sig.emitted_time)

    age_seconds = (now_utc - close_utc).total_seconds()
    pipeline_lag = (emit_utc - close_utc).total_seconds()
    spread_pts = current_ask - current_bid

    if sl_already_hit or zone_mitigated:
        return GateResult("DROP", "setup_invalidated_or_mitigated", age_seconds, 0.0, pipeline_lag, spread_pts)
    if tp_already_hit:
        return GateResult("DROP", "target_already_consumed", age_seconds, 0.0, pipeline_lag, spread_pts)

    if pipeline_lag > MAX_PIPELINE_LAG_SECONDS:
        return GateResult(
            "DROP", f"pipeline_lag_too_high_{pipeline_lag:.0f}s",
            age_seconds, 0.0, pipeline_lag, spread_pts,
        )
    if age_seconds < 0 or age_seconds > sig.ttl_seconds:
        return GateResult(
            "DROP", f"stale_signal_age_{age_seconds:.0f}s",
            age_seconds, 0.0, pipeline_lag, spread_pts,
        )

    if spread_pts > sig.max_spread_pts:
        return GateResult(
            "DROP", f"spread_too_wide_{spread_pts:.2f}",
            age_seconds, 0.0, pipeline_lag, spread_pts,
        )

    ref_price = current_ask if sig.side == "BUY" else current_bid
    drift_pts = (
        (ref_price - sig.entry_price)
        if sig.side == "BUY"
        else (sig.entry_price - ref_price)
    )
    if drift_pts > sig.max_slippage_pts:
        return GateResult(
            "DROP", f"chasing_drift_{drift_pts:.2f}",
            age_seconds, drift_pts, pipeline_lag, spread_pts,
        )

    risk = abs(sig.entry_price - sig.stop_loss)
    reward = abs(sig.take_profit - sig.entry_price)
    if risk <= 0 or (reward - spread_pts) <= 0:
        return GateResult(
            "DROP", "invalid_or_negative_net_rr",
            age_seconds, drift_pts, pipeline_lag, spread_pts,
        )

    if drift_pts >= -sig.max_slippage_pts:
        return GateResult(
            "EXECUTE", "within_ttl_and_band",
            age_seconds, drift_pts, pipeline_lag, spread_pts,
        )

    return GateResult(
        "ARM_LIMIT", "price_favorable_use_ttl_limit",
        age_seconds, drift_pts, pipeline_lag, spread_pts,
    )
