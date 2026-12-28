from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class Split:
    train: pd.DataFrame
    val: pd.DataFrame
    test: pd.DataFrame


def clean_candles(df: pd.DataFrame, time_col: str = "open_time") -> pd.DataFrame:
    out = df.copy()
    if time_col not in out.columns:
        raise ValueError(f"missing time column: {time_col}")
    out[time_col] = pd.to_datetime(out[time_col], utc=True, errors="coerce")
    out = out.dropna(subset=[time_col])
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    keep = [c for c in ("open", "high", "low", "close") if c in out.columns]
    if keep:
        out = out.dropna(subset=keep)
        out = out[(out[keep] > 0).all(axis=1)]
        if {"high", "low", "open", "close"}.issubset(out.columns):
            out = out[out["high"] >= out["low"]]
    out = out.sort_values(time_col).drop_duplicates(subset=[time_col], keep="last")
    return out.reset_index(drop=True)


def add_targets(df: pd.DataFrame, horizon: int = 1, price_col: str = "close") -> pd.DataFrame:
    out = df.copy()
    out["future_return"] = out[price_col].shift(-horizon) / out[price_col] - 1.0
    out["target_up"] = (out["future_return"] > 0).astype(float)
    out.loc[out["future_return"].isna(), "target_up"] = np.nan
    return out


def build_features(df: pd.DataFrame, price_col: str = "close", include_ict: bool = False) -> pd.DataFrame:
    out = df.copy()
    p = out[price_col].astype(float)
    out["ret_1"] = p.pct_change()
    out["logret_1"] = np.log(p).diff()
    out["mom_5"] = p.pct_change(5)
    out["mom_20"] = p.pct_change(20)
    out["sma_5"] = p.rolling(5).mean()
    out["sma_20"] = p.rolling(20).mean()
    out["sma_ratio_5_20"] = out["sma_5"] / out["sma_20"] - 1.0
    out["vol_10"] = out["ret_1"].rolling(10).std()
    out["vol_30"] = out["ret_1"].rolling(30).std()
    if {"high", "low", "close"}.issubset(out.columns):
        h = out["high"].astype(float)
        l = out["low"].astype(float)
        c = out["close"].astype(float)
        prev_c = c.shift(1)
        tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        out["atr_14"] = tr.rolling(14).mean() / c
        out["range"] = (h - l) / c
    else:
        out["atr_14"] = np.nan
        out["range"] = np.nan
    out["vol_change"] = out.get("volume", pd.Series(np.nan, index=out.index)).astype(float).pct_change().replace([np.inf, -np.inf], np.nan)
    if include_ict and {"open", "high", "low", "close"}.issubset(out.columns):
        from forex.research.ict_features import build_ict_features
        ict = build_ict_features(out[["open", "high", "low", "close"]].copy())
        for col in ict.columns:
            if col not in out.columns:
                out[col] = ict[col]
    return out


def time_split(df: pd.DataFrame, train_frac: float = 0.7, val_frac: float = 0.15, time_col: str = "open_time") -> Split:
    if not (0 < train_frac < 1) or not (0 <= val_frac < 1) or train_frac + val_frac >= 1:
        raise ValueError("invalid split fractions")
    out = df.sort_values(time_col).reset_index(drop=True)
    n = len(out)
    train_end = int(n * train_frac)
    val_end = int(n * (train_frac + val_frac))
    train = out.iloc[:train_end].copy()
    val = out.iloc[train_end:val_end].copy()
    test = out.iloc[val_end:].copy()
    return Split(train=train, val=val, test=test)


def fit_standardizer(train: pd.DataFrame, feature_cols: list[str]) -> dict[str, dict[str, float]]:
    stats = {}
    for col in feature_cols:
        s = pd.to_numeric(train[col], errors="coerce")
        mu = float(s.mean()) if s.notna().any() else 0.0
        sigma = float(s.std()) if s.notna().any() else 1.0
        if not np.isfinite(sigma) or sigma == 0:
            sigma = 1.0
        stats[col] = {"mean": mu, "std": sigma}
    return stats


def apply_standardizer(df: pd.DataFrame, stats: dict[str, dict[str, float]]) -> pd.DataFrame:
    out = df.copy()
    for col, st in stats.items():
        if col in out.columns:
            out[col] = (pd.to_numeric(out[col], errors="coerce") - st["mean"]) / st["std"]
    return out


def prepare_dataset(df: pd.DataFrame, time_col: str = "open_time", horizon: int = 1, include_ict: bool = False) -> dict:
    clean = clean_candles(df, time_col=time_col)
    feat = add_targets(build_features(clean, include_ict=include_ict), horizon=horizon)
    feature_cols = ["ret_1", "logret_1", "mom_5", "mom_20", "sma_ratio_5_20", "vol_10", "vol_30", "atr_14", "range", "vol_change"]
    if include_ict:
        ict_cols = [c for c in ["fvg_new_dir","fvg_size_atr","fvg_impulse_z","sweep_dir","sweep_penetration_atr","sweep_close_reclaim_atr","sweep_wick_body_ratio","sweep_level_age_bars","bars_since_last_sweep","dist_nearest_bull_fvg_atr","dist_nearest_bear_fvg_atr","fvg_fill_pct_nearest_bull","fvg_fill_pct_nearest_bear","in_discount_flag","ob_bos_vs_choch","ob_new_dir","ob_height_atr","ob_displacement_atr","dist_to_bull_ob_atr","fvg_overlap_ob_flag"] if c in feat.columns]
        feature_cols = feature_cols + ict_cols
    needed = [time_col, *[c for c in ("symbol", "timeframe") if c in feat.columns], *feature_cols, "future_return", "target_up"]
    feat = feat[needed].dropna().reset_index(drop=True)
    split = time_split(feat, time_col=time_col)
    stats = fit_standardizer(split.train, feature_cols)
    train = apply_standardizer(split.train, stats)
    val = apply_standardizer(split.val, stats)
    test = apply_standardizer(split.test, stats)
    return {
        "feature_cols": feature_cols,
        "target_col": "future_return",
        "target_up_col": "target_up",
        "stats": stats,
        "train": train,
        "val": val,
        "test": test,
        "meta": {
            "rows_clean": int(len(clean)),
            "rows_model": int(len(feat)),
            "train_rows": int(len(train)),
            "val_rows": int(len(val)),
            "test_rows": int(len(test)),
            "time_start": str(feat[time_col].min()) if len(feat) else None,
            "time_end": str(feat[time_col].max()) if len(feat) else None,
            "leakage_controls": [
                "time_sorted_dedupe",
                "time_based_split_no_shuffle",
                "scaler_fit_on_train_only",
                "future_return_target_shift_minus_horizon",
                "features_use_past_current_only",
                "ict_features_closed_bar_causal_only",
                "pivot_confirmation_lag_respected",
            ],
            "ict_features": include_ict,
        },
    }
