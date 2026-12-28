from __future__ import annotations

from unittest import TestCase

import numpy as np
import pandas as pd

from forex.research.meta_label import calibration_bins, purged_walk_forward_eval


def _dataset(rows=400):
    rng = np.random.default_rng(7)
    x1 = rng.normal(size=rows)
    x2 = rng.normal(size=rows)
    cost_r = np.full(rows, 0.05)
    win_r = np.full(rows, 1.8)
    loss_r = np.full(rows, 1.0)
    edge = 0.5 + 0.25 * x1
    y = (rng.random(rows) < edge).astype(int)
    real = np.where(y == 1, win_r, -loss_r) - cost_r
    df = pd.DataFrame({
        "f1": x1,
        "f2": x2,
        "y_meta": y,
        "win_r": win_r,
        "loss_r": loss_r,
        "cost_r": cost_r,
        "exit_bar_idx": np.arange(rows) + 1,
        "realized_r": real,
    })
    return df


class PurgedWalkForwardTests(TestCase):
    def test_purged_walk_forward_produces_finite_fold_metrics(self):
        df = _dataset()
        metrics, oof = purged_walk_forward_eval(
            df,
            feature_cols=["f1", "f2"],
            label_col="y_meta",
            n_splits=4,
            train_min_rows=150,
            embargo_bars=10,
            prob_threshold=0.5,
            min_edge_r=0.0,
        )
        self.assertGreaterEqual(len(metrics), 1)
        self.assertFalse(oof.empty)
        for m in metrics:
            self.assertGreater(m.n_test, 0)
            self.assertGreaterEqual(m.gated_trades, 0)
            self.assertLessEqual(m.gated_trades, m.n_test)
            self.assertTrue(0.0 <= m.brier <= 1.0)
            self.assertTrue(np.isfinite(m.net_expectancy_r))
            self.assertLessEqual(m.max_drawdown_r, 0.0)
        self.assertIn("p_meta", oof.columns)
        self.assertIn("take", oof.columns)
        self.assertIn("realized_r", oof.columns)

    def test_purge_removes_training_rows_resolving_after_cutoff(self):
        df = _dataset()
        df["exit_bar_idx"] = np.arange(len(df)) + 500
        metrics, oof = purged_walk_forward_eval(
            df,
            feature_cols=["f1", "f2"],
            n_splits=2,
            train_min_rows=150,
            embargo_bars=0,
        )
        self.assertEqual(metrics, [])
        self.assertTrue(oof.empty)

    def test_calibration_bins_compare_prediction_and_realized(self):
        oof = pd.DataFrame({
            "p_meta": [0.1, 0.2, 0.6, 0.7, 0.8, 0.9],
            "y_meta": [0, 0, 1, 0, 1, 1],
            "realized_r": [-1.05, -1.05, 0.75, -1.05, 0.75, 0.75],
        })
        bins = calibration_bins(oof, n_bins=3)
        self.assertFalse(bins.empty)
        self.assertEqual(int(bins["count"].sum()), 6)
        self.assertIn("realized_wr", bins.columns)
        self.assertIn("mean_net_r", bins.columns)
