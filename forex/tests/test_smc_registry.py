from __future__ import annotations

from datetime import datetime, timezone
from unittest import TestCase

from forex.analysis.smc_registry import (
    MarketRegime,
    SMCRegistry,
    SweepEvent,
    ZoneState,
    ZoneStatus,
)


def _zone(zone_id, kind="OB", direction="BULL", lower=100.0, upper=110.0, idx=0):
    return ZoneState(
        zone_id=zone_id,
        kind=kind,
        direction=direction,
        lower=lower,
        upper=upper,
        midpoint=(lower + upper) / 2,
        created_bar_idx=idx,
        confirmed_bar_idx=idx + 1,
        created_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        atr_at_creation=1.0,
    )


def _sweep(i):
    return SweepEvent(
        event_id=f"s{i}",
        direction="BULL",
        swept_level=100.0,
        pivot_origin_idx=i,
        pivot_confirmed_idx=i + 2,
        bar_idx=i + 3,
        bar_close_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        penetration_atr=0.2,
        reclaim_atr=0.5,
    )


class SMCRegistryTests(TestCase):
    def test_zone_partial_then_mitigated_on_closed_bar(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15")
        z = _zone("z1", lower=100.0, upper=110.0)
        reg.register_zone(z)

        reg.update_zone_on_closed_bar(1, bar_low=105.0, bar_high=112.0, bar_close=111.0)
        self.assertEqual(z.status, ZoneStatus.PARTIAL)
        self.assertGreater(z.max_fill_pct, 0.0)
        self.assertLess(z.max_fill_pct, 1.0)

        reg.update_zone_on_closed_bar(2, bar_low=100.0, bar_high=111.0, bar_close=110.5)
        self.assertEqual(z.status, ZoneStatus.MITIGATED)

    def test_zone_invalidated_by_close_through(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15")
        z = _zone("z1", direction="BULL", lower=100.0, upper=110.0)
        reg.register_zone(z)
        reg.update_zone_on_closed_bar(1, bar_low=98.0, bar_high=106.0, bar_close=99.0)
        self.assertEqual(z.status, ZoneStatus.MITIGATED)

    def test_zone_expires_by_age(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15", max_zone_age_bars=5)
        z = _zone("z1", idx=0)
        reg.register_zone(z)
        reg.update_zone_on_closed_bar(6, bar_low=90.0, bar_high=120.0, bar_close=105.0)
        self.assertEqual(z.status, ZoneStatus.EXPIRED)

    def test_active_zone_cap_evicts_oldest(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15", max_active_per_kind=3)
        for i in range(5):
            reg.register_zone(_zone(f"z{i}", idx=i))
        active = [
            z for z in reg.zones.values() if z.status in (ZoneStatus.ACTIVE, ZoneStatus.PARTIAL)
        ]
        self.assertEqual(len(active), 3)
        self.assertNotIn("z0", reg.zones)
        self.assertNotIn("z1", reg.zones)

    def test_sweeps_are_bounded(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15")
        for i in range(40):
            reg.register_sweep(_sweep(i), max_sweeps=8)
        self.assertEqual(len(reg.recent_sweeps), 8)
        self.assertEqual(reg.recent_sweeps[0].event_id, "s32")

    def test_snapshot_round_trip_preserves_zone_state(self):
        reg = SMCRegistry(symbol="XAUUSD", timeframe="M15", regime=MarketRegime.BULL_TREND)
        z = _zone("z1")
        z.status = ZoneStatus.PARTIAL
        z.max_fill_pct = 0.5
        reg.register_zone(z)
        reg.register_sweep(_sweep(0))

        restored = SMCRegistry.from_snapshot(reg.to_snapshot())
        self.assertEqual(restored.symbol, "XAUUSD")
        self.assertEqual(restored.regime, MarketRegime.BULL_TREND)
        self.assertEqual(restored.zones["z1"].status, ZoneStatus.PARTIAL)
        self.assertEqual(len(restored.recent_sweeps), 1)
