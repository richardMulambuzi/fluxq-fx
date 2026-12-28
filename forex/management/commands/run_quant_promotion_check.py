from __future__ import annotations

import bisect
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.core.management.base import BaseCommand

from forex.research.quant_api import _candles
from forex.research.quant import build_features, walk_forward, promotion_decision
from forex.research.model_policy import DEFAULT_POLICY, evaluate_champion_challenger, evaluate_rollback, load_champion, save_champion


class Command(BaseCommand):
    help = "Run walk-forward and record a promote/block shadow decision."

    def add_arguments(self, parser):
        parser.add_argument("--symbol", default="EURUSD")
        parser.add_argument("--timeframe", default="M5")
        parser.add_argument("--limit", type=int, default=2000)
        parser.add_argument("--train-size", type=int, default=500)
        parser.add_argument("--test-size", type=int, default=100)
        parser.add_argument("--embargo", type=int, default=2)
        parser.add_argument("--model-type", default="ridge")
        parser.add_argument("--strategy-mode", default="smc", help="Backtest strategy mode for meta-label evidence (smc|all|malysian|...)")
        parser.add_argument("--out", default="")
        parser.add_argument("--no-save", action="store_true")
        parser.add_argument("--loop", action="store_true")
        parser.add_argument("--interval-seconds", type=int, default=3600)

    def _tf(self, value):
        v = str(value).strip().upper()
        m = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
        if v in m:
            return m[v]
        try:
            return int(float(v))
        except Exception:
            return 300

    @staticmethod
    def _as_utc(value):
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _normalise_candles(self, raw, symbol: str, tf: int):
        out = []
        for c in raw or []:
            ot = self._as_utc(c.get("open_time", c.get("time")))
            if ot is None:
                continue
            try:
                o, h, l, cl = (float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not all(math.isfinite(v) and v > 0 for v in (o, h, l, cl)) or h < l:
                continue
            out.append({
                "symbol": symbol,
                "timeframe": int(tf),
                "open_time": ot,
                "close_time": ot + timedelta(seconds=int(tf)),
                "open": o, "high": h, "low": l, "close": cl,
                "volume": float(c.get("volume", c.get("volume_ticks", 0)) or 0),
            })
        out.sort(key=lambda b: b["open_time"])
        dedup = []
        for b in out:
            if dedup and dedup[-1]["open_time"] == b["open_time"]:
                dedup[-1] = b
            else:
                dedup.append(b)
        return dedup

    def _meta_label_report(self, raw, opts):
        """Evaluate the meta-label model on real cost-aware backtest fills.

        Every row is an actual signal emitted by the strategy engine on a
        closed bar, matched to the simulated order/fill that followed it and
        its net-of-cost outcome.  Labels are net profitability, not raw next-bar
        direction, and R multiples come from the trade's own bracket and fees.
        """
        try:
            import numpy as np
            import pandas as pd
            from forex.research.meta_label import calibration_bins, purged_walk_forward_eval

            symbol = str(opts["symbol"]).upper()
            tf = self._tf(opts["timeframe"])
            candles = self._normalise_candles(raw, symbol, tf)
            if len(candles) < 200:
                return {"status": "insufficient_data", "rows": int(len(candles))}

            from forex.backtest.engine import BacktestEngine
            from forex.backtest.views import _captured_spreads_for
            from forex.research.cost_model import FeeSchedule
            from forex.research.quant import build_features

            fee = FeeSchedule.from_env()
            captured = _captured_spreads_for(symbol, candles, tf)
            strategy_mode = str(opts.get("strategy_mode") or "smc")
            result = BacktestEngine(strategy_mode=strategy_mode).run(
                candles, symbol, base_timeframe=tf,
                fee_schedule=fee, captured_spreads=captured,
            )
            feat = build_features(candles, include_target=False)
            if feat is None or feat.empty or "open_time" not in feat.columns:
                return {"status": "insufficient_features", "rows": 0}
            feature_cols = [
                c for c in ["ret_1", "mom_5", "mom_20", "vol_10", "vol_30", "atr_14", "range", "vol_change"]
                if c in feat.columns
            ]
            if len(feature_cols) < 3:
                return {"status": "insufficient_features", "rows": int(len(feat))}

            feat_times = [self._as_utc(v) for v in feat["open_time"].tolist()]
            index_by_time = {ts: i for i, ts in enumerate(feat_times) if ts is not None}
            feat_records = feat[feature_cols].to_numpy(dtype=np.float64)

            rows = []
            filled = [t for t in (result.trades or []) if t.get("order_status") == "FILLED" and t.get("outcome") != "unfilled"]
            for tr in filled:
                sig_ts = self._as_utc(tr.get("signal_bar_open_time"))
                if sig_ts is None:
                    close_ts = self._as_utc(tr.get("signal_bar_time"))
                    sig_ts = close_ts - timedelta(seconds=int(tf)) if close_ts else None
                j = index_by_time.get(sig_ts)
                if j is None:
                    if sig_ts is None:
                        continue
                    pos = bisect.bisect_right([x for x in feat_times if x is not None], sig_ts) - 1
                    if pos < 0:
                        continue
                    j = pos
                risk = float(tr.get("risk_usd") or 0.0)
                if risk <= 0:
                    continue
                entry = float(tr.get("requested_price") if tr.get("requested_price") is not None else (tr.get("entry") or 0.0))
                sl = float(tr.get("initial_stop_loss") if tr.get("initial_stop_loss") is not None else (tr.get("stop_loss") or 0.0))
                tp = float(tr.get("take_profit") or 0.0)
                price_risk = abs(entry - sl)
                if price_risk <= 0 or tp <= 0:
                    continue
                planned_win_r = max(0.05, abs(tp - entry) / price_risk)
                realized_r = float(tr.get("pnl") or 0.0) / risk
                cost_r = max(0.0, float(tr.get("cost_usd") or 0.0) / risk)
                exit_ts = self._as_utc(tr.get("exit_time"))
                exit_idx = index_by_time.get(exit_ts)
                if exit_idx is None:
                    pos = bisect.bisect_right([x for x in feat_times if x is not None], exit_ts) - 1 if exit_ts else j + 1
                    exit_idx = max(j + 1, pos)
                row = {c: float(feat_records[j][feature_cols.index(c)]) for c in feature_cols}
                row.update({
                    "y_meta": 1.0 if realized_r > 0 else 0.0,
                    "win_r": float(planned_win_r),
                    "loss_r": 1.0,
                    "cost_r": float(cost_r),
                    "realized_r": float(realized_r),
                    # Row-order indices (trade sequence), not candle-bar indices;
                    # the walk-forward splitter uses these as row coordinates.
                    "signal_row_idx": len(rows),
                    "exit_row_idx": len(rows),
                    "signal_bar_idx": int(j),
                    "exit_bar_idx": int(max(exit_idx, j + 1)),
                })
                rows.append(row)

            unfilled = sum(1 for t in (result.trades or []) if t.get("outcome") == "unfilled")
            if len(rows) < 200:
                return {
                    "status": "insufficient_signal_trades",
                    "rows": int(len(rows)),
                    "filled_trades": int(len(filled)),
                    "unfilled_orders": int(unfilled),
                    "candles": int(len(candles)),
                }

            meta = pd.DataFrame(rows).reset_index(drop=True)
            # Use trade-row order for the split; purge by bar overlap so a
            # trade whose exit bar reaches into the test window is excluded.
            meta["row_idx"] = np.arange(len(meta))
            meta["exit_row_idx"] = meta["row_idx"]
            metrics, oof = purged_walk_forward_eval(
                meta,
                feature_cols=feature_cols,
                label_col="y_meta",
                exit_idx_col="exit_row_idx",
                realized_r_col="realized_r",
                n_splits=4,
                train_min_rows=min(300, max(100, len(meta) // 3)),
                embargo_bars=2,
                prob_threshold=0.55,
                min_edge_r=0.0,
            )
            bins = calibration_bins(oof, n_bins=4) if not oof.empty else pd.DataFrame()
            folds = [m.__dict__ for m in metrics]
            agg = self._aggregate_meta_folds(folds, oof)
            model = None
            try:
                from forex.research.meta_label import fit_meta_model
                # Deployment refit on all validated rows; the promotion gate
                # uses only out-of-fold walk-forward metrics above.
                model = fit_meta_model(meta, feature_cols)
            except Exception:
                model = None
            return {
                "status": "ok",
                "rows": int(len(meta)),
                "filled_trades": int(len(filled)),
                "unfilled_orders": int(unfilled),
                "feature_cols": feature_cols,
                "folds": folds,
                "aggregate": agg,
                "model": model,
                "oof_count": int(len(oof)),
                "calibration_bins": bins.to_dict(orient="records") if not bins.empty else [],
                "cost_source": "captured_ticks" if captured else "fee_schedule",
                "captured_spread_points": int(len(captured)),
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": type(exc).__name__}

    def _aggregate_meta_folds(self, folds, oof):
        if not folds:
            return {"sample_size": 0, "gated_trades": 0, "trade_coverage_ratio": 0.0, "net_expectancy_r": 0.0, "brier": 1.0, "logloss": 999.0, "max_drawdown_r": 0.0, "calibration_slope": 1.0}
        sample = sum(int(f.get("n_test", 0)) for f in folds)
        gated = sum(int(f.get("gated_trades", 0)) for f in folds)
        # expectancy weighted by gated trades; fallback to mean
        if gated > 0:
            exp = sum(float(f.get("net_expectancy_r", 0.0)) * int(f.get("gated_trades", 0)) for f in folds) / gated
        else:
            exp = float(sum(float(f.get("net_expectancy_r", 0.0)) for f in folds) / len(folds))
        brier = float(sum(float(f.get("brier", 1.0)) for f in folds) / len(folds))
        logloss = float(sum(float(f.get("logloss", 999.0)) for f in folds) / len(folds))
        max_dd = min(float(f.get("max_drawdown_r", 0.0)) for f in folds)  # most negative
        slope = 1.0
        try:
            if oof is not None and not oof.empty and "p_meta" in oof.columns and "y_meta" in oof.columns:
                # simple calibration slope proxy: cov(p,y)/var(p)
                p = oof["p_meta"].astype(float)
                y = oof["y_meta"].astype(float)
                var = float(((p - p.mean()) ** 2).mean())
                if var > 1e-9:
                    slope = float(((p - p.mean()) * (y - y.mean())).mean() / var)
        except Exception:
            slope = 1.0
        return {
            "sample_size": int(sample),
            "gated_trades": int(gated),
            "trade_coverage_ratio": float(gated / sample) if sample > 0 else 0.0,
            "net_expectancy_r": float(exp),
            "brier": brier,
            "logloss": logloss,
            "max_drawdown_r": float(max_dd),
            "calibration_slope": float(slope),
        }

    def _champion_path(self, opts):
        root = Path(os.environ.get("MODEL_REGISTRY_DIR", "/data/model_registry"))
        key = f"{str(opts['symbol']).upper()}_{str(opts['timeframe'])}_{str(opts['model_type'])}".lower()
        return root / f"{key}.json"

    def _model_promotion(self, opts, meta):
        policy = DEFAULT_POLICY
        champion_path = self._champion_path(opts)
        champion = load_champion(champion_path)
        challenger = (meta or {}).get("aggregate") if isinstance(meta, dict) else None
        cc = evaluate_champion_challenger((champion or {}).get("metrics"), challenger, policy)
        # shadow "live" proxy uses challenger aggregate; no real live fills wired here
        rollback = evaluate_rollback(challenger, (champion or {}).get("metrics"), policy)
        status = "BLOCKED"
        reasons = list(cc.get("reasons") or [])
        if rollback.get("rollback"):
            status = "BLOCKED"
            reasons = reasons + [f"rollback:{r}" for r in (rollback.get("reasons") or [])]
        elif cc.get("promote"):
            status = "PROMOTED"
            artifact = {
                "schema_version": policy.get("schema_version"),
                "pipeline": policy.get("pipeline"),
                "symbol": str(opts["symbol"]).upper(),
                "timeframe": str(opts["timeframe"]),
                "model_type": str(opts["model_type"]),
                "promoted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "metrics": challenger,
                "model": (meta or {}).get("model") if isinstance(meta, dict) else None,
                "feature_cols": (meta or {}).get("feature_cols") if isinstance(meta, dict) else None,
                "prob_threshold": float(os.environ.get("META_PROB_THRESHOLD", "0.55")),
                "decision": cc,
            }
            try:
                save_champion(champion_path, artifact)
                cc["artifact_path"] = str(champion_path)
            except Exception as exc:  # noqa: BLE001
                status = "BLOCKED"
                reasons.append(f"artifact_save:{type(exc).__name__}")
        return {"status": status, "champion_challenger": cc, "rollback": rollback, "champion_present": bool(champion), "reasons": reasons}

    def _save(self, opts, status, decision=None, overall=None, payload=None, accuracy=None, n=None):
        if opts["no_save"]:
            return None
        from forex.models import QuantModelRun
        row = QuantModelRun.objects.create(
            symbol=str(opts["symbol"]).upper(),
            timeframe=str(opts["timeframe"]),
            model_type=str(opts["model_type"]),
            status=status,
            accuracy=accuracy,
            n=n,
            promote=bool((decision or {}).get("promote")),
            reasons=(decision or {}).get("reasons") or [],
            metrics=payload or {},
        )
        return row

    def _run_once(self, opts):
        tf = self._tf(opts["timeframe"])
        payload = {
            "symbol": str(opts["symbol"]).upper(),
            "timeframe": str(opts["timeframe"]),
            "model_type": opts["model_type"],
        }
        try:
            raw = _candles(opts["symbol"], tf, opts["limit"])
            # Normalise provider rows (epoch `time`) to clean candles with
            # `open_time` so the data-quality gate can actually validate them.
            candles = self._normalise_candles(raw, str(opts["symbol"]).upper(), tf)
            rows = len(candles)
            df = build_features(candles) if rows >= 120 else None
            if df is None or len(df) < 120:
                decision = {"promote": False, "reasons": ["insufficient_data"], "observed": {"n": 0}}
                payload.update({"decision": decision, "overall": {"n": 0}, "rows": rows})
                row = self._save(opts, "BLOCKED", decision=decision, payload=payload, n=0)
                if row is not None:
                    payload["registry_id"] = row.id
                    payload["status"] = row.status
            else:
                wf = walk_forward(
                    df,
                    target="target_ret_1",
                    train_size=opts["train_size"],
                    test_size=opts["test_size"],
                    embargo=opts["embargo"],
                    model_type=opts["model_type"],
                )
                decision = promotion_decision(wf)
                overall = wf.get("overall") or {}
                meta = self._meta_label_report(candles, opts)
                policy_decision = self._model_promotion(opts, meta)
                reasons = list(decision.get("reasons") or [])
                reasons.extend(policy_decision.get("reasons") or [])
                promote = bool(decision.get("promote")) and policy_decision.get("status") == "PROMOTED"
                if not bool(decision.get("promote")):
                    reasons = list(decision.get("reasons") or []) + policy_decision.get("reasons") or []
                decision = {**decision, "promote": promote, "reasons": reasons, "policy": policy_decision}
                payload.update({
                    "decision": decision,
                    "overall": overall,
                    "statistics": wf.get("statistics"),
                    "probability": wf.get("probability"),
                    "data_quality": wf.get("data_quality"),
                    "meta_label": meta,
                    "policy_decision": policy_decision,
                    "rows": rows,
                })
                row = self._save(
                    opts,
                    "PROMOTED" if promote else "BLOCKED",
                    decision=decision,
                    overall=overall,
                    payload=payload,
                    accuracy=overall.get("directional_accuracy"),
                    n=overall.get("n"),
                )
                if row is not None:
                    payload["registry_id"] = row.id
                    payload["status"] = row.status
        except Exception as exc:  # noqa: BLE001 - shadow loop must survive data/provider failures
            decision = {"promote": False, "reasons": [f"error:{type(exc).__name__}"]}
            payload.update({"decision": decision, "error": type(exc).__name__})
            row = self._save(opts, "BLOCKED", decision=decision, payload=payload, n=0)
            if row is not None:
                payload["registry_id"] = row.id
                payload["status"] = row.status
        text = json.dumps(payload, indent=2, default=str)
        self.stdout.write(text)
        self.stdout.flush()
        if opts["out"]:
            p = Path(opts["out"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return payload

    def handle(self, *args, **opts):
        interval = max(60, int(opts.get("interval_seconds") or 3600))
        while True:
            self._run_once(opts)
            if not opts.get("loop"):
                break
            time.sleep(interval)
