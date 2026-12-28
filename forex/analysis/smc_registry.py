from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Literal, Optional

Direction = Literal["BULL", "BEAR"]


class ZoneStatus(str, Enum):
    ACTIVE = "ACTIVE"
    PARTIAL = "PARTIAL"
    MITIGATED = "MITIGATED"
    EXPIRED = "EXPIRED"


class MarketRegime(str, Enum):
    BULL_TREND = "BULL_TREND"
    BEAR_TREND = "BEAR_TREND"
    RANGE = "RANGE"


@dataclass
class ZoneState:
    zone_id: str
    kind: Literal["OB", "FVG"]
    direction: Direction
    lower: float
    upper: float
    midpoint: float
    created_bar_idx: int
    confirmed_bar_idx: int
    created_time: datetime
    atr_at_creation: float
    status: ZoneStatus = ZoneStatus.ACTIVE
    retest_count: int = 0
    max_fill_pct: float = 0.0
    expires_at_bar_idx: Optional[int] = None


@dataclass
class SweepEvent:
    event_id: str
    direction: Direction
    swept_level: float
    pivot_origin_idx: int
    pivot_confirmed_idx: int
    bar_idx: int
    bar_close_time: datetime
    penetration_atr: float
    reclaim_atr: float
    consumed: bool = False


def _zone_to_dict(zone: ZoneState) -> dict:
    data = asdict(zone)
    data["status"] = zone.status.value
    data["created_time"] = zone.created_time.isoformat()
    return data


def _zone_from_dict(data: dict) -> ZoneState:
    values = dict(data)
    values["status"] = ZoneStatus(values.get("status", ZoneStatus.ACTIVE))
    created = values.get("created_time")
    if isinstance(created, str):
        values["created_time"] = datetime.fromisoformat(created)
    return ZoneState(**values)


def _sweep_to_dict(sweep: SweepEvent) -> dict:
    data = asdict(sweep)
    data["bar_close_time"] = sweep.bar_close_time.isoformat()
    return data


def _sweep_from_dict(data: dict) -> SweepEvent:
    values = dict(data)
    ts = values.get("bar_close_time")
    if isinstance(ts, str):
        values["bar_close_time"] = datetime.fromisoformat(ts)
    return SweepEvent(**values)


@dataclass
class SMCRegistry:
    symbol: str
    timeframe: str
    max_active_per_kind: int = 8
    max_zone_age_bars: int = 120
    regime: MarketRegime = MarketRegime.RANGE
    last_confirmed_swing_high: Optional[float] = None
    last_confirmed_swing_low: Optional[float] = None
    zones: Dict[str, ZoneState] = field(default_factory=dict)
    recent_sweeps: List[SweepEvent] = field(default_factory=list)
    last_bar_idx: int = -1

    def update_zone_on_closed_bar(
        self,
        bar_idx: int,
        bar_low: float,
        bar_high: float,
        bar_close: float,
    ) -> None:
        self.last_bar_idx = max(self.last_bar_idx, int(bar_idx))
        for z in self.zones.values():
            if z.status in (ZoneStatus.MITIGATED, ZoneStatus.EXPIRED):
                continue

            if z.expires_at_bar_idx is not None and bar_idx >= z.expires_at_bar_idx:
                z.status = ZoneStatus.EXPIRED
                continue

            if (bar_idx - z.created_bar_idx) > self.max_zone_age_bars:
                z.status = ZoneStatus.EXPIRED
                continue

            height = max(z.upper - z.lower, 1e-9)

            if z.direction == "BULL":
                if bar_close < z.lower:
                    z.status = ZoneStatus.MITIGATED
                    continue
                if bar_low <= z.upper:
                    z.retest_count += 1
                    fill = min(1.0, max(0.0, (z.upper - bar_low) / height))
                    z.max_fill_pct = max(z.max_fill_pct, fill)
                    z.status = ZoneStatus.MITIGATED if fill >= 0.99 else ZoneStatus.PARTIAL
            else:
                if bar_close > z.upper:
                    z.status = ZoneStatus.MITIGATED
                    continue
                if bar_high >= z.lower:
                    z.retest_count += 1
                    fill = min(1.0, max(0.0, (bar_high - z.lower) / height))
                    z.max_fill_pct = max(z.max_fill_pct, fill)
                    z.status = ZoneStatus.MITIGATED if fill >= 0.99 else ZoneStatus.PARTIAL

        self._prune_bounded()

    def register_zone(self, zone: ZoneState) -> None:
        self.zones[zone.zone_id] = zone
        self._prune_bounded()

    def register_sweep(self, sweep: SweepEvent, max_sweeps: int = 32) -> None:
        self.recent_sweeps.append(sweep)
        if len(self.recent_sweeps) > max_sweeps:
            self.recent_sweeps = self.recent_sweeps[-max_sweeps:]

    def _prune_bounded(self) -> None:
        inactive = [
            k for k, z in self.zones.items()
            if z.status in (ZoneStatus.MITIGATED, ZoneStatus.EXPIRED)
        ]
        for k in inactive:
            del self.zones[k]

        for kind in ("OB", "FVG"):
            active_ids = [
                k for k, z in self.zones.items()
                if z.kind == kind and z.status in (ZoneStatus.ACTIVE, ZoneStatus.PARTIAL)
            ]
            if len(active_ids) > self.max_active_per_kind:
                active_ids.sort(key=lambda k: self.zones[k].created_bar_idx)
                for k in active_ids[: len(active_ids) - self.max_active_per_kind]:
                    del self.zones[k]

    def to_snapshot(self) -> dict:
        return {
            "version": 1,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "max_active_per_kind": self.max_active_per_kind,
            "max_zone_age_bars": self.max_zone_age_bars,
            "regime": self.regime.value,
            "last_confirmed_swing_high": self.last_confirmed_swing_high,
            "last_confirmed_swing_low": self.last_confirmed_swing_low,
            "last_bar_idx": self.last_bar_idx,
            "zones": [_zone_to_dict(z) for z in self.zones.values()],
            "recent_sweeps": [_sweep_to_dict(s) for s in self.recent_sweeps],
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "SMCRegistry":
        reg = cls(
            symbol=str(snapshot["symbol"]),
            timeframe=str(snapshot["timeframe"]),
            max_active_per_kind=int(snapshot.get("max_active_per_kind", 8)),
            max_zone_age_bars=int(snapshot.get("max_zone_age_bars", 120)),
            regime=MarketRegime(snapshot.get("regime", MarketRegime.RANGE)),
            last_confirmed_swing_high=snapshot.get("last_confirmed_swing_high"),
            last_confirmed_swing_low=snapshot.get("last_confirmed_swing_low"),
            last_bar_idx=int(snapshot.get("last_bar_idx", -1)),
        )
        reg.zones = {
            z.zone_id: z
            for z in (_zone_from_dict(d) for d in snapshot.get("zones", []))
        }
        reg.recent_sweeps = [
            _sweep_from_dict(d) for d in snapshot.get("recent_sweeps", [])
        ]
        return reg
