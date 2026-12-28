from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


@dataclass(frozen=True)
class FoldMetrics:
    fold: int
    n_test: int
    auc: float
    brier: float
    logloss: float
    raw_win_rate: float
    gated_trades: int
    gated_win_rate: float
    net_expectancy_r: float
    max_drawdown_r: float


def purged_walk_forward_eval(
    df: pd.DataFrame,
    feature_cols: List[str],
    label_col: str = "y_meta",
    gross_win_r_col: str = "win_r",
    gross_loss_r_col: str = "loss_r",
    cost_r_col: str = "cost_r",
    exit_idx_col: str = "exit_bar_idx",
    realized_r_col: str | None = None,
    n_splits: int = 5,
    train_min_rows: int = 500,
    embargo_bars: int = 10,
    prob_threshold: float = 0.55,
    min_edge_r: float = 0.05,
) -> Tuple[List[FoldMetrics], pd.DataFrame]:
    data = df.sort_index().reset_index(drop=True).copy()
    n = len(data)
    if n <= train_min_rows or n_splits <= 0:
        return [], pd.DataFrame()
    test_size = max(1, (n - train_min_rows) // n_splits)

    metrics: List[FoldMetrics] = []
    oof_records = []

    for fold in range(n_splits):
        test_start = train_min_rows + fold * test_size
        test_end = n if fold == n_splits - 1 else min(n, test_start + test_size)
        if test_start >= test_end:
            continue

        purge_cutoff = test_start - embargo_bars
        train_mask = np.arange(n) < test_start
        if exit_idx_col in data.columns:
            train_mask &= data[exit_idx_col].to_numpy() < purge_cutoff

        train_df = data.loc[train_mask]
        test_df = data.iloc[test_start:test_end]
        if len(train_df) < 50 or len(test_df) < 20:
            continue

        for col in feature_cols:
            if col not in data.columns:
                raise KeyError(f"missing feature column: {col}")
        for col in (label_col, gross_win_r_col, gross_loss_r_col, cost_r_col):
            if col not in data.columns:
                raise KeyError(f"missing meta-label column: {col}")

        X_tr = train_df[feature_cols].to_numpy(dtype=np.float32)
        y_tr = train_df[label_col].to_numpy(dtype=np.int32)
        X_te = test_df[feature_cols].to_numpy(dtype=np.float32)
        y_te = test_df[label_col].to_numpy(dtype=np.int32)
        if len(np.unique(y_tr)) < 2:
            continue

        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(C=0.25, max_iter=1000),
        )
        model.fit(X_tr, y_tr)
        p_te = model.predict_proba(X_te)[:, 1]

        win_r = test_df[gross_win_r_col].to_numpy(dtype=np.float64)
        loss_r = test_df[gross_loss_r_col].to_numpy(dtype=np.float64)
        cost_r = test_df[cost_r_col].to_numpy(dtype=np.float64)

        ev_r = p_te * win_r - (1.0 - p_te) * loss_r - cost_r
        take = (p_te >= prob_threshold) & (ev_r >= min_edge_r)

        if realized_r_col and realized_r_col in test_df.columns:
            # Net realized R already includes the trade's own costs; using the
            # planned win/loss R for EV keeps the gate causal (no outcome leak).
            realized_r = test_df[realized_r_col].to_numpy(dtype=np.float64)
        else:
            realized_r = np.where(y_te == 1, win_r, -loss_r) - cost_r
        gated_r = realized_r[take]

        if len(gated_r) > 0:
            cum_r = np.cumsum(gated_r)
            peaks = np.maximum.accumulate(cum_r)
            max_dd_r = float((cum_r - peaks).min())
            exp_r = float(gated_r.mean())
            gated_wr = float(y_te[take].mean())
        else:
            max_dd_r = 0.0
            exp_r = 0.0
            gated_wr = 0.0

        auc = (
            float(roc_auc_score(y_te, p_te))
            if len(np.unique(y_te)) > 1
            else float("nan")
        )
        brier = float(brier_score_loss(y_te, p_te))
        ll = float(log_loss(y_te, np.clip(p_te, 1e-6, 1 - 1e-6), labels=[0, 1]))

        metrics.append(FoldMetrics(
            fold=fold,
            n_test=len(test_df),
            auc=auc,
            brier=brier,
            logloss=ll,
            raw_win_rate=float(y_te.mean()),
            gated_trades=int(take.sum()),
            gated_win_rate=gated_wr,
            net_expectancy_r=exp_r,
            max_drawdown_r=max_dd_r,
        ))

        fold_out = test_df[["exit_bar_idx"] if exit_idx_col in test_df.columns else []].copy()
        fold_out["fold"] = fold
        fold_out["p_meta"] = p_te
        fold_out["ev_r"] = ev_r
        fold_out["take"] = take
        fold_out["y_meta"] = y_te
        fold_out["realized_r"] = realized_r
        oof_records.append(fold_out)

    oof_df = pd.concat(oof_records, ignore_index=True) if oof_records else pd.DataFrame()
    return metrics, oof_df


def calibration_bins(oof_df: pd.DataFrame, n_bins: int = 5) -> pd.DataFrame:
    if oof_df.empty:
        return pd.DataFrame()
    d = oof_df.copy()
    d["bin"] = pd.qcut(d["p_meta"], q=n_bins, duplicates="drop")
    return (
        d.groupby("bin", observed=False)
        .agg(
            count=("y_meta", "count"),
            mean_pred=("p_meta", "mean"),
            realized_wr=("y_meta", "mean"),
            mean_net_r=("realized_r", "mean"),
        )
        .reset_index()
    )

FEATURE_COLS = [
    "ret_1", "mom_5", "mom_20", "vol_10", "vol_30", "atr_14", "range", "vol_change",
]


def fit_meta_model(df: pd.DataFrame, feature_cols: List[str], label_col: str = "y_meta") -> dict:
    from forex.research.quant import fit_logistic

    x = df[feature_cols].to_numpy(dtype=float)
    y = df[label_col].to_numpy(dtype=float)
    model = fit_logistic(x, y)
    model["feature_cols"] = list(feature_cols)
    return model


def latest_feature_row(candles: list[dict]) -> dict | None:
    if not candles or len(candles) < 25:
        return None
    try:
        from forex.research.quant import build_features
        # include_target=False keeps the newest closed bar; the default target
        # column shifts future close in and drops the last row.
        df = build_features(candles, include_target=False)
        if df is None or df.empty:
            return None
        return df.iloc[-1].to_dict()
    except Exception:
        return None


def evaluate_live_meta_gate(
    symbol: str,
    timeframe: str | int,
    feature_row: dict,
    registry_dir: str | None = None,
    model_type: str | None = None,
) -> dict:
    """Score a live signal against the champion meta-model if one is promoted."""
    import os
    from pathlib import Path
    from forex.research.quant import predict_logistic_prob
    import numpy as np

    root = Path(registry_dir or os.environ.get("MODEL_REGISTRY_DIR", "/data/model_registry"))
    sym = str(symbol).upper()
    tf = str(timeframe)
    candidates: list[Path] = []
    if model_type:
        candidates.append(root / f"{sym}_{tf}_{model_type}.json".lower())
    else:
        try:
            candidates.extend(sorted(root.glob(f"{sym}_{tf}_*.json".lower())))
        except Exception:
            pass
    artifact_path = next((p for p in candidates if p.exists()), None)
    if artifact_path is None:
        return {"enabled": False, "allow": True, "reason": "no_champion_model"}
    try:
        import json
        artifact = json.loads(artifact_path.read_text())
        model = artifact.get("model") or {}
        cols = model.get("feature_cols") or artifact.get("feature_cols") or FEATURE_COLS
        if not model.get("coef"):
            return {"enabled": False, "allow": True, "reason": "no_model_weights"}
        x = np.array([[float(feature_row.get(c, 0.0) or 0.0) for c in cols]], dtype=float)
        prob = float(predict_logistic_prob(model, x)[0])
        threshold = float(
            os.environ.get("META_PROB_THRESHOLD")
            or artifact.get("prob_threshold")
            or 0.55
        )
        return {
            "enabled": True,
            "allow": prob >= threshold,
            "prob": prob,
            "threshold": threshold,
            "artifact": str(artifact_path),
        }
    except Exception as exc:  # noqa: BLE001 - fail open to deterministic rules
        return {"enabled": False, "allow": True, "reason": f"meta_gate_error:{type(exc).__name__}"}
