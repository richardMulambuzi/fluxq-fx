"""
Event-driven signal gating tests (improve.md §30-31).

Verifies that SignalEngine.evaluate() skips the expensive MTF
(Moving_averages) strategy on 1M/5M closes, and that the malysian SNR
strategy is ALSO skipped on 1M/5M closes (it needs 15M+ context — there is no
new 15M/4H bar to evaluate on a 1M/5M close, so running it is wasted compute).
``closed_tf=None`` preserves backward-compatible behavior (both strategies run).

Run: python manage.py test forex.tests.test_event_driven
"""
from __future__ import annotations

from unittest.mock import MagicMock

from django.test import SimpleTestCase

from forex.analysis.cache import HotCache
from forex.analysis.signal_engine import SignalEngine


def _make_engine() -> SignalEngine:
    """SignalEngine with no real sub-engines; market state is neutral."""
    eng = SignalEngine(cache=HotCache())
    eng._build_market_state = lambda symbol, direction, evidence: {}
    return eng


class EventDrivenGatingTests(SimpleTestCase):
    def test_mtf_skipped_on_1m_close(self):
        eng = _make_engine()
        eng._evaluate_mode_signals = MagicMock(return_value=[])

        eng.evaluate("EURUSD", "both", closed_tf=60)

        eng._evaluate_mode_signals.assert_not_called()

    def test_mtf_skipped_on_5m_close(self):
        eng = _make_engine()
        eng._evaluate_mode_signals = MagicMock(return_value=[])

        eng.evaluate("EURUSD", "both", closed_tf=300)

        eng._evaluate_mode_signals.assert_not_called()

    def test_mtf_runs_on_1h_close(self):
        eng = _make_engine()
        eng._evaluate_mode_signals = MagicMock(return_value=[])

        eng.evaluate("EURUSD", "both", closed_tf=3600)

        modes = [c.args[1] for c in eng._evaluate_mode_signals.call_args_list]
        self.assertEqual(modes, ["malysian", "Moving_averages"])

    def test_mtf_runs_when_closed_tf_none(self):
        eng = _make_engine()
        eng._evaluate_mode_signals = MagicMock(return_value=[])

        eng.evaluate("EURUSD", "both", closed_tf=None)

        modes = [c.args[1] for c in eng._evaluate_mode_signals.call_args_list]
        self.assertEqual(modes, ["malysian", "Moving_averages"])
