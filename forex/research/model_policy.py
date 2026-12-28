from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_POLICY = {
    "schema_version": "1.0.0",
    "pipeline": "smc_meta_filter",
    "champion_challenger_policy": {
        "min_sample_size": 100,
        "min_trade_coverage_ratio": 0.65,
        "require_positive_net_expectancy_r": True,
        "max_expectancy_degradation_pct": 0.0,
        "max_brier_degradation": 0.015,
        "max_logloss_degradation": 0.03,
        "max_drawdown_r_tolerance_ratio": 1.05,
        "min_calibration_slope_min": 0.6,
        "min_calibration_slope_max": 1.4,
        "promotion_requires_all": True,
    },
    "rollback_policy": {
        "enabled": True,
        "fallback_mode": "CHAMPION_OR_DETERMINISTIC",
        "rolling_window_trades": 40,
        "max_rolling_net_r": -8.0,
        "max_live_slippage_ratio_to_backtest": 2.0,
        "max_brier_drift_from_baseline": 0.08,
        "max_consecutive_losses": 6,
        "cooldown_hours_after_rollback": 24,
    },
}


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def normalize_metrics(raw: dict[str, Any] | None) -> dict[str, float]:
    raw = raw or {}
    sample = _i(raw.get("sample_size", raw.get("n_test", raw.get("n", 0))), 0)
    gated = _i(raw.get("gated_trades", 0), 0)
    coverage = _f(raw.get("trade_coverage_ratio"), (gated / sample) if sample > 0 else 0.0)
    return {
        "sample_size": sample,
        "gated_trades": gated,
        "trade_coverage_ratio": coverage,
        "net_expectancy_r": _f(raw.get("net_expectancy_r", 0.0)),
        "brier": _f(raw.get("brier", 1.0)),
        "logloss": _f(raw.get("logloss", 999.0)),
        "max_drawdown_r": _f(raw.get("max_drawdown_r", 0.0)),  # negative or 0
        "calibration_slope": _f(raw.get("calibration_slope", 1.0)),
    }


def evaluate_champion_challenger(
    champion: dict[str, Any] | None,
    challenger: dict[str, Any] | None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy = policy or DEFAULT_POLICY
    cfg = policy.get("champion_challenger_policy") or {}
    c = normalize_metrics(champion)
    ch = normalize_metrics(challenger)
    reasons: list[str] = []
    checks: dict[str, bool] = {}

    checks["min_sample_size"] = ch["sample_size"] >= _i(cfg.get("min_sample_size"), 100)
    if not checks["min_sample_size"]:
        reasons.append("challenger_sample_too_small")

    checks["min_trade_coverage_ratio"] = ch["trade_coverage_ratio"] >= _f(cfg.get("min_trade_coverage_ratio"), 0.65)
    if not checks["min_trade_coverage_ratio"]:
        reasons.append("challenger_coverage_too_low")

    checks["positive_net_expectancy"] = (not bool(cfg.get("require_positive_net_expectancy_r", True))) or ch["net_expectancy_r"] > 0.0
    if not checks["positive_net_expectancy"]:
        reasons.append("challenger_non_positive_expectancy")

    if champion:
        exp_floor = c["net_expectancy_r"] * (1.0 - _f(cfg.get("max_expectancy_degradation_pct"), 0.0))
        checks["expectancy_not_degraded"] = ch["net_expectancy_r"] >= exp_floor
        if not checks["expectancy_not_degraded"]:
            reasons.append("challenger_expectancy_degraded")

        checks["brier_not_degraded"] = ch["brier"] <= c["brier"] + _f(cfg.get("max_brier_degradation"), 0.015)
        if not checks["brier_not_degraded"]:
            reasons.append("challenger_brier_degraded")

        checks["logloss_not_degraded"] = ch["logloss"] <= c["logloss"] + _f(cfg.get("max_logloss_degradation"), 0.03)
        if not checks["logloss_not_degraded"]:
            reasons.append("challenger_logloss_degraded")

        champ_dd = abs(c["max_drawdown_r"])
        chall_dd = abs(ch["max_drawdown_r"])
        tol = _f(cfg.get("max_drawdown_r_tolerance_ratio"), 1.05)
        checks["drawdown_within_tolerance"] = chall_dd <= max(champ_dd * tol, champ_dd + 0.25)
        if not checks["drawdown_within_tolerance"]:
            reasons.append("challenger_drawdown_worse")
    else:
        checks["expectancy_not_degraded"] = True
        checks["brier_not_degraded"] = True
        checks["logloss_not_degraded"] = True
        checks["drawdown_within_tolerance"] = True

    slope = ch["calibration_slope"]
    checks["calibration_slope_ok"] = _f(cfg.get("min_calibration_slope_min"), 0.6) <= slope <= _f(cfg.get("min_calibration_slope_max"), 1.4)
    if not checks["calibration_slope_ok"]:
        reasons.append("challenger_calibration_slope_out_of_range")

    promote = all(checks.values()) if bool(cfg.get("promotion_requires_all", True)) else any(checks.values())
    return {
        "promote": promote,
        "reasons": reasons,
        "checks": checks,
        "champion": c,
        "challenger": ch,
        "policy_schema_version": policy.get("schema_version"),
    }


def evaluate_rollback(
    live: dict[str, Any] | None,
    baseline: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy = policy or DEFAULT_POLICY
    cfg = policy.get("rollback_policy") or {}
    if not bool(cfg.get("enabled", True)):
        return {"rollback": False, "reasons": ["rollback_disabled"], "checks": {}}

    live = live or {}
    baseline = baseline or {}
    reasons: list[str] = []
    checks: dict[str, bool] = {}

    rolling_net = _f(live.get("rolling_net_r", 0.0))
    checks["rolling_net_ok"] = rolling_net > _f(cfg.get("max_rolling_net_r"), -8.0)
    if not checks["rolling_net_ok"]:
        reasons.append("rolling_net_breach")

    slip = _f(live.get("live_slippage_ratio_to_backtest", 1.0))
    checks["slippage_ok"] = slip <= _f(cfg.get("max_live_slippage_ratio_to_backtest"), 2.0)
    if not checks["slippage_ok"]:
        reasons.append("slippage_breach")

    brier_drift = abs(_f(live.get("brier", 0.0)) - _f(baseline.get("brier", live.get("brier", 0.0))))
    checks["brier_drift_ok"] = brier_drift <= _f(cfg.get("max_brier_drift_from_baseline"), 0.08)
    if not checks["brier_drift_ok"]:
        reasons.append("brier_drift_breach")

    consec = _i(live.get("consecutive_losses", 0))
    checks["consecutive_losses_ok"] = consec <= _i(cfg.get("max_consecutive_losses"), 6)
    if not checks["consecutive_losses_ok"]:
        reasons.append("consecutive_losses_breach")

    rollback = not all(checks.values())
    return {
        "rollback": rollback,
        "reasons": reasons,
        "checks": checks,
        "fallback_mode": cfg.get("fallback_mode", "CHAMPION_OR_DETERMINISTIC"),
        "cooldown_hours_after_rollback": _i(cfg.get("cooldown_hours_after_rollback"), 24),
        "policy_schema_version": policy.get("schema_version"),
    }


def load_champion(path: Path) -> dict[str, Any] | None:
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception:
        return None
    return None


def save_champion(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str))
