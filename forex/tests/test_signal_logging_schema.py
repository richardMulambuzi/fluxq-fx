from datetime import datetime, timedelta, timezone

from django.test import TestCase

from forex.analysis.signal_types import (
    Consensus, Novelty, SignalAction, SignalLifecycle, SignalSchema,
    SignalStrength, Tradability, TrendRelation, preferred_order_type,
)
from forex.models import (
    PendingWatch, SignalFill, SignalOrder, SignalPosition, SignalRecord, SignalTransition,
)

T0 = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


class SignalTaxonomySchemaTests(TestCase):
    def _mk(self, **kw):
        base = dict(
            signal_id="sig-1", strategy_id="malaysian_snr", strategy_version="1.2.0",
            symbol="USDJPY", strength=SignalStrength.STRONG, trend=TrendRelation.WITH_TREND,
            lifecycle=SignalLifecycle.CONFIRMED, action=SignalAction.ENTRY,
            consensus=Consensus.UNANIMOUS, novelty=Novelty.FRESH, tradability=Tradability.TRADEABLE,
            direction="buy", created_at=T0, entry_time=T0 + timedelta(seconds=5), expiry=T0 + timedelta(hours=8),
            entry_price=157.2, stop_loss=156.8, take_profit=158.0, confidence=0.82,
            timeframes_used=["4h","15m"], model_params={"atr_period":14},
            data_window={"start":"2024-05-01T00:00:00Z","end":"2024-06-01T12:00:00Z"},
            reason="breakout", confirmation_checks=["4h close above resistance"], size_multiplier_value=1.0,
        )
        base.update(kw)
        return SignalSchema(**base)

    def test_orthogonal_axes_express_combinations(self):
        strong_counter = self._mk(strength=SignalStrength.STRONG, trend=TrendRelation.COUNTER_TREND, confidence=0.65)
        self.assertEqual(strong_counter.strength, SignalStrength.STRONG)
        self.assertEqual(strong_counter.trend, TrendRelation.COUNTER_TREND)
        self.assertLessEqual(strong_counter.confidence, 0.70)  # capped
        pending = self._mk(lifecycle=SignalLifecycle.PENDING, tradability=Tradability.WATCH_ONLY)
        self.assertIsNone(pending.execution_intent)
        self.assertEqual(pending.size_multiplier_value, 0.0)

    def test_pending_no_order_mapping(self):
        self.assertIsNone(preferred_order_type(SignalStrength.STRONG, TrendRelation.WITH_TREND, SignalLifecycle.PENDING))

    def test_db_insert_and_transition_and_reconcile(self):
        # pending watch
        s = SignalRecord.objects.create(
            signal_id="sig-2024-06-01-0004", strategy_id="malaysian_snr", strategy_version="1.2.0",
            symbol="USDJPY", created_at=T0, direction="buy", entry_price=157.2, stop_loss=156.8,
            take_profit=158.0, entry_time=T0+timedelta(seconds=5), expiry=T0+timedelta(hours=7),
            confidence=0.6, timeframes_used=["4h","15m"], model_params={"atr_period":14},
            data_window={"start":"2024-05-01T00:00:00Z","end":"2024-06-01T15:00:00Z"},
            reason="watch", status="pending", strength="medium", trend="with_trend",
            lifecycle="pending", action="entry", tradability="watch_only",
            trigger_price=157.2, invalidation_price=156.9,
        )
        PendingWatch.objects.create(signal=s, trigger_price=157.2, invalidation_price=156.9, confirmation_timeframes=["15m"], expiry=s.expiry, status=PendingWatch.STATUS_ACTIVE)
        SignalTransition.objects.create(signal=s, from_lifecycle="pending", to_lifecycle="confirmed", transitioned_at=T0+timedelta(minutes=15), reason="trigger met", actor="system", metadata={"trigger_price":157.2})
        s.lifecycle="confirmed"; s.status="active"; s.tradability="tradeable"; s.save()
        o = SignalOrder.objects.create(order_id="ord-0004", signal=s, symbol="USDJPY", side="BUY", order_type="LIMIT", quantity=1.0, status="FILLED", created_at=T0+timedelta(minutes=15), price=157.2, stop_loss=156.8, take_profit=158.0)
        f = SignalFill.objects.create(fill_id="fil-0004", order=o, signal=s, symbol="USDJPY", side="BUY", status="FILLED", filled_volume=1.0, fill_price=157.2, fee=0.1, slippage=0.02, pnl_gross=10.0, pnl_net=9.88, created_at=T0+timedelta(minutes=16), reason="filled")
        p = SignalPosition.objects.create(position_id="pos-0004", signal=s, entry_fill=f, symbol="USDJPY", status="open", opened_at=T0+timedelta(minutes=16))
        # reconcile
        self.assertEqual(SignalRecord.objects.count(), 1)
        self.assertEqual(SignalTransition.objects.filter(signal=s).count(), 1)
        self.assertTrue(SignalOrder.objects.filter(signal_id=s.signal_id).exists())
        self.assertTrue(SignalFill.objects.filter(signal_id=s.signal_id, order_id=o.order_id).exists())
        self.assertTrue(SignalPosition.objects.filter(signal_id=s.signal_id, entry_fill_id=f.fill_id).exists())
        # no orphan order/fill/position
        self.assertFalse(SignalOrder.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())
        self.assertFalse(SignalFill.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())
        self.assertFalse(SignalPosition.objects.exclude(signal_id__in=SignalRecord.objects.values('signal_id')).exists())
