"""Phase 2 strategy parameter ownership contract tests."""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

import forex.analysis.ict_strategies  # noqa: F401
from forex.analysis.malaysian_snr_strategy import MalysianStrategy
from forex.analysis.signal_engine import SignalEngine
from forex.analysis.strategy import Strategy, StrategyRegistry, StrategyReport


class _RequiredStrategy(Strategy):
    name = "test_required"
    PARAMS = ("threshold",)
    DEFAULT_PARAMS = {}
    REQUIRED_PARAMS = ("threshold",)

    def evaluate(self, symbol, context, engine, for_signals=False):
        return StrategyReport(
            name=self.name, active=True, applicable=True,
            direction="BULLISH", confidence=50.0,
        )


class StrategyParamContractTests(SimpleTestCase):
    def test_every_registered_strategy_declares_own_params_schema(self):
        self.assertEqual(len(StrategyRegistry.all()), 23)
        for cls in StrategyRegistry.all():
            with self.subTest(strategy=cls.name):
                self.assertIn("PARAMS", cls.__dict__)
                self.assertIn("DEFAULT_PARAMS", cls.__dict__)
                self.assertTrue(set(cls.DEFAULT_PARAMS).issubset(set(cls.PARAMS)))
                strategy = cls()
                meta = strategy.metadata()
                self.assertEqual(meta["strategy_id"], cls.name)
                self.assertEqual(meta["version"], cls.version)
                self.assertEqual(meta["params"], dict(cls.DEFAULT_PARAMS))

    def test_malaysian_is_a_strategy_subclass(self):
        self.assertTrue(issubclass(MalysianStrategy, Strategy))

    def test_instances_copy_defaults_and_never_share_state(self):
        cls = StrategyRegistry.get("ict_ote")
        original = dict(cls.DEFAULT_PARAMS)
        first = cls(params={"range_lookback": 50})
        second = cls()
        first.params["range_lookback"] = 999
        first.params["min_range_pips"] = 999.0
        self.assertEqual(second.params["range_lookback"], 120)
        self.assertEqual(second.params["min_range_pips"], 5.0)
        self.assertEqual(cls.DEFAULT_PARAMS, original)
        self.assertNotEqual(first.params, second.params)

    def test_same_param_names_with_different_values_do_not_collide(self):
        cls = StrategyRegistry.get("ict_ote")
        a = cls(params={"range_lookback": 30})
        b = cls(params={"range_lookback": 90})
        self.assertEqual(a.params["range_lookback"], 30)
        self.assertEqual(b.params["range_lookback"], 90)
        self.assertEqual(cls.DEFAULT_PARAMS["range_lookback"], 120)

    def test_missing_required_param_fails_loudly(self):
        with self.assertRaisesRegex(ValueError, "missing required strategy params"):
            _RequiredStrategy()

    def test_unknown_param_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown config override"):
            StrategyRegistry.get("order_block")(params={"not_a_real_knob": 1})

    def test_non_mapping_params_are_rejected(self):
        with self.assertRaises(TypeError):
            StrategyRegistry.get("order_block")(params=["not", "a", "dict"])

    def test_env_does_not_override_strategy_params(self):
        cls = StrategyRegistry.get("ict_ote")
        original = dict(cls.DEFAULT_PARAMS)
        env = {
            "FLUXQ_ICT_STRATEGIES": "ict_ote",
            "ICT_OTE_RANGE_LOOKBACK": "1",
            "CTRADER_STRATEGY_PARAMS": '{"ict_ote": {"range_lookback": 1}}',
            "STRATEGY_PARAMS": '{"ict_ote": {"range_lookback": 1}}',
        }
        with patch.dict(os.environ, env, clear=False):
            strategy = cls()
        self.assertEqual(strategy.params, original)
        self.assertEqual(cls.DEFAULT_PARAMS, original)

    def test_per_call_params_are_resolved_per_strategy_at_instantiation(self):
        engine = object.__new__(SignalEngine)
        engine._strategy_params = {
            "ict_ote": {"range_lookback": 77},
            "order_block": {"fallback_confidence": 88.0},
        }
        ote = SignalEngine._make_strategy(engine, StrategyRegistry.get("ict_ote"))
        ob = SignalEngine._make_strategy(engine, StrategyRegistry.get("order_block"))
        self.assertEqual(ote.params["range_lookback"], 77)
        self.assertEqual(ob.params["fallback_confidence"], 88.0)
        self.assertEqual(ote.metadata()["strategy_id"], "ict_ote")
        ote.params["range_lookback"] = 1
        self.assertEqual(engine._strategy_params["ict_ote"]["range_lookback"], 77)

    def test_report_and_metadata_record_strategy_id_version_params(self):
        strategy = StrategyRegistry.get("order_block")(params={"fallback_confidence": 77.0})
        report = strategy.evaluate("EURUSD", None, None)
        d = report.to_dict()
        self.assertEqual(d["strategy_id"], "order_block")
        self.assertEqual(d["version"], "1.0.0")
        self.assertEqual(d["params"]["fallback_confidence"], 77.0)

    def test_required_param_supplied_is_accepted_and_isolated(self):
        a = _RequiredStrategy(params={"threshold": 3})
        b = _RequiredStrategy(params={"threshold": 4})
        self.assertEqual(a.params["threshold"], 3)
        self.assertEqual(b.params["threshold"], 4)


class StrategyWiringTests(SimpleTestCase):
    def test_moving_averages_params_reach_mtf_strategy(self):
        from unittest.mock import MagicMock

        engine = object.__new__(SignalEngine)
        engine._strategy_params = {"Moving_averages": {"sma_period": 5}}
        fake = MagicMock()
        fake.return_value.check_market_alignment_with_score.return_value = ("HOLD", 0.0, {})
        with patch("forex.trading.mtf_strategy.MultiTimeframeStrategy", fake):
            self.assertEqual(SignalEngine._evaluate_mtf(engine, "EURUSD"), [])
        kwargs = fake.call_args.kwargs
        self.assertEqual(kwargs["sma_period"], 5)
        self.assertEqual(kwargs["min_agreeing_timeframes"], 4)
        self.assertEqual(kwargs["max_confidence_score"], 89.0)

    def test_malaysian_params_apply_via_context_and_reset(self):
        from forex.analysis.signal_engine import SNR_MIN_RR, _snr_param

        engine = object.__new__(SignalEngine)
        engine._strategy_params = {"malysian": {"min_rr": 2.5}}
        seen = {}

        def fake_impl(self, symbol, for_signals=False):
            seen["min_rr"] = _snr_param("SNR_MIN_RR", SNR_MIN_RR)
            return StrategyReport(
                name="malysian", active=False, applicable=False, direction="NEUTRAL",
            )

        with patch.object(SignalEngine, "_analyze_snr_impl", fake_impl):
            SignalEngine._analyze_snr(engine, "EURUSD")
        self.assertEqual(seen["min_rr"], 2.5)
        self.assertEqual(_snr_param("SNR_MIN_RR", SNR_MIN_RR), SNR_MIN_RR)

    def test_mtf_context_unknown_bias_is_hold(self):
        from types import SimpleNamespace
        from forex.trading.mtf_strategy import TIMEFRAMES, MultiTimeframeStrategy

        mtf_ctx = {minutes: "bullish" for minutes in TIMEFRAMES.values()}
        mtf_ctx[TIMEFRAMES["1M"]] = "sideways"
        ctx_engine = MagicMock()
        ctx_engine.get.return_value = SimpleNamespace(multi_timeframe_context=mtf_ctx)
        strategy = MultiTimeframeStrategy(ctx_engine)
        self.assertEqual(strategy.check_market_alignment("EURUSD"), "HOLD")
        direction, score, _ = strategy.check_market_alignment_with_score("EURUSD")
        self.assertEqual(direction, "HOLD")
        self.assertEqual(score, 0.0)

    def test_mtf_score_denominator_counts_all_timeframes(self):
        from types import SimpleNamespace
        from forex.trading.mtf_strategy import TIMEFRAMES, MultiTimeframeStrategy

        mtf_ctx = {minutes: "bullish" for minutes in TIMEFRAMES.values()}
        for label in ("1H", "4H", "1D"):
            mtf_ctx[TIMEFRAMES[label]] = "neutral"
        ctx_engine = MagicMock()
        ctx_engine.get.return_value = SimpleNamespace(multi_timeframe_context=mtf_ctx)
        direction, score, results = MultiTimeframeStrategy(ctx_engine).check_market_alignment_with_score("EURUSD")
        self.assertEqual(direction, "BUY")
        self.assertEqual(score, round(4 / 7 * 89, 1))
        self.assertEqual(results["1D"], "HOLD")

    def test_mtf_custom_params_are_used_for_data_path(self):
        from forex.trading.mtf_strategy import MultiTimeframeStrategy

        rising = [{"close": float(i)} for i in range(1, 7)]
        with patch("forex.trading.mtf_strategy.get_clickhouse_client", return_value=object()), \
             patch("forex.trading.mtf_strategy.get_ohlc_bars", return_value=rising) as bars:
            strategy = MultiTimeframeStrategy(
                timeframes={"1M": 1}, sma_period=3, bars_per_timeframe=6,
                min_agreeing_timeframes=1, max_confidence_score=50.0,
            )
            direction, score, results = strategy.check_market_alignment_with_score("EURUSD")
        self.assertEqual(direction, "BUY")
        self.assertEqual(score, 50.0)
        self.assertEqual(results, {"1M": "BUY"})
        self.assertEqual(bars.call_args.kwargs["limit"], 6)
        with self.assertRaises(ValueError):
            MultiTimeframeStrategy(sma_period=0)
