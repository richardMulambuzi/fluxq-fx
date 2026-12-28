from __future__ import annotations

import csv
import io
import math
from typing import Iterable


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def compute_metrics(pnls: Iterable[float], starting_equity: float = 10000.0):
    series = [float(x) for x in pnls]
    n = len(series)
    wins = [x for x in series if x > 0]
    losses = [x for x in series if x < 0]
    flats = [x for x in series if x == 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    net = sum(series)
    win_rate = (len(wins) / n * 100.0) if n else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float('inf') if gross_profit > 0 else 0.0)
    expectancy = (net / n) if n else 0.0
    avg_win = (sum(wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(losses) / len(losses)) if losses else 0.0

    equity = float(starting_equity)
    peak = equity
    max_dd = 0.0
    max_dd_pct = 0.0
    curve = []
    for i, pnl in enumerate(series, start=1):
        equity += pnl
        peak = max(peak, equity)
        dd = peak - equity
        dd_pct = (dd / peak * 100.0) if peak else 0.0
        max_dd = max(max_dd, dd)
        max_dd_pct = max(max_dd_pct, dd_pct)
        curve.append({
            "trade": i,
            "pnl": round(pnl, 6),
            "equity": round(equity, 6),
            "drawdown": round(dd, 6),
            "drawdown_pct": round(dd_pct, 6),
        })

    returns = []
    eq = float(starting_equity)
    for pnl in series:
        prev = eq
        eq += pnl
        if prev:
            returns.append((eq - prev) / prev)
    mean_r = (sum(returns) / len(returns)) if returns else 0.0
    var = (sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)) if len(returns) > 1 else 0.0
    std = math.sqrt(var)
    sharpe = (mean_r / std * math.sqrt(len(returns))) if std > 0 else 0.0
    downside = [r for r in returns if r < 0]
    down_var = (sum((r - 0.0) ** 2 for r in downside) / len(downside)) if downside else 0.0
    down_std = math.sqrt(down_var)
    sortino = (mean_r / down_std * math.sqrt(len(returns))) if down_std > 0 else 0.0

    pnl_mean = net / n if n else 0.0
    pnl_var = (sum((p - pnl_mean) ** 2 for p in series) / (n - 1)) if n > 1 else 0.0
    pnl_std = math.sqrt(pnl_var)
    pnl_ci = 1.96 * pnl_std / math.sqrt(n) if n > 1 else 0.0
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "win_rate_pct": round(win_rate, 4),
        "gross_profit": round(gross_profit, 6),
        "gross_loss": round(gross_loss, 6),
        "net_pnl": round(net, 6),
        "profit_factor": round(profit_factor, 6) if math.isfinite(profit_factor) else "inf",
        "expectancy": round(expectancy, 6),
        "expectancy_ci95": {"mean": round(pnl_mean, 6), "low": round(pnl_mean - pnl_ci, 6), "high": round(pnl_mean + pnl_ci, 6), "n": n, "note": "Normal-approx CI on per-trade PnL mean; not a guarantee and not stationary."},
        "avg_win": round(avg_win, 6),
        "avg_loss": round(avg_loss, 6),
        "max_drawdown": round(max_dd, 6),
        "max_drawdown_pct": round(max_dd_pct, 6),
        "tail_risk": {"max_drawdown": round(max_dd, 6), "max_drawdown_pct": round(max_dd_pct, 6), "note": "Use drawdown/worst-loss for tail risk; historical frequencies may not hold in new regimes."},
        "sharpe": round(sharpe, 6),
        "sortino": round(sortino, 6),
        "starting_equity": round(float(starting_equity), 6),
        "ending_equity": round(equity, 6),
        "equity_curve": curve,
        "validation_notes": [
            "Walk-forward/out-of-sample required before trusting metrics.",
            "Multiple testing/selection bias inflates Sharpe; deflate or use holdout when comparing many trials.",
            "Do not treat historical frequencies as stationary regime probabilities.",
            "Check survivorship/selection bias and lookahead leakage in bars/ticks."
        ],
    }


def kelly_fraction(win_rate_pct: float, avg_win: float, avg_loss: float):
    p = max(0.0, min(1.0, _f(win_rate_pct) / 100.0))
    q = 1.0 - p
    win = abs(_f(avg_win))
    loss = abs(_f(avg_loss))
    if loss <= 0:
        return 0.0
    b = win / loss
    f = (b * p - q) / b
    return max(0.0, f)


def fixed_fractional_size(account_balance: float, risk_pct: float, stop_distance: float, value_per_unit: float):
    balance = max(0.0, _f(account_balance))
    risk = max(0.0, _f(risk_pct)) / 100.0
    stop = abs(_f(stop_distance))
    vpu = abs(_f(value_per_unit))
    if stop <= 0 or vpu <= 0:
        return 0.0
    risk_amount = balance * risk
    return risk_amount / (stop * vpu)


def event_conditioned_size(base_units: float, event: str, volatility_ratio: float = 1.0, max_fraction_of_base: float = 1.0) -> dict:
    units = max(0.0, _f(base_units))
    cap = max(0.0, min(1.0, _f(max_fraction_of_base)))
    vr = max(0.0, _f(volatility_ratio))
    ev = (event or "normal").lower()
    if ev in {"vol_spike", "volatility_spike", "high_vol"}:
        mult = min(1.0, 1.0 / vr) if vr > 1 else 1.0
    elif ev in {"session_open", "news_window"}:
        mult = 0.5
    else:
        mult = 1.0
    mult = min(mult, cap)
    return {"event": ev, "base_units": round(units, 8), "multiplier": round(mult, 6), "units": round(units * mult, 8), "note": "Event-conditioned sizing reduces exposure in unstable regimes; historical frequencies are not stationary."}


def probabilistic_sharpe_ratio(sharpe: float, n: int, skew: float = 0.0, kurtosis: float = 3.0) -> dict:
    sr = _f(sharpe)
    nn = int(n)
    if nn < 3:
        return {"psr": 0.0, "n": nn, "note": "Insufficient sample."}
    denom = 1 - skew * sr + ((kurtosis - 1) / 4.0) * sr * sr
    if denom <= 0:
        return {"psr": 0.0, "n": nn, "note": "Invalid PSR denominator; check moments."}
    z = (sr * math.sqrt(nn - 1)) / math.sqrt(denom)
    cdf = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return {"psr": round(max(0.0, min(1.0, cdf)), 6), "n": nn, "skew": round(_f(skew), 6), "kurtosis": round(_f(kurtosis), 6), "note": "Probabilistic Sharpe (Bailey-style approximation). Not deflated for number of trials; use deflated Sharpe for multiple testing."}


def monte_carlo_equity_r(p_win: float, win_r: float, loss_r: float, fee_r: float = 0.0, n_trades: int = 500, n_paths: int = 2000, risk_pct: float = 0.01, seed: int = 42) -> dict:
    import random
    rng = random.Random(seed)
    p = max(0.0, min(1.0, float(p_win)))
    win = float(win_r)
    loss = abs(float(loss_r))
    fee = float(fee_r)
    n = max(1, int(n_trades))
    paths = max(1, int(n_paths))
    rp = max(0.0, float(risk_pct))
    exp_r = p * win - (1 - p) * loss - fee
    finals = []
    max_dds = []
    ruin = 0
    for _ in range(paths):
        eq = 1.0
        peak = 1.0
        max_dd = 0.0
        for _i in range(n):
            r = (win if rng.random() < p else -loss) - fee
            eq = max(0.0, eq * (1.0 + rp * r))
            if eq > peak:
                peak = eq
            dd = (eq - peak) / peak if peak else 0.0
            if dd < max_dd:
                max_dd = dd
            if eq <= 0:
                ruin += 1
                break
        finals.append(eq)
        max_dds.append(max_dd)
    finals_sorted = sorted(finals)
    dds_sorted = sorted(max_dds)
    def pct(arr, q):
        if not arr:
            return 0.0
        idx = min(len(arr) - 1, max(0, int(round((q / 100.0) * (len(arr) - 1)))))
        return arr[idx]
    return {
        "inputs": {"p_win": p, "win_r": win, "loss_r": loss, "fee_r": fee, "n_trades": n, "n_paths": paths, "risk_pct": rp},
        "expectancy_r": round(exp_r, 6),
        "breakeven_win_rate": round((loss + fee) / (win + loss), 6) if (win + loss) else 1.0,
        "median_final_equity": round(pct(finals_sorted, 50), 6),
        "p5_final_equity": round(pct(finals_sorted, 5), 6),
        "p95_final_equity": round(pct(finals_sorted, 95), 6),
        "median_max_drawdown_pct": round(pct(dds_sorted, 50) * 100.0, 6),
        "p95_max_drawdown_pct": round(pct(dds_sorted, 5) * 100.0, 6),
        "ruin_probability": round(ruin / paths, 6),
        "note": "Illustrative Monte Carlo in R-multiples; not live broker quote or guaranteed return.",
    }


def report_to_csv(report: dict) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["metric", "value"])
    for k, v in report.items():
        if k == "equity_curve":
            continue
        w.writerow([k, v])
    w.writerow([])
    w.writerow(["trade", "pnl", "equity", "drawdown", "drawdown_pct"])
    for row in report.get("equity_curve", []):
        w.writerow([row.get("trade"), row.get("pnl"), row.get("equity"), row.get("drawdown"), row.get("drawdown_pct")])
    return out.getvalue()
