from django.test import SimpleTestCase

from forex.research.model_policy import DEFAULT_POLICY, evaluate_champion_challenger, evaluate_rollback


class ModelPolicyTests(SimpleTestCase):
    def test_promotes_when_no_champion_and_challenger_healthy(self):
        challenger = {
            "sample_size": 200,
            "gated_trades": 150,
            "net_expectancy_r": 0.12,
            "brier": 0.18,
            "logloss": 0.55,
            "max_drawdown_r": -2.0,
            "calibration_slope": 1.0,
        }
        out = evaluate_champion_challenger(None, challenger, DEFAULT_POLICY)
        self.assertTrue(out["promote"])
        self.assertEqual(out["reasons"], [])

    def test_blocks_degraded_challenger(self):
        champion = {
            "sample_size": 200,
            "gated_trades": 140,
            "net_expectancy_r": 0.10,
            "brier": 0.18,
            "logloss": 0.55,
            "max_drawdown_r": -2.0,
            "calibration_slope": 1.0,
        }
        challenger = dict(champion)
        challenger["net_expectancy_r"] = -0.01
        out = evaluate_champion_challenger(champion, challenger, DEFAULT_POLICY)
        self.assertFalse(out["promote"])
        self.assertIn("challenger_non_positive_expectancy", out["reasons"])

    def test_rollback_triggers_on_drawdown_breach(self):
        out = evaluate_rollback(
            {"rolling_net_r": -9.0, "consecutive_losses": 2, "brier": 0.2, "live_slippage_ratio_to_backtest": 1.1},
            {"brier": 0.19},
            DEFAULT_POLICY,
        )
        self.assertTrue(out["rollback"])
        self.assertIn("rolling_net_breach", out["reasons"])
