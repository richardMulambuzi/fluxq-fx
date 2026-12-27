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
        "avg_win": round(avg_win, 6),
        "avg_loss": round(avg_loss, 6),
        "max_drawdown": round(max_dd, 6),
        "max_drawdown_pct": round(max_dd_pct, 6),
        "sharpe": round(sharpe, 6),
        "sortino": round(sortino, 6),
        "starting_equity": round(float(starting_equity), 6),
        "ending_equity": round(equity, 6),
        "equity_curve": curve,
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
