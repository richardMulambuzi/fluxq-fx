from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest import TestCase

from forex.analysis.cache import HotCache
from forex.analysis.signal_engine import SignalEngine
from forex.analysis.signal_lifecycle import SignalState


def _seed_signal(eng):
    sig = eng._lifecycle.create(
        symbol="XAUUSD",
        direction="BUY",
        entry=2293.00,
        stop_loss=2289.50,
        take_profit=2298.00,
        confidence=80.0,
        strategy="malysian",
        timeframe="multi",
    )
    eng._lifecycle.transition(
        sig, SignalState.CONFIRMED, reason="test", evidence={}, score=80.0
    )
    return sig


def _engine_with_signal(sig):
    eng = SignalEngine(cache=HotCache())
    eng._engine_for_mode = lambda mode: eng
    eng._evaluate_snr = lambda symbol: [sig]
    return eng


BAR_CLOSE = datetime(2026, 12, 27, 18, 50, tzinfo=timezone.utc)


class LiveSignalGateTests(TestCase):
    def test_within_band_keeps_signal_and_records_gate(self):
        eng = SignalEngine(cache=HotCache())
        sig = _seed_signal(eng)
        eng._engine_for_mode = lambda mode: eng
        eng._evaluate_snr = lambda symbol: [sig]

        result = eng.evaluate(
            "XAUUSD",
            "malysian",
            closed_tf=3600,
            now=BAR_CLOSE + timedelta(seconds=20),
            bar_close_time=BAR_CLOSE,
            emitted_time=BAR_CLOSE + timedelta(seconds=4),
            bid=2294.00,
            ask=2294.30,
            spread_pips=0.2,
        )

        self.assertEqual(len(result), 1)
        gate = result[0].confidence_evidence["signal_gate"]
        self.assertEqual(gate["action"], "EXECUTE")
        self.assertEqual(gate["bar_close_time"], BAR_CLOSE.isoformat())
        self.assertLessEqual(gate["age_seconds"], 30.0)

    def test_stale_signal_is_dropped_when_market_context_present(self):
        eng = SignalEngine(cache=HotCache())
        sig = _seed_signal(eng)
        eng._engine_for_mode = lambda mode: eng
        eng._evaluate_snr = lambda symbol: [sig]

        result = eng.evaluate(
            "XAUUSD",
            "malysian",
            closed_tf=3600,
            now=BAR_CLOSE + timedelta(seconds=1000),
            bar_close_time=BAR_CLOSE,
            emitted_time=BAR_CLOSE + timedelta(seconds=4),
            bid=2294.00,
            ask=2294.30,
            spread_pips=0.2,
        )

        self.assertEqual(result, [])

    def test_without_market_context_signal_is_returned_unchanged(self):
        eng = SignalEngine(cache=HotCache())
        sig = _seed_signal(eng)
        eng._engine_for_mode = lambda mode: eng
        eng._evaluate_snr = lambda symbol: [sig]

        result = eng.evaluate("XAUUSD", "malysian", closed_tf=3600)

        self.assertEqual([s.signal_id for s in result], [sig.signal_id])
        self.assertNotIn("signal_gate", result[0].confidence_evidence)
