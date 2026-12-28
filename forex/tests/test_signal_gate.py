from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest import TestCase

from forex.analysis.signal_gate import GateResult, Signal, evaluate_signal


def _signal(**overrides):
    close = datetime(2026, 12, 27, 18, 45, tzinfo=timezone.utc)
    values = dict(
        symbol="XAUUSD",
        side="BUY",
        entry_price=2293.00,
        stop_loss=2289.50,
        take_profit=2298.00,
        bar_close_time=close,
        emitted_time=close + timedelta(seconds=4),
        ttl_seconds=180,
        max_slippage_pts=1.50,
        max_spread_pts=0.80,
    )
    values.update(overrides)
    return Signal(**values)


class EvaluateSignalTests(TestCase):
    def test_late_pipeline_lag_is_dropped(self):
        sig = _signal()
        late = _signal(emitted_time=sig.bar_close_time + timedelta(seconds=31))
        now = sig.bar_close_time + timedelta(seconds=35)
        res = evaluate_signal(late, now=now, current_bid=2295.40, current_ask=2295.90)
        self.assertEqual(res.action, "DROP")
        self.assertIn("pipeline_lag", res.reason)

    def test_stale_signal_age_is_dropped(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=960)
        res = evaluate_signal(sig, now=now, current_bid=2295.40, current_ask=2295.90)
        self.assertEqual(res.action, "DROP")
        self.assertIn("stale_signal_age", res.reason)

    def test_wide_spread_is_dropped(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=30)
        res = evaluate_signal(sig, now=now, current_bid=2295.00, current_ask=2296.00)
        self.assertEqual(res.action, "DROP")
        self.assertIn("spread_too_wide", res.reason)

    def test_chasing_buy_is_dropped(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=30)
        res = evaluate_signal(sig, now=now, current_bid=2295.00, current_ask=2295.40)
        self.assertEqual(res.action, "DROP")
        self.assertIn("chasing_drift", res.reason)

    def test_consumed_tp_or_sl_is_dropped(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=20)
        for kwargs in (
            {"tp_already_hit": True},
            {"sl_already_hit": True},
            {"zone_mitigated": True},
        ):
            res = evaluate_signal(
                sig, now=now, current_bid=2294.00, current_ask=2294.30, **kwargs
            )
            self.assertEqual(res.action, "DROP")
            self.assertEqual(res.age_seconds, 20.0)

    def test_negative_net_rr_is_dropped(self):
        sig = _signal(entry_price=2293.00, stop_loss=2292.90, take_profit=2293.20)
        now = sig.bar_close_time + timedelta(seconds=20)
        res = evaluate_signal(sig, now=now, current_bid=2293.00, current_ask=2293.50)
        self.assertEqual(res.action, "DROP")
        self.assertIn("negative_net_rr", res.reason)

    def test_within_ttl_and_band_executes(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=20)
        res = evaluate_signal(sig, now=now, current_bid=2294.00, current_ask=2294.30)
        self.assertEqual(res.action, "EXECUTE")
        self.assertIsInstance(res, GateResult)
        self.assertLessEqual(res.drift_pts, sig.max_slippage_pts)

    def test_favorable_buy_price_arms_limit(self):
        sig = _signal()
        now = sig.bar_close_time + timedelta(seconds=20)
        res = evaluate_signal(sig, now=now, current_bid=2290.00, current_ask=2290.50)
        self.assertEqual(res.action, "ARM_LIMIT")
        self.assertLess(res.drift_pts, -sig.max_slippage_pts)

    def test_sell_drift_uses_bid(self):
        sig = _signal(
            side="SELL", entry_price=2293.00, stop_loss=2296.50, take_profit=2288.00
        )
        now = sig.bar_close_time + timedelta(seconds=20)
        res = evaluate_signal(sig, now=now, current_bid=2291.00, current_ask=2291.30)
        self.assertEqual(res.action, "DROP")
        self.assertIn("chasing_drift", res.reason)
