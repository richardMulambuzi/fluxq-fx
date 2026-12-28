from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.test import SimpleTestCase

from forex.analysis.strategy import StrategyRegistry
from forex.backtest.all_engines import CONCEPT_SPECS, ENGINE_MANIFEST, LEAF_STRATEGY_TO_ENGINE
from forex.backtest.engine import BacktestEngine
from forex.backtest.parser import parse_csv

T0 = datetime(2026, 12, 20, 22, 5, tzinfo=timezone.utc)
CSV = Path(__file__).resolve().parents[2] / "data/USDJPY_M1_2026-12-20_to_2026-12-21_UTC.csv"


def _bars(n=260, symbol="USDJPY"):
    out = []
    price = 150.00
    for i in range(n):
        o = price
        c = price + (0.01 if i % 3 else -0.005)
        h = max(o, c) + 0.02
        l = min(o, c) - 0.02
        out.append({
            "symbol": symbol,
            "timeframe": 60,
            "open_time": T0 + timedelta(minutes=i),
            "open": o, "high": h, "low": l, "close": c,
            "volume": 100.0,
        })
        price = c
    return out


class AllEnginesReplayTests(SimpleTestCase):
    def test_manifest_has_48_unique_engine_classes(self):
        self.assertEqual(len(ENGINE_MANIFEST), 48)
        self.assertEqual(len({m["engine_class"] for m in ENGINE_MANIFEST.values()}), 48)
        # 16 unregistered concept engines present
        for spec in CONCEPT_SPECS:
            self.assertIn(spec.engine_cls.__name__, ENGINE_MANIFEST)
            self.assertEqual(ENGINE_MANIFEST[spec.engine_cls.__name__]["role"], "unregistered_concept")
        # 14 ICT leaf engines linked
        self.assertEqual(len(LEAF_STRATEGY_TO_ENGINE), 14)

    def test_unregistered_concepts_not_in_strategy_registry(self):
        names = set(StrategyRegistry.names())
        for spec in CONCEPT_SPECS:
            self.assertNotIn(spec.name, names)
        # 23 registered strategies remain
        self.assertGreaterEqual(len(names), 23)

    def test_all_engines_replay_covers_48_and_keeps_linkage(self):
        rows = parse_csv(str(CSV), symbol="USDJPY")
        self.assertGreater(len(rows), 1000)
        res = BacktestEngine(all_engines=True).run(rows, symbol="USDJPY", base_timeframe=60, all_engines=True)

        # all 48 engine classes reported
        names = {r["engine_class"] for r in res.engine_results}
        self.assertEqual(names, set(ENGINE_MANIFEST.keys()))
        self.assertEqual(len(res.engine_results), 48)

        # each engine has a valid status
        valid = {"SIGNAL", "NO_SETUP", "INSUFFICIENT_HISTORY", "ERROR"}
        for r in res.engine_results:
            self.assertIn(r["status"], valid)
            self.assertIn("version", r)
            self.assertIn("params", r)
            self.assertIn("bars_seen", r)

        # strategy results include all 23 registered strategies
        strat_names = {r["strategy"] for r in res.strategy_results}
        for name in StrategyRegistry.names():
            self.assertIn(name, strat_names)

        # no unregistered concept became a registered strategy
        registered = set(StrategyRegistry.names())
        for spec in CONCEPT_SPECS:
            self.assertNotIn(spec.name, registered)

        # trade/linkage invariants
        for t in res.trades:
            self.assertTrue(t["signal_id"])
            self.assertTrue(t["strategy"])
            self.assertIn(t["order_status"], {"FILLED", "UNFILLED", "NO_LEVELS"})
            if t["order_status"] == "NO_LEVELS":
                self.assertIsNone(t["order_id"])
                self.assertIsNone(t["fill_id"])
                self.assertEqual(t["outcome"], "no_levels")
            elif t["order_status"] == "UNFILLED":
                self.assertIsNotNone(t["order_id"])
                self.assertIsNone(t["fill_price"])
                self.assertIsNone(t["entry_time"])
                self.assertEqual(t["outcome"], "unfilled")
            elif t["order_status"] == "FILLED":
                self.assertIsNotNone(t["order_id"])
                self.assertIsNotNone(t["fill_id"])
                self.assertIsNotNone(t["fill_price"])
                self.assertIn(t["outcome"], {"win", "loss", "scratch"})

        # robustness report present
        self.assertIn("overall_filled", res.robustness)
        self.assertIn("signals", res.robustness)
        self.assertIn("proof_note", res.robustness)

    def test_no_lookahead_signal_bar_before_fill(self):
        rows = parse_csv(str(CSV), symbol="USDJPY")
        res = BacktestEngine(all_engines=True).run(rows[:500], symbol="USDJPY", base_timeframe=60, all_engines=True)
        for t in res.trades:
            if t["order_status"] == "FILLED":
                self.assertIsNotNone(t["signal_bar_time"])
                self.assertIsNotNone(t["entry_time"])
                # entry must not be before signal bar open
                sig_open = t.get("signal_bar_open_time")
                if sig_open:
                    self.assertLessEqual(str(sig_open), str(t["entry_time"]))

    def test_synthetic_bars_do_not_crash_and_cover_manifest(self):
        res = BacktestEngine(all_engines=True).run(_bars(260), symbol="USDJPY", base_timeframe=60, all_engines=True)
        names = {r["engine_class"] for r in res.engine_results}
        self.assertEqual(names, set(ENGINE_MANIFEST.keys()))
        # no engine should hard-error on normal synthetic candles
        errors = [r for r in res.engine_results if r["status"] == "ERROR"]
        self.assertEqual(errors, [], errors[:3])
