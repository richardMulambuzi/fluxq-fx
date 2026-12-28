from __future__ import annotations

from dataclasses import dataclass


def _pip_size(symbol: str) -> float:
    s = (symbol or "").upper()
    if "JPY" in s:
        return 0.01
    if "XAU" in s or "XAG" in s:
        return 0.1
    if "US30" in s or "NAS100" in s or "US500" in s or "US2000" in s or "GER" in s:
        return 1.0
    if "OIL" in s or "WTI" in s or "BRENT" in s:
        return 0.01
    return 0.0001


@dataclass
class FeeSchedule:
    spread_pips: float = 0.0
    commission_per_side_usd: float = 0.0
    commission_per_lot_usd: float = 0.0
    slippage_pips: float = 0.0
    lot_units: float = 100000.0

    @classmethod
    def from_env(cls) -> "FeeSchedule":
        import os

        def f(name: str, default: float) -> float:
            raw = os.environ.get(name)
            if raw is None or not str(raw).strip():
                return default
            try:
                return float(raw)
            except ValueError:
                return default

        return cls(
            spread_pips=max(0.0, f("BACKTEST_SPREAD_PIPS", 0.0)),
            commission_per_side_usd=max(0.0, f("BACKTEST_COMMISSION_PER_SIDE_USD", 0.0)),
            commission_per_lot_usd=max(0.0, f("BACKTEST_COMMISSION_PER_LOT_USD", 0.0)),
            slippage_pips=max(0.0, f("BACKTEST_SLIPPAGE_PIPS", 0.0)),
            lot_units=max(1.0, f("BACKTEST_LOT_UNITS", 100000.0)),
        )


def spread_cost_usd(symbol: str, units: float, spread_pips: float) -> float:
    if units <= 0 or spread_pips <= 0:
        return 0.0
    return abs(units) * abs(spread_pips) * _pip_size(symbol)


def slippage_cost_usd(symbol: str, units: float, slippage_pips: float, sides: int = 1) -> float:
    if units <= 0 or slippage_pips <= 0:
        return 0.0
    return abs(units) * abs(slippage_pips) * _pip_size(symbol) * max(1, sides)


def commission_cost_usd(units: float, schedule: FeeSchedule, sides: int = 2) -> float:
    if units <= 0:
        return 0.0
    lots = abs(units) / max(1.0, schedule.lot_units)
    per_side = schedule.commission_per_side_usd + (lots * schedule.commission_per_lot_usd)
    return per_side * max(1, sides)


def captured_spread_pips(spreads: list[dict] | None, start_ts: float, end_ts: float) -> dict | None:
    if not spreads or start_ts is None or end_ts is None:
        return None
    lo, hi = (start_ts, end_ts) if start_ts <= end_ts else (end_ts, start_ts)
    selected = [s for s in spreads if (lo - 60) <= float(s.get("timestamp", 0.0)) <= hi and s.get("spread_pips") is not None]
    if not selected:
        return None
    total_weight = sum(max(1, int(s.get("samples") or 1)) for s in selected)
    weighted = sum(float(s["spread_pips"]) * max(1, int(s.get("samples") or 1)) for s in selected) / total_weight
    return {
        "spread_pips": round(weighted, 8),
        "samples": total_weight,
        "points": len(selected),
    }


def total_trade_cost_usd(
    symbol: str,
    units: float,
    schedule: FeeSchedule,
    sides: int = 2,
    captured_spread: float | None = None,
) -> dict:
    effective_spread_pips = float(captured_spread) if captured_spread is not None else schedule.spread_pips
    spread = spread_cost_usd(symbol, units, effective_spread_pips)
    slip = slippage_cost_usd(symbol, units, schedule.slippage_pips, sides=sides)
    commission = commission_cost_usd(units, schedule, sides=sides)
    total = spread + slip + commission
    return {
        "spread_usd": round(spread, 8),
        "slippage_usd": round(slip, 8),
        "commission_usd": round(commission, 8),
        "total_usd": round(total, 8),
        "spread_source": "captured_ticks" if captured_spread is not None else "fee_schedule",
        "pips": {
            "spread": round(effective_spread_pips, 8),
            "slippage": schedule.slippage_pips,
            "pip_size": _pip_size(symbol),
        },
    }
