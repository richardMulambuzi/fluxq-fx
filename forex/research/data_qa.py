from __future__ import annotations

import numpy as np
import pandas as pd


def evaluate_candles(df: pd.DataFrame, symbol: str = "", timeframe: str = "") -> dict:
    issues = []
    warnings = []
    n = len(df)
    if n == 0:
        return {"ok": False, "symbol": symbol, "timeframe": timeframe, "rows": 0, "issues": ["empty"], "warnings": [], "metrics": {}}

    required = {"open_time", "open", "high", "low", "close"}
    missing = sorted(required - set(df.columns))
    if missing:
        issues.append(f"missing_columns:{','.join(missing)}")
        return {"ok": False, "symbol": symbol, "timeframe": timeframe, "rows": n, "issues": issues, "warnings": warnings, "metrics": {}}

    ts = pd.to_datetime(df["open_time"], utc=True, errors="coerce")
    bad_ts = int(ts.isna().sum())
    if bad_ts:
        issues.append(f"invalid_timestamps:{bad_ts}")

    dups = int(ts.duplicated().sum())
    if dups:
        issues.append(f"duplicate_timestamps:{dups}")

    mono = bool(ts.is_monotonic_increasing)
    if not mono:
        issues.append("timestamps_not_monotonic")

    o = pd.to_numeric(df["open"], errors="coerce")
    h = pd.to_numeric(df["high"], errors="coerce")
    l = pd.to_numeric(df["low"], errors="coerce")
    c = pd.to_numeric(df["close"], errors="coerce")
    nan_ohlc = int((o.isna() | h.isna() | l.isna() | c.isna()).sum())
    if nan_ohlc:
        issues.append(f"nan_ohlc:{nan_ohlc}")

    bad_hilo = int((h < l).sum())
    if bad_hilo:
        issues.append(f"high_lt_low:{bad_hilo}")

    bad_bounds = int(((h < o) | (h < c) | (l > o) | (l > c)).sum())
    if bad_bounds:
        warnings.append(f"ohlc_bounds:{bad_bounds}")

    nonpos = int(((o <= 0) | (h <= 0) | l <= 0 | (c <= 0)).sum())
    if nonpos:
        issues.append(f"non_positive_price:{nonpos}")

    ret = c.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    metrics = {"rows": n, "duplicates": dups, "invalid_timestamps": bad_ts}
    if len(ret) > 10:
        med = float(np.median(ret))
        mad = float(np.median(np.abs(ret - med)))
        scale = 1.4826 * mad
        if scale > 0:
            outliers = int((np.abs(ret - med) > 10 * scale).sum())
            metrics["return_outliers"] = outliers
            if outliers > 0:
                warnings.append(f"return_outliers:{outliers}")
        r1 = ret.values[:-1]
        r2 = ret.values[1:]
        if len(r1) > 200 and np.std(r1) > 0 and np.std(r2) > 0:
            ac1 = float(np.corrcoef(r1, r2)[0, 1])
            metrics["lag1_autocorr"] = round(ac1, 6)
            if abs(ac1) > 0.9:
                issues.append(f"abnormal_return_autocorr:{round(ac1, 6)}")
        flips = float(np.mean(np.sign(r1) != np.sign(r2))) if len(r1) > 10 else 0.0
        metrics["sign_flip_rate"] = round(flips, 6)
        if flips > 0.8:
            issues.append(f"abnormal_sign_flip_rate:{round(flips, 6)}")

        gaps = ts.diff().dropna()
        if len(gaps):
            med_gap = gaps.median()
            max_gap = gaps.max()
            metrics["median_gap_seconds"] = float(med_gap.total_seconds())
            metrics["max_gap_seconds"] = float(max_gap.total_seconds())
            if med_gap.total_seconds() > 0 and max_gap > med_gap * 20:
                warnings.append(f"large_gap_seconds:{int(max_gap.total_seconds())}")

    stale = int((c.diff().fillna(1) == 0).sum())
    metrics["stale_close_rows"] = stale
    if n > 20 and stale / n > 0.2:
        warnings.append(f"stale_close_ratio:{round(stale / n, 6)}")

    ok = len(issues) == 0
    return {"ok": ok, "symbol": symbol, "timeframe": timeframe, "rows": n, "issues": issues, "warnings": warnings, "metrics": metrics}


def assert_candles_usable(df: pd.DataFrame, symbol: str = "", timeframe: str = "") -> dict:
    report = evaluate_candles(df, symbol=symbol, timeframe=timeframe)
    if not report["ok"]:
        raise ValueError(f"data_qa_failed:{symbol}:{timeframe}:{'|'.join(report['issues'])}")
    return report
