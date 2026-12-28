import json
import os
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace

from django.test import SimpleTestCase

from forex.research.meta_label import evaluate_live_meta_gate


class LiveMetaGateTests(SimpleTestCase):
    def _artifact(self, path, intercept, threshold=0.6):
        artifact = {
            "schema_version": "1.0.0",
            "model": {
                "coef": [0.0],
                "intercept": intercept,
                "x_mu": [0.0],
                "x_sd": [1.0],
                "feature_cols": ["ret_1"],
            },
            "prob_threshold": threshold,
        }
        path.write_text(json.dumps(artifact))

    def test_missing_artifact_fails_open(self):
        with tempfile.TemporaryDirectory() as d:
            res = evaluate_live_meta_gate("XAUUSD", 300, {"ret_1": 0.0}, registry_dir=d)
        self.assertFalse(res["enabled"])
        self.assertTrue(res["allow"])

    def test_high_probability_allows_and_low_probability_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            root = __import__("pathlib").Path(d)
            self._artifact(root / "xauusd_300_ridge.json", intercept=3.0)
            ok = evaluate_live_meta_gate("XAUUSD", 300, {"ret_1": 0.0}, registry_dir=d)
            self.assertTrue(ok["enabled"])
            self.assertTrue(ok["allow"])
            self.assertGreater(ok["prob"], 0.9)

            self._artifact(root / "xauusd_300_ridge.json", intercept=-3.0)
            blocked = evaluate_live_meta_gate("XAUUSD", 300, {"ret_1": 0.0}, registry_dir=d)
            self.assertFalse(blocked["allow"])
            self.assertLess(blocked["prob"], 0.1)


class SMCEnrichmentTests(SimpleTestCase):
    def test_registers_ob_fvg_and_sweep_and_persists_snapshot(self):
        from forex.ctrader.ticks_engine import TicksEngine

        now = datetime.now(timezone.utc)
        ob = SimpleNamespace(
            low=100.0, high=101.0,
            direction=SimpleNamespace(value="BULLISH_OB"),
            state=SimpleNamespace(value="VALID"),
            source_time=now,
            created_at=now,
        )
        fvg = SimpleNamespace(
            fvg_id="fvg-1", lower_boundary=101.0, upper_boundary=102.0,
            direction="BEARISH", status=SimpleNamespace(value="PARTIALLY_FILLED"),
            formation_time=now,
        )
        liq = SimpleNamespace(
            get_events=lambda n=10: [{
                "event": "SWEEP_DETECTED", "pool_type": "SWING_LOW", "price": 99.5,
            }]
        )
        ob_eng = SimpleNamespace(get_active=lambda limit=20: [ob])
        fvg_eng = SimpleNamespace(get_active=lambda symbol=None, timeframe=None: [fvg])
        struct_eng = SimpleNamespace(get_state=lambda tf: SimpleNamespace(
            bias=SimpleNamespace(value="BULLISH"), swing_highs=[], swing_lows=[],
        ))
        vol = SimpleNamespace(get_metrics=lambda symbol: SimpleNamespace(atr_14=0.5))

        with tempfile.TemporaryDirectory() as d:
            eng = TicksEngine.__new__(TicksEngine)
            eng._smc_registries = {}
            eng._smc_registry_dir = __import__("pathlib").Path(d)
            eng._volatility = vol
            eng._structure_engines = {300: struct_eng}
            eng._ob_engines = {300: ob_eng}
            eng._fvg_engines = {300: fvg_eng}
            eng._liquidity_engines = {300: liq}
            eng._smc_registry_path = lambda symbol, tf: eng._smc_registry_dir / f"{symbol}_{int(tf)}.json"
            # Bind the real helpers that use the attrs above.
            eng._smc_registry = lambda symbol, tf: eng._smc_registries.setdefault(
                (symbol, int(tf)),
                __import__("forex.analysis.smc_registry", fromlist=["SMCRegistry"]).SMCRegistry(symbol=symbol, timeframe=str(tf)),
            )
            candle = {
                "symbol": "XAUUSD", "timeframe": 300,
                "open_time": now, "close_time": now,
                "high": 103.0, "low": 99.0, "close": 100.5,
            }
            eng._enrich_smc_registry("XAUUSD", 300, candle)
            reg = eng._smc_registries[("XAUUSD", 300)]
            self.assertTrue(any(z.kind == "OB" for z in reg.zones.values()))
            self.assertTrue(any(z.kind == "FVG" for z in reg.zones.values()))
            self.assertTrue(any(s.direction == "BULL" for s in reg.recent_sweeps))
            saved = json.loads((__import__("pathlib").Path(d) / "XAUUSD_300.json").read_text())
            self.assertTrue(saved["zones"])
            self.assertTrue(saved["recent_sweeps"])
