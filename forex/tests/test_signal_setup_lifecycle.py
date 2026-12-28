from datetime import datetime, timedelta, timezone

from django.test import TestCase

from forex.models import PendingWatch, SignalFill, SignalOrder, SignalPosition, SignalRecord, SignalTransition
from forex.services.signal_logging import (
    close_position, create_order_for_signal, evaluate_pending_watches, fill_order, log_signal, open_position, transition_signal,
)

T0 = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _pending(**kw):
    d = dict(
        signal_id="sig-2024-06-01-0004", strategy_id="malaysian_snr", strategy_version="1.2.0", symbol="USDJPY",
        created_at=T0, direction="buy", entry_price=157.2, stop_loss=156.8, take_profit=158.0,
        entry_time=T0+timedelta(seconds=5), expiry=T0+timedelta(hours=7), confidence=0.6,
        timeframes_used=["4h","15m"], model_params={"atr_period":14,"sr_lookback":100},
        data_window={"start":"2024-05-01T00:00:00Z","end":"2024-06-01T15:00:00Z"},
        reason="watchlist breakout", status="pending", lifecycle="pending",
        strength="medium", trend="with_trend", tradability="watch_only", action="entry", novelty="fresh",
        trigger_price=157.2, trigger_condition="15m close above 157.200 with volume > 20-bar avg",
        confirmation_timeframes=["15m"], invalidation_price=156.9, invalidation_condition="15m close below 156.900",
        promotion_rule="on trigger: promote to strong if volume confirms, else weak",
        confirmation_checks=["4h close above resistance"], missing_conditions=[],
    )
    d.update(kw); return d


class SignalSetupLifecycleTests(TestCase):
    def test_db_insert_transition_invalidated_expired_reconcile_no_loss(self):
        # insert 4 categories
        strong = _pending(signal_id="sig-strong", lifecycle="confirmed", status="confirmed", tradability="tradeable", strength="strong", trigger_price=None, invalidation_price=None)
        weak = _pending(signal_id="sig-weak", lifecycle="confirmed", status="confirmed", tradability="tradeable", strength="weak", missing_conditions=["volume below avg"])
        counter = _pending(signal_id="sig-counter", lifecycle="confirmed", status="confirmed", tradability="tradeable", trend="counter_trend", direction="sell", strength="medium", confidence=0.55, rr_ratio=0.67)
        pend = _pending()
        for s in (strong, weak, counter, pend):
            log_signal(s)
        self.assertEqual(SignalRecord.objects.count(), 4)
        # no NULL mandatory
        for r in SignalRecord.objects.all():
            self.assertTrue(r.signal_id and r.strategy_id and r.symbol and r.created_at)
            self.assertIsNotNone(r.entry_price)

        # invalidation
        evaluate_pending_watches([{"close_time": T0+timedelta(minutes=15), "high":157.0, "low":156.85, "close":156.95, "volume":100}])
        p = SignalRecord.objects.get(signal_id="sig-2024-06-01-0004")
        self.assertEqual(p.lifecycle, "invalidated")
        self.assertTrue(SignalTransition.objects.filter(signal=p, to_lifecycle="invalidated").exists())
        self.assertFalse(SignalOrder.objects.filter(signal=p).exists())

        # expiry
        log_signal(_pending(signal_id="sig-exp", expiry=T0+timedelta(minutes=10)))
        evaluate_pending_watches([{"close_time": T0+timedelta(minutes=15), "high":157.0, "low":157.0, "close":157.0, "volume":100}])
        p2 = SignalRecord.objects.get(signal_id="sig-exp")
        self.assertEqual(p2.lifecycle, "expired")
        self.assertTrue(SignalTransition.objects.filter(signal=p2, to_lifecycle="expired", reason="expiry reached").exists())
        self.assertFalse(SignalOrder.objects.filter(signal=p2).exists())

        # no loss: all logged rows exist
        self.assertEqual(SignalRecord.objects.count(), 5)

    def test_setup_happy_path_end_to_end_reconciles(self):
        log_signal(_pending(signal_id="sig-happy", promotion_rule="on trigger: promote to strong if volume confirms, else weak"))
        evaluate_pending_watches([{"close_time": T0+timedelta(minutes=15), "high":157.25, "low":157.1, "close":157.22, "volume":200}])
        s = SignalRecord.objects.get(signal_id="sig-happy")
        self.assertEqual(s.lifecycle, "confirmed")
        self.assertEqual(s.tradability, "tradeable")
        self.assertEqual(s.strength, "strong")
        o = create_order_for_signal(s.signal_id, order_id="ord-happy", created_at=T0+timedelta(minutes=15, seconds=1), order_type="LIMIT")
        f = fill_order(o.order_id, fill_id="fil-happy", fill_price=157.2, filled_volume=1.0, created_at=T0+timedelta(minutes=16), fee=0.1, slippage=0.02)
        p = open_position(f.fill_id, position_id="pos-happy", opened_at=T0+timedelta(minutes=16))
        # exit
        exit_sig = log_signal(_pending(signal_id="sig-happy-exit", lifecycle="confirmed", status="confirmed", tradability="tradeable", action="exit", direction="sell"))
        transition_signal(exit_sig.signal_id, "active", reason="exit order", transitioned_at=T0+timedelta(hours=1))
        transition_signal(exit_sig.signal_id, "filled", reason="exit filled", transitioned_at=T0+timedelta(hours=1, minutes=1))
        close_position(p.position_id, exit_fill_id=f.fill_id, exit_signal_id=exit_sig.signal_id, closed_at=T0+timedelta(hours=1, minutes=1), reason="closed_tp", outcome_status="closed_tp")

        self.assertEqual(SignalTransition.objects.filter(signal=s).count(), 4) # confirmed, active, filled, closed_tp
        self.assertTrue(SignalOrder.objects.filter(signal=s).exists())
        self.assertTrue(SignalFill.objects.filter(signal=s, order=o).exists())
        self.assertTrue(SignalPosition.objects.filter(signal=s, entry_fill=f).exists())
        # zero orphans
        self.assertFalse(SignalOrder.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())
        self.assertFalse(SignalFill.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())
        self.assertFalse(SignalFill.objects.exclude(order_id__in=SignalOrder.objects.values('order_id')).exists())
        self.assertFalse(SignalPosition.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())

    def test_partial_confirm_promotes_weak(self):
        log_signal(_pending(signal_id="sig-weak-promote", promotion_rule="on trigger: promote to strong if volume confirms, else weak"))
        # trigger hits but no volume => weak
        evaluate_pending_watches([{"close_time": T0+timedelta(minutes=15), "high":157.25, "low":157.1, "close":157.22, "volume":0}])
        s = SignalRecord.objects.get(signal_id="sig-weak-promote")
        self.assertEqual(s.lifecycle, "confirmed")
        self.assertEqual(s.strength, "weak")
        self.assertIn("volume > 20-bar avg", s.missing_conditions)

    def test_countertrend_caps(self):
        log_signal(_pending(signal_id="sig-ct", trend="counter_trend", confidence=0.9, rr_ratio=2.0, strength="strong", size_multiplier=1.0, promotion_rule="counter"))
        evaluate_pending_watches([{"close_time": T0+timedelta(minutes=15), "high":157.25, "low":157.1, "close":157.22, "volume":200}])
        s = SignalRecord.objects.get(signal_id="sig-ct")
        self.assertEqual(s.lifecycle, "confirmed")
        self.assertLessEqual(s.confidence, 0.70)
        self.assertTrue(s.strict_sl)
        self.assertLessEqual(s.size_multiplier, 0.25)

    def test_duplicate_prevention_no_second_order(self):
        log_signal(_pending(signal_id="sig-dup", lifecycle="confirmed", status="confirmed", tradability="tradeable", trigger_price=None, invalidation_price=None))
        create_order_for_signal("sig-dup", order_id="ord-dup-1", created_at=T0+timedelta(minutes=1))
        o2 = create_order_for_signal("sig-dup", order_id="ord-dup-2", created_at=T0+timedelta(minutes=2))
        self.assertEqual(o2.order_id, "ord-dup-1")
        self.assertEqual(SignalOrder.objects.filter(signal_id="sig-dup").count(), 1)
