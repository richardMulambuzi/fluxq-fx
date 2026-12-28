import numpy as np
import pandas as pd


def _atr(df: pd.DataFrame, win: int = 14) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(win, min_periods=win).mean()


def build_ict_features(df: pd.DataFrame, atr_win: int = 14, k: int = 3) -> pd.DataFrame:
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = out[col].astype("float32")
    atr = _atr(out, atr_win).replace(0, np.nan)

    bull_fvg = out["low"] > out["high"].shift(2)
    bear_fvg = out["high"] < out["low"].shift(2)
    out["fvg_new_dir"] = np.select([bull_fvg, bear_fvg], [1, -1], default=0).astype("int8")
    out["fvg_size_atr"] = np.where(
        bull_fvg, (out["low"] - out["high"].shift(2)) / atr,
        np.where(bear_fvg, (out["low"].shift(2) - out["high"]) / atr, 0.0),
    ).astype("float32")
    body = (out["close"] - out["open"]).abs()
    body_mu = body.rolling(20, min_periods=20).mean()
    body_sd = body.rolling(20, min_periods=20).std().replace(0, np.nan)
    impulse_bar = body.shift(1)
    out["fvg_impulse_z"] = (((impulse_bar - body_mu) / body_sd).fillna(0.0)).astype("float32")

    win = 2 * k + 1
    roll_max = out["high"].rolling(win, center=False).max()
    roll_min = out["low"].rolling(win, center=False).min()
    pivot_high = out["high"].shift(k) == roll_max
    pivot_low = out["low"].shift(k) == roll_min
    last_sh = out["high"].shift(k).where(pivot_high).ffill().shift(1)
    last_sl = out["low"].shift(k).where(pivot_low).ffill().shift(1)

    bull_sweep = (out["low"] < last_sl) & (out["close"] > last_sl)
    bear_sweep = (out["high"] > last_sh) & (out["close"] < last_sh)
    out["sweep_dir"] = np.select([bull_sweep, bear_sweep], [1, -1], default=0).astype("int8")
    out["sweep_penetration_atr"] = np.where(
        bull_sweep, (last_sl - out["low"]) / atr,
        np.where(bear_sweep, (out["high"] - last_sh) / atr, 0.0),
    ).astype("float32")
    out["sweep_close_reclaim_atr"] = np.where(
        bull_sweep, (out["close"] - last_sl) / atr,
        np.where(bear_sweep, (last_sh - out["close"]) / atr, 0.0),
    ).astype("float32")
    wick = np.where(
        bull_sweep, np.minimum(out["open"], out["close"]) - out["low"],
        np.where(bear_sweep, out["high"] - np.maximum(out["open"], out["close"]), 0.0),
    )
    out["sweep_wick_body_ratio"] = (wick / body.replace(0, np.nan)).fillna(0.0).astype("float32")

    pivot_origin = pd.Series(np.where(pivot_high | pivot_low, np.arange(len(out)) - k, np.nan), index=out.index).ffill().shift(1)
    out["sweep_level_age_bars"] = (np.arange(len(out)) - pivot_origin.fillna(0)).astype("float32")
    out.loc[pivot_origin.isna(), "sweep_level_age_bars"] = np.nan

    sweep_flag = out["sweep_dir"] != 0
    last_sweep_idx = pd.Series(np.where(sweep_flag, np.arange(len(out)), np.nan), index=out.index).ffill()
    out["bars_since_last_sweep"] = (np.arange(len(out)) - last_sweep_idx).astype("float32")
    out.loc[last_sweep_idx.isna(), "bars_since_last_sweep"] = np.nan

    fvg_up_top = out["low"].where(bull_fvg)
    fvg_up_bot = out["high"].shift(2).where(bull_fvg)
    fvg_dn_top = out["low"].shift(2).where(bear_fvg)
    fvg_dn_bot = out["high"].where(bear_fvg)
    out["dist_nearest_bull_fvg_atr"] = ((out["close"] - fvg_up_top.ffill()) / atr).astype("float32")
    out["dist_nearest_bear_fvg_atr"] = ((fvg_dn_bot.ffill() - out["close"]) / atr).astype("float32")

    bull_h = fvg_up_top.ffill()
    bull_l = fvg_up_bot.ffill()
    bear_h = fvg_dn_top.ffill()
    bear_l = fvg_dn_bot.ffill()
    out["fvg_fill_pct_nearest_bull"] = ((bull_h - out["low"]) / (bull_h - bull_l).replace(0, np.nan)).clip(0, 1).fillna(0.0).astype("float32")
    out["fvg_fill_pct_nearest_bear"] = ((out["high"] - bear_l) / (bear_h - bear_l).replace(0, np.nan)).clip(0, 1).fillna(0.0).astype("float32")
    out["fvg_age_bars_nearest_bull"] = (np.arange(len(out)) - pd.Series(np.where(bull_fvg, np.arange(len(out)), np.nan), index=out.index).ffill()).astype("float32")
    out["fvg_age_bars_nearest_bear"] = (np.arange(len(out)) - pd.Series(np.where(bear_fvg, np.arange(len(out)), np.nan), index=out.index).ffill()).astype("float32")

    swing_high = last_sh
    swing_low = last_sl
    mid = (swing_high + swing_low) / 2
    out["in_discount_flag"] = ((out["close"] < mid) & swing_high.notna() & swing_low.notna()).astype("int8")

    prev_high = out["high"].shift(1)
    prev_low = out["low"].shift(1)
    bull_bos = (out["close"] > last_sh) & last_sh.notna()
    bear_bos = (out["close"] < last_sl) & last_sl.notna()
    out["ob_bos_vs_choch"] = 0
    up = out["close"] > out["close"].shift(5)
    out.loc[bull_bos & up, "ob_bos_vs_choch"] = 1
    out.loc[bull_bos & ~up, "ob_bos_vs_choch"] = -1
    out.loc[bear_bos & ~up, "ob_bos_vs_choch"] = 1
    out.loc[bear_bos & up, "ob_bos_vs_choch"] = -1
    out["ob_bos_vs_choch"] = out["ob_bos_vs_choch"].astype("int8")

    bear_candle = out["close"] < out["open"]
    bull_candle = out["close"] > out["open"]
    last_bear_idx = pd.Series(np.where(bear_candle, np.arange(len(out)), np.nan), index=out.index).ffill()
    last_bull_idx = pd.Series(np.where(bull_candle, np.arange(len(out)), np.nan), index=out.index).ffill()
    out["ob_new_dir"] = np.select([
        bull_bos & last_bear_idx.notna(),
        bear_bos & last_bull_idx.notna(),
    ], [1, -1], default=0).astype("int8")
    ob_height = (out["high"] - out["low"]).astype("float32")
    out["ob_height_atr"] = np.where(out["ob_new_dir"] != 0, (ob_height.shift(1) / atr).astype("float32"), 0.0).astype("float32")
    out["ob_displacement_atr"] = np.where(out["ob_new_dir"] != 0, ((out["close"] - out["open"]).abs() / atr).astype("float32"), 0.0).astype("float32")
    out["ob_age_bars"] = (np.arange(len(out)) - pd.Series(np.where(out["ob_new_dir"] != 0, np.arange(len(out)), np.nan), index=out.index).ffill()).astype("float32")

    active_ob_high = out["high"].shift(1).where(out["ob_new_dir"] == 1).ffill()
    active_ob_low = out["low"].shift(1).where(out["ob_new_dir"] == 1).ffill()
    out["dist_to_bull_ob_atr"] = ((out["close"] - active_ob_low) / atr).astype("float32")
    out["ob_retest_count"] = 0
    out["ob_retest_count"] = out["ob_retest_count"].astype("int16")

    out["fvg_overlap_ob_flag"] = (
        bull_fvg & (out["ob_new_dir"].shift(1).fillna(0) == 1)
        | bear_fvg & (out["ob_new_dir"].shift(1).fillna(0) == -1)
    ).astype("int8")

    return out
