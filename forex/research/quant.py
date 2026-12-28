from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


def _as_frame(candles) -> pd.DataFrame:
    if candles is None:
        return pd.DataFrame()
    if isinstance(candles, pd.DataFrame):
        df = candles.copy()
    elif len(candles) == 0:
        return pd.DataFrame()
    else:
        df = pd.DataFrame(candles).copy()
    try:
        from forex.research.preprocessing import clean_candles
        return clean_candles(df)
    except Exception:
        for col in ("open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        if "time" in df.columns:
            df["time"] = pd.to_numeric(df["time"], errors="coerce")
        return df.dropna(subset=["close"]).reset_index(drop=True)


def build_features(candles: list[dict], include_target: bool = True) -> pd.DataFrame:
    df = _as_frame(candles)
    if df.empty:
        return df
    close = df["close"]
    ret = close.pct_change()
    logret = np.log(close).diff()
    df["ret_1"] = ret
    df["logret_1"] = logret
    df["mom_5"] = close.pct_change(5)
    df["mom_20"] = close.pct_change(20)
    sma5 = close.rolling(5).mean()
    sma20 = close.rolling(20).mean()
    df["sma_ratio_5_20"] = (sma5 / sma20) - 1.0
    df["vol_10"] = ret.rolling(10).std()
    df["vol_30"] = ret.rolling(30).std()
    tr = (df["high"] - df["low"]) if {"high", "low"}.issubset(df.columns) else close.diff().abs()
    df["atr_14"] = tr.rolling(14).mean() / close
    df["range"] = ((df["high"] - df["low"]) / close) if {"high", "low"}.issubset(df.columns) else 0.0
    if "volume" in df.columns:
        v = df["volume"].replace(0, np.nan)
        df["vol_change"] = v.pct_change().fillna(0.0)
    else:
        df["vol_change"] = 0.0
    if include_target:
        df["target_ret_1"] = close.pct_change().shift(-1)
        df["target_up"] = (df["target_ret_1"] > 0).astype(float)
    df = df.replace([np.inf, -np.inf], np.nan).dropna().reset_index(drop=True)
    return df


FEATURE_COLS = [
    "ret_1", "logret_1", "mom_5", "mom_20", "sma_ratio_5_20",
    "vol_10", "vol_30", "atr_14", "range", "vol_change",
]


def _xy(df: pd.DataFrame, target: str):
    cols = [c for c in FEATURE_COLS if c in df.columns]
    x = df[cols].astype(float).to_numpy()
    y = df[target].astype(float).to_numpy()
    return x, y, cols


def fit_ridge(x: np.ndarray, y: np.ndarray, alpha: float = 1.0):
    if len(x) == 0:
        return {"coef": [], "intercept": 0.0}
    x_mu = x.mean(axis=0)
    x_sd = x.std(axis=0)
    x_sd = np.where(x_sd == 0, 1.0, x_sd)
    xs = (x - x_mu) / x_sd
    y_mu = y.mean()
    yc = y - y_mu
    xtx = xs.T @ xs
    reg = alpha * np.eye(xtx.shape[0])
    coef = np.linalg.solve(xtx + reg, xs.T @ yc)
    return {"coef": coef.tolist(), "intercept": float(y_mu), "x_mu": x_mu.tolist(), "x_sd": x_sd.tolist()}


def predict_linear(model: dict, x: np.ndarray) -> np.ndarray:
    coef = np.array(model.get("coef") or [])
    if len(x) == 0 or coef.size == 0:
        return np.zeros(len(x))
    x_mu = np.array(model.get("x_mu") or np.zeros(x.shape[1]))
    x_sd = np.array(model.get("x_sd") or np.ones(x.shape[1]))
    x_sd = np.where(x_sd == 0, 1.0, x_sd)
    xs = (x - x_mu) / x_sd
    return xs @ coef + float(model.get("intercept", 0.0))


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-z))


def fit_logistic(x: np.ndarray, y: np.ndarray, lr: float = 0.1, steps: int = 300, l2: float = 0.01) -> dict:
    y01 = (y > 0).astype(float)
    x_mu = x.mean(axis=0)
    x_sd = x.std(axis=0)
    x_sd = np.where(x_sd == 0, 1.0, x_sd)
    xs = (x - x_mu) / x_sd
    w = np.zeros(xs.shape[1])
    b = 0.0
    n = max(1, len(y01))
    for _ in range(max(1, int(steps))):
        p = _sigmoid(xs @ w + b)
        err = p - y01
        w -= lr * ((xs.T @ err) / n + l2 * w)
        b -= lr * float(np.mean(err))
    return {"coef": w.tolist(), "intercept": b, "x_mu": x_mu.tolist(), "x_sd": x_sd.tolist()}


def predict_logistic_prob(model: dict, x: np.ndarray) -> np.ndarray:
    coef = np.array(model.get("coef") or [])
    if len(x) == 0 or coef.size == 0:
        return np.full(len(x), 0.5)
    x_mu = np.array(model.get("x_mu") or np.zeros(x.shape[1]))
    x_sd = np.array(model.get("x_sd") or np.ones(x.shape[1]))
    x_sd = np.where(x_sd == 0, 1.0, x_sd)
    xs = (x - x_mu) / x_sd
    return _sigmoid(xs @ coef + float(model.get("intercept", 0.0)))


def _scale_fit(x: np.ndarray):
    mu = x.mean(axis=0)
    sd = x.std(axis=0)
    sd = np.where(sd == 0, 1.0, sd)
    return mu, sd, (x - mu) / sd


def _scale_apply(x: np.ndarray, mu, sd):
    sd = np.where(sd == 0, 1.0, sd)
    return (x - mu) / sd


def fit_model(x: np.ndarray, y: np.ndarray, model_type: str = "ridge", alpha: float = 1.0):
    mt = (model_type or "ridge").lower()
    if mt == "logistic":
        return ("logistic", fit_logistic(x, y))
    if mt == "ridge":
        return ("ridge", fit_ridge(x, y, alpha=alpha))
    if mt in {"random_forest", "rf"}:
        from sklearn.ensemble import RandomForestRegressor
        mu, sd, xs = _scale_fit(x)
        m = RandomForestRegressor(n_estimators=120, max_depth=4, min_samples_leaf=10, random_state=42, n_jobs=1)
        m.fit(xs, y)
        return ("random_forest", {"sk": m, "mu": mu, "sd": sd})
    if mt == "lightgbm":
        import lightgbm as lgb
        mu, sd, xs = _scale_fit(x)
        m = lgb.LGBMRegressor(n_estimators=200, learning_rate=0.05, max_depth=3, num_leaves=15, subsample=0.8, colsample_bytree=0.8, random_state=42, verbosity=-1)
        m.fit(xs, y)
        return ("lightgbm", {"sk": m, "mu": mu, "sd": sd})
    if mt == "xgboost":
        from xgboost import XGBRegressor
        mu, sd, xs = _scale_fit(x)
        m = XGBRegressor(n_estimators=200, learning_rate=0.05, max_depth=3, subsample=0.8, colsample_bytree=0.8, objective="reg:squarederror", random_state=42, n_jobs=1, verbosity=0)
        m.fit(xs, y)
        return ("xgboost", {"sk": m, "mu": mu, "sd": sd})
    if mt in {"mlp", "cnn", "rnn", "lstm", "transformer"}:
        import torch
        import torch.nn as nn
        mu, sd, xs = _scale_fit(x)
        xt = torch.tensor(xs, dtype=torch.float32)
        yt = torch.tensor(y.reshape(-1, 1), dtype=torch.float32)
        nfeat = xs.shape[1]
        if mt == "mlp":
            net = nn.Sequential(nn.Linear(nfeat, 32), nn.ReLU(), nn.Linear(32, 16), nn.ReLU(), nn.Linear(16, 1))
            inp = xt
        elif mt == "cnn":
            class C(nn.Module):
                def __init__(self):
                    super().__init__()
                    self.c1 = nn.Conv1d(1, 8, kernel_size=3, padding=1)
                    self.c2 = nn.Conv1d(8, 8, kernel_size=3, padding=1)
                    self.head = nn.Linear(8 * nfeat, 1)
                def forward(self, z):
                    z = z.unsqueeze(1)
                    z = torch.relu(self.c1(z))
                    z = torch.relu(self.c2(z))
                    return self.head(z.flatten(1))
            net = C(); inp = xt
        elif mt in {"rnn","lstm"}:
            class R(nn.Module):
                def __init__(self):
                    super().__init__()
                    self.r = nn.LSTM(1, 16, batch_first=True) if mt == "lstm" else nn.RNN(1, 16, batch_first=True)
                    self.head = nn.Linear(16, 1)
                def forward(self, z):
                    z = z.unsqueeze(-1)
                    out,_ = self.r(z)
                    return self.head(out[:, -1, :])
            net = R(); inp = xt
        else:
            class T(nn.Module):
                def __init__(self):
                    super().__init__()
                    self.inp = nn.Linear(1, 16)
                    layer = nn.TransformerEncoderLayer(d_model=16, nhead=4, dim_feedforward=32, batch_first=True, dropout=0.0)
                    self.enc = nn.TransformerEncoder(layer, num_layers=1)
                    self.head = nn.Linear(16, 1)
                def forward(self, z):
                    z = self.inp(z.unsqueeze(-1))
                    z = self.enc(z)
                    return self.head(z[:, -1, :])
            net = T(); inp = xt
        opt = torch.optim.Adam(net.parameters(), lr=0.01)
        loss_fn = nn.MSELoss()
        net.train()
        for _ in range(80):
            opt.zero_grad()
            loss = loss_fn(net(inp), yt)
            loss.backward()
            opt.step()
        return (mt, {"torch": net, "mu": mu, "sd": sd, "nfeat": nfeat})
    raise ValueError(f"unknown model_type: {model_type}")


def predict_model(model, x: np.ndarray) -> np.ndarray:
    mt, m = model
    if mt == "ridge":
        return predict_linear(m, x)
    if mt == "logistic":
        p = predict_logistic_prob(m, x)
        return (p - 0.5)
    if mt in {"random_forest", "lightgbm", "xgboost"}:
        xs = _scale_apply(x, m["mu"], m["sd"])
        return np.asarray(m["sk"].predict(xs), dtype=float)
    if mt in {"mlp", "cnn", "rnn", "lstm", "transformer"}:
        import torch
        net = m["torch"]
        xs = _scale_apply(x, m["mu"], m["sd"])
        xt = torch.tensor(xs, dtype=torch.float32)
        net.eval()
        with torch.no_grad():
            return net(xt).detach().numpy().reshape(-1)
    raise ValueError(f"unknown model_type: {mt}")


def confidence_interval_proportion(successes: int, n: int, z: float = 1.96) -> dict:
    if n <= 0:
        return {"low": 0.0, "high": 0.0, "level": 0.95}
    p = successes / n
    se = math.sqrt(max(p * (1 - p), 0.0) / n)
    return {"low": round(max(0.0, p - z * se), 6), "high": round(min(1.0, p + z * se), 6), "level": 0.95}


def confidence_interval_mean(values: np.ndarray, z: float = 1.96) -> dict:
    n = len(values)
    if n == 0:
        return {"mean": 0.0, "low": 0.0, "high": 0.0, "level": 0.95}
    mean = float(np.mean(values))
    sd = float(np.std(values, ddof=1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 0 else 0.0
    return {"mean": round(mean, 10), "low": round(mean - z * se, 10), "high": round(mean + z * se, 10), "level": 0.95}


def binomial_test_accuracy(successes: int, n: int, p0: float = 0.5) -> dict:
    if n <= 0:
        return {"successes": 0, "n": 0, "p0": p0, "z": 0.0, "p_value_two_sided": 1.0, "verdict": "insufficient_data"}
    p_hat = successes / n
    se = math.sqrt(p0 * (1 - p0) / n)
    z = (p_hat - p0) / se if se > 0 else 0.0
    cdf = 0.5 * (1 + math.erf(abs(z) / math.sqrt(2)))
    p_value = max(0.0, min(1.0, 2 * (1 - cdf)))
    verdict = "edge_detected" if p_value <= 0.05 and p_hat > p0 else "inconclusive"
    return {"successes": int(successes), "n": int(n), "p0": p0, "observed_accuracy": round(p_hat, 6), "z": round(z, 6), "p_value_two_sided": round(p_value, 6), "verdict": verdict}


def probability_summary(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    if len(y_true) == 0:
        return {"n": 0}
    up = y_true > 0
    down = y_true < 0
    pred_up = y_pred > 0
    pred_down = y_pred < 0
    n = len(y_true)
    p_up = float(np.mean(up))
    p_down = float(np.mean(down))
    p_up_given_pred_up = float(np.mean(up[pred_up])) if np.any(pred_up) else 0.0
    p_up_given_pred_down = float(np.mean(up[pred_down])) if np.any(pred_down) else 0.0
    p_down_given_pred_down = float(np.mean(down[pred_down])) if np.any(pred_down) else 0.0
    p_down_given_pred_up = float(np.mean(down[pred_up])) if np.any(pred_up) else 0.0
    return {
        "n": int(n),
        "events": {"up": "next_return > 0", "down": "next_return < 0", "pred_up": "model_prediction > 0", "pred_down": "model_prediction < 0"},
        "p_up": round(p_up, 6),
        "p_down": round(p_down, 6),
        "p_up_given_pred_up": round(p_up_given_pred_up, 6),
        "p_up_given_pred_down": round(p_up_given_pred_down, 6),
        "p_down_given_pred_down": round(p_down_given_pred_down, 6),
        "p_down_given_pred_up": round(p_down_given_pred_up, 6),
    }


def sampling_bias_report(df: pd.DataFrame, folds: list[dict], train_size: int, test_size: int) -> dict:
    n = len(df)
    tested = sum(int(f.get("n", 0)) for f in folds)
    coverage = (tested / n) if n else 0.0
    regime_counts = {}
    if "vol_10" in df.columns and n:
        v = df["vol_10"].dropna()
        if len(v):
            q33, q66 = float(v.quantile(0.33)), float(v.quantile(0.66))
            last = df["vol_10"]
            regime_counts = {
                "low_vol": int((last <= q33).sum()),
                "mid_vol": int(((last > q33) & (last <= q66)).sum()),
                "high_vol": int((last > q66).sum()),
            }
    dominant = max(regime_counts, key=regime_counts.get) if regime_counts else None
    dominant_share = (regime_counts.get(dominant, 0) / n) if dominant and n else 0.0
    return {
        "rows": int(n),
        "folds": len(folds),
        "train_size": int(train_size),
        "test_size": int(test_size),
        "tested_rows": int(tested),
        "tested_coverage": round(coverage, 6),
        "lookahead_protection": "target uses next-bar return shifted forward; walk-forward trains only on past fold window",
        "regime_counts": regime_counts,
        "dominant_regime": dominant,
        "dominant_regime_share": round(dominant_share, 6),
        "warnings": [w for w in [
            "small_sample" if n < 300 else None,
            "low_test_coverage" if coverage < 0.2 else None,
            "regime_concentration" if dominant_share > 0.6 else None,
            "no_walk_forward_folds" if not folds else None,
        ] if w],
    }


def classification_metrics(y_true_up: np.ndarray, y_pred_up: np.ndarray) -> dict:
    yt = np.asarray(y_true_up).astype(bool)
    yp = np.asarray(y_pred_up).astype(bool)
    tp = int(np.sum(yt & yp))
    tn = int(np.sum((~yt) & (~yp)))
    fp = int(np.sum((~yt) & yp))
    fn = int(np.sum(yt & (~yp)))
    n = max(1, len(yt))
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    accuracy = (tp + tn) / n
    return {
        "n": int(len(yt)),
        "confusion_matrix": {"tp": tp, "tn": tn, "fp": fp, "fn": fn},
        "accuracy": round(accuracy, 6),
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
    }


def score_direction(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    if len(y_true) == 0:
        return {"n": 0, "directional_accuracy": 0.0, "mse": 0.0, "ic": 0.0, "confidence_interval_95": {"low": 0.0, "high": 0.0, "level": 0.95}, "hypothesis_test": {"verdict": "insufficient_data"}, "classification": {}}
    mse = float(np.mean((y_true - y_pred) ** 2))
    hits = int(np.sum((np.sign(y_true) == np.sign(y_pred)).astype(int)))
    n = int(len(y_true))
    hit = hits / n
    if len(y_true) < 3 or np.std(y_true) == 0 or np.std(y_pred) == 0:
        ic = 0.0
    else:
        ic = float(np.corrcoef(y_true, y_pred)[0, 1])
    cls = classification_metrics(y_true > 0, y_pred > 0)
    return {
        "n": n,
        "directional_accuracy": round(hit, 6),
        "mse": round(mse, 10),
        "ic": round(ic, 6),
        "confidence_interval_95": confidence_interval_proportion(hits, n),
        "hypothesis_test": binomial_test_accuracy(hits, n, 0.5),
        "classification": cls,
    }


def walk_forward(df: pd.DataFrame, target: str = "target_ret_1", train_size: int = 200, test_size: int = 50, alpha: float = 1.0, embargo: int = 1, model_type: str = "ridge") -> dict:
    x, y, cols = _xy(df, target)
    folds = []
    preds_all = []
    actual_all = []
    i = 0
    start = 0
    gap = max(0, int(embargo))
    while start + train_size + gap + test_size <= len(x):
        x_train, y_train = x[start:start + train_size], y[start:start + train_size]
        test_start = start + train_size + gap
        x_test, y_test = x[test_start:test_start + test_size], y[test_start:test_start + test_size]
        model = fit_model(x_train, y_train, model_type=model_type, alpha=alpha)
        pred = predict_model(model, x_test)
        fold = score_direction(y_test, pred)
        fold["fold"] = i
        fold["train_start"] = start
        fold["test_start"] = test_start
        fold["embargo"] = gap
        folds.append(fold)
        preds_all.extend(pred.tolist())
        actual_all.extend(y_test.tolist())
        i += 1
        start += test_size
    actual = np.asarray(actual_all, dtype=float)
    pred = np.asarray(preds_all, dtype=float)
    overall = score_direction(actual, pred) if len(actual) else {"n": 0, "directional_accuracy": 0.0, "mse": 0.0, "ic": 0.0}
    prob = probability_summary(actual, pred)
    n = len(actual)
    k = int(((actual > 0) == (pred > 0)).sum()) if n else 0
    data_quality = {"suspect_artifact": False, "warnings": [], "qa": {}}
    try:
        from forex.research.data_qa import evaluate_candles
        qa = evaluate_candles(df)
        data_quality["qa"] = qa
        if not qa.get("ok"):
            data_quality["suspect_artifact"] = True
            data_quality["warnings"].extend([f"qa:{i}" for i in qa.get("issues", [])])
    except Exception:
        pass
    if len(df) > 200 and "ret_1" in df.columns and "target_ret_1" in df.columns:
        a = df["ret_1"].dropna()
        b = df["target_ret_1"].dropna()
        m = min(len(a), len(b))
        if m > 200:
            c = float(np.corrcoef(a.iloc[:m], b.iloc[:m])[0,1]) if np.std(a.iloc[:m]) and np.std(b.iloc[:m]) else 0.0
            if abs(c) > 0.9:
                data_quality["suspect_artifact"] = True
                data_quality["warnings"].append(f"suspicious_ret_target_correlation:{round(c,4)}")
            flips = float(np.mean(np.sign(a.iloc[1:m].values) != np.sign(a.iloc[:m-1].values))) if m > 3 else 0.0
            if flips > 0.8:
                data_quality["suspect_artifact"] = True
                data_quality["warnings"].append(f"high_sign_flip_rate:{round(flips,4)}")
    stats = {
        "directional_accuracy_ci95": confidence_interval_proportion(k, n),
        "expectancy_return_ci95": confidence_interval_mean(actual),
        "accuracy_test_vs_p0_0_5": binomial_test_accuracy(k, n, p0=0.5),
        "sampling_bias": sampling_bias_report(df, folds, train_size, test_size),
        "validation_notes": [
            "Walk-forward folds are out-of-sample by time order; do not reshuffle.",
            "Historical frequencies are not stationary regimes; revalidate on new data.",
            "Multiple testing/parameter search inflates performance; use deflated Sharpe or holdout before promotion.",
            "Tail risk: inspect max drawdown and worst fold, not only mean expectancy.",
            "Purge/embargo overlapping labels when horizons overlap; avoid lookahead leakage.",
            "Benchmark complex models against ridge/GBDT/HAR-RV baselines before promotion.",
            "Judge signals after spreads, commissions, slippage, and rejects.",
            "Keep research/training separate from live execution; risk gates must be deterministic."
        ],
    }
    return {"target": target, "features": cols, "model_type": model_type, "embargo": gap, "folds": folds, "overall": overall, "probability": prob, "statistics": stats, "data_quality": data_quality}


def realized_vol(returns: pd.Series, window: int = 20) -> pd.Series:
    return returns.rolling(window).std() * math.sqrt(252)


def zscore_anomalies(values: np.ndarray, threshold: float = 3.0) -> dict:
    v = np.asarray(values, dtype=float)
    if len(v) == 0:
        return {"n": 0, "anomaly_idx": [], "threshold": threshold}
    mu = float(np.mean(v))
    sd = float(np.std(v))
    if sd == 0:
        return {"n": int(len(v)), "anomaly_idx": [], "threshold": threshold, "mean": mu, "std": sd}
    z = (v - mu) / sd
    idx = np.where(np.abs(z) > float(threshold))[0].tolist()
    return {"n": int(len(v)), "anomaly_count": len(idx), "anomaly_idx": idx[:200], "threshold": float(threshold), "mean": round(mu, 10), "std": round(sd, 10)}


def kmeans_1d(values: np.ndarray, k: int = 3, steps: int = 30) -> dict:
    v = np.asarray(values, dtype=float)
    if len(v) == 0:
        return {"k": k, "centers": [], "labels": []}
    k = max(1, min(int(k), len(v)))
    centers = np.quantile(v, np.linspace(0, 1, k))
    labels = np.zeros(len(v), dtype=int)
    for _ in range(max(1, int(steps))):
        d = np.abs(v[:, None] - centers[None, :])
        labels = d.argmin(axis=1)
        new = centers.copy()
        for i in range(k):
            m = v[labels == i]
            if len(m):
                new[i] = float(np.mean(m))
        if np.allclose(new, centers):
            centers = new
            break
        centers = new
    return {"k": k, "centers": [round(float(c), 10) for c in centers], "labels": labels.tolist()}


def promotion_decision(wf: dict, min_n: int = 200, min_accuracy: float = 0.52, max_p_value: float = 0.05) -> dict:
    overall = wf.get("overall") or {}
    stats = wf.get("statistics") or {}
    dq = wf.get("data_quality") or {}
    n = int(overall.get("n") or 0)
    acc = float(overall.get("directional_accuracy") or 0.0)
    p = ((stats.get("accuracy_test_vs_p0_0_5") or {}).get("p_value_two_sided"))
    pval = float(p) if p is not None else 1.0
    reasons = []
    if dq.get("suspect_artifact"):
        reasons.append("suspect_data_artifact")
    if n < min_n:
        reasons.append("insufficient_oos_samples")
    if acc < min_accuracy:
        reasons.append("accuracy_below_threshold")
    if pval > max_p_value:
        reasons.append("not_statistically_significant_vs_0_5")
    promote = len(reasons) == 0
    return {
        "promote": promote,
        "reasons": reasons,
        "criteria": {"min_n": min_n, "min_accuracy": min_accuracy, "max_p_value": max_p_value},
        "observed": {"n": n, "directional_accuracy": round(acc, 6), "p_value_two_sided": round(pval, 6)},
        "note": "Promotion requires OOS walk-forward evidence only; never promote on in-sample or suspect data.",
    }


def regime_from_vol(df: pd.DataFrame) -> dict:
    if df.empty or "vol_10" not in df.columns:
        return {"regime": "unknown", "reason": "no data"}
    v = df["vol_10"].dropna()
    if v.empty:
        return {"regime": "unknown", "reason": "no vol"}
    cur = float(v.iloc[-1])
    q33 = float(v.quantile(0.33))
    q66 = float(v.quantile(0.66))
    if cur <= q33:
        regime = "low_vol"
    elif cur <= q66:
        regime = "mid_vol"
    else:
        regime = "high_vol"
    return {"regime": regime, "vol_10": round(cur, 8), "q33": round(q33, 8), "q66": round(q66, 8)}


def latest_signal_score(df: pd.DataFrame, alpha: float = 1.0) -> dict:
    if len(df) < 120:
        return {"ok": False, "reason": "not enough rows", "rows": int(len(df))}
    x, y, cols = _xy(df, "target_ret_1")
    if len(x) < 120:
        return {"ok": False, "reason": "not enough feature rows", "rows": int(len(x))}
    model = fit_ridge(x[:-1], y[:-1], alpha=alpha)
    pred = float(predict_linear(model, x[-1:])[0])
    regime = regime_from_vol(df)
    side = "BUY" if pred > 0 else "SELL" if pred < 0 else "FLAT"
    confidence = min(1.0, abs(pred) / (float(np.std(y[:-1])) + 1e-9))
    train_pred = predict_linear(model, x[:-1])
    train_actual = y[:-1]
    prob = probability_summary(train_actual, train_pred)
    k = int(((train_actual > 0) == (train_pred > 0)).sum())
    n = int(len(train_actual))
    stats = {
        "directional_accuracy_ci95": confidence_interval_proportion(k, n),
        "mean_return_ci95": confidence_interval_mean(train_actual),
        "accuracy_test_vs_p0_0_5": binomial_test_accuracy(k, n, p0=0.5),
        "note": "probability/stats computed on model training window (in-sample), not out-of-sample performance.",
    }
    data_quality = {"suspect_artifact": False, "warnings": [], "qa": {}}
    try:
        from forex.research.data_qa import evaluate_candles
        qa = evaluate_candles(df)
        data_quality["qa"] = qa
        if not qa.get("ok"):
            data_quality["suspect_artifact"] = True
            data_quality["warnings"].extend([f"qa:{i}" for i in qa.get("issues", [])])
    except Exception:
        pass
    if len(df) > 200 and "ret_1" in df.columns and "target_ret_1" in df.columns:
        a = df["ret_1"].dropna(); b = df["target_ret_1"].dropna(); m = min(len(a), len(b))
        if m > 200:
            c = float(np.corrcoef(a.iloc[:m], b.iloc[:m])[0,1]) if np.std(a.iloc[:m]) and np.std(b.iloc[:m]) else 0.0
            if abs(c) > 0.9:
                data_quality["suspect_artifact"] = True; data_quality["warnings"].append(f"suspicious_ret_target_correlation:{round(c,4)}")
            flips = float(np.mean(np.sign(a.iloc[1:m].values) != np.sign(a.iloc[:m-1].values))) if m > 3 else 0.0
            if flips > 0.8:
                data_quality["suspect_artifact"] = True; data_quality["warnings"].append(f"high_sign_flip_rate:{round(flips,4)}")
    return {
        "ok": True,
        "side": side,
        "predicted_return": pred,
        "confidence": round(float(confidence), 6),
        "regime": regime,
        "features": cols,
        "rows": int(len(df)),
        "probability": prob,
        "statistics": stats,
        "data_quality": data_quality,
    }


def ml_capabilities() -> dict:
    caps = {"numpy": True, "pandas": True, "sklearn": False, "lightgbm": False, "xgboost": False, "torch": False}
    errors = {}
    try:
        import sklearn  # noqa: F401
        caps["sklearn"] = True
    except Exception as e:
        errors["sklearn"] = str(e)
    try:
        import lightgbm  # noqa: F401
        caps["lightgbm"] = True
    except Exception as e:
        errors["lightgbm"] = str(e)
    try:
        import xgboost  # noqa: F401
        caps["xgboost"] = True
    except Exception as e:
        errors["xgboost"] = str(e)
    try:
        import torch  # noqa: F401
        caps["torch"] = True
    except Exception as e:
        errors["torch"] = str(e)
    available = ["ridge", "logistic"] + [m for m in ["random_forest"] if caps["sklearn"]] + [m for m in ["lightgbm"] if caps["lightgbm"]] + [m for m in ["xgboost"] if caps["xgboost"]] + [m for m in ["mlp","cnn","rnn","lstm","transformer"] if caps["torch"]]
    return {"capabilities": caps, "available_model_types": available, "errors": errors}
