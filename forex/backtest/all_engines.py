"""All-engine replay manifest, concept adapters, and coverage tracking.

The 16 concept engines below are intentionally NOT registered in
``StrategyRegistry``. They are exercised only by the offline all-engine runner.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from forex.analysis.asian_range import AsianRangeEngine
from forex.analysis.balanced_price_range import BprEngine
from forex.analysis.bos_continuation import BOSContinuationEngine
from forex.analysis.bread_butter_buy import BreadButterBuyEngine
from forex.analysis.bread_butter_sell import BreadButterSellEngine
from forex.analysis.breaker_blocks import BreakerBlockEngine
from forex.analysis.breaker_reversal import BreakerReversalEngine
from forex.analysis.candle_range_theory import CrtEngine
from forex.analysis.context import MarketContextEngine
from forex.analysis.contradiction import ContradictionEngine
from forex.analysis.daily_bias import DailyBiasEngine
from forex.analysis.dol import DOLEngine
from forex.analysis.flip_zone import FlipZoneEngine
from forex.analysis.fractal_inversion import FractalInversionEngine
from forex.analysis.friday_seek_destroy import FridaySeekDestroyEngine
from forex.analysis.fvg import FVGEngine
from forex.analysis.fvg_entry import FVGEntryEngine
from forex.analysis.inducement import InducementEngine
from forex.analysis.inducement_resistant import InducementResistantEngine
from forex.analysis.judas_swing import JudasSwingEngine
from forex.analysis.liquidity import LiquidityEngine
from forex.analysis.market_structure import MarketStructureEngine
from forex.analysis.metrics import EngineMetrics
from forex.analysis.microstructure import MicrostructureEngine
from forex.analysis.mitigation_blocks import MitigationBlockEngine
from forex.analysis.mitigation_entry import MitigationEntryEngine
from forex.analysis.mtf_top_down import MtfTopDownEngine
from forex.analysis.order_block_retest import OrderBlockRetestEngine
from forex.analysis.order_blocks import OrderBlockEngine
from forex.analysis.order_flow import OrderFlowEngine
from forex.analysis.ote import OTEEngine
from forex.analysis.pd_array import PdArrayEngine
from forex.analysis.poc import POCEngine
from forex.analysis.poi import PoiEngine
from forex.analysis.power_of_three import PowerOfThreeEngine
from forex.analysis.premium_discount import PremiumDiscountEngine
from forex.analysis.premium_discount_entry import PremiumDiscountEntryEngine
from forex.analysis.retest import RetestEngine
from forex.analysis.session import SessionEngine
from forex.analysis.signal_engine import SignalEngine
from forex.analysis.spread import SpreadEngine
from forex.analysis.supply_demand import SupplyDemandEngine
from forex.analysis.supply_demand_zone import SupplyDemandZoneEngine
from forex.analysis.sweep_mss_model import SweepMSSEngine
from forex.analysis.thirty_pips_day import ThirtyPipsDayEngine
from forex.analysis.venom import VenomEngine
from forex.analysis.volatility import VolatilityEngine
from forex.analysis.volume_profile import VolumeProfileEngine

CONCEPT_VERSION = "concept-v1"
STATUSES = ("SIGNAL", "NO_SETUP", "INSUFFICIENT_HISTORY", "ERROR")


@dataclass
class ConceptSpec:
    name: str
    engine_cls: Any
    module: str
    timeframe: int
    min_bars: int
    setup_events: tuple[str, ...]
    version: str = CONCEPT_VERSION


CONCEPT_SPECS: tuple[ConceptSpec, ...] = (
    ConceptSpec("asian_range", AsianRangeEngine, "asian_range", 900, 3, ("AR_HIGH_SWEPT", "AR_LOW_SWEPT")),
    ConceptSpec("balanced_price_range", BprEngine, "balanced_price_range", 900, 5, ("BPR_FORMED",)),
    ConceptSpec("bread_butter_buy", BreadButterBuyEngine, "bread_butter_buy", 300, 112, ("BB_IN_BAND",)),
    ConceptSpec("bread_butter_sell", BreadButterSellEngine, "bread_butter_sell", 300, 112, ("BBS_IN_BAND",)),
    ConceptSpec("breaker_blocks", BreakerBlockEngine, "breaker_blocks", 900, 15, ("BB_ROLE_FLIPPED",)),
    ConceptSpec("candle_range_theory", CrtEngine, "candle_range_theory", 900, 10, ("CRT_SWEPT_HIGH", "CRT_SWEPT_LOW")),
    ConceptSpec("flip_zone", FlipZoneEngine, "flip_zone", 900, 3, ("FZ_POLARITY_FLIPPED",)),
    ConceptSpec("fractal_inversion", FractalInversionEngine, "fractal_inversion", 300, 240, ("FI_CONFIRMED_LONG", "FI_CONFIRMED_SHORT")),
    ConceptSpec("friday_seek_destroy", FridaySeekDestroyEngine, "friday_seek_destroy", 900, 20, ("FSD_DESTROYED",)),
    ConceptSpec("inducement", InducementEngine, "inducement", 900, 10, ("IDM_HELD",)),
    ConceptSpec("judas_swing", JudasSwingEngine, "judas_swing", 900, 10, ("JS_JUDAS_DETECTED",)),
    ConceptSpec("mitigation_blocks", MitigationBlockEngine, "mitigation_blocks", 900, 10, ("MB_MITIGATED",)),
    ConceptSpec("pd_array", PdArrayEngine, "pd_array", 900, 3, ()),
    ConceptSpec("power_of_three", PowerOfThreeEngine, "power_of_three", 900, 10, ("P3_DISTRIBUTION",)),
    ConceptSpec("thirty_pips_day", ThirtyPipsDayEngine, "thirty_pips_day", 300, 112, ("TPD_IN_BAND",)),
    ConceptSpec("venom", VenomEngine, "venom", 900, 10, ("VN_STRIKE_DOWN", "VN_STRIKE_UP")),
)

# engine class name, module, role, linked strategy, default timeframe, min bars
_MANIFEST_ROWS: tuple[tuple[str, Any, str, str, str, int, int], ...] = (
    # Infrastructure
    ("SignalEngine", SignalEngine, "signal_engine", "infrastructure", "", 900, 3),
    ("MarketContextEngine", MarketContextEngine, "context", "infrastructure", "", 60, 2),
    ("ContradictionEngine", ContradictionEngine, "contradiction", "infrastructure", "", 900, 3),
    ("EngineMetrics", EngineMetrics, "metrics", "infrastructure", "", 60, 2),
    # Shared market-analysis engines
    ("LiquidityEngine", LiquidityEngine, "liquidity", "shared_market", "", 900, 3),
    ("MarketStructureEngine", MarketStructureEngine, "market_structure", "shared_market", "", 900, 3),
    ("MicrostructureEngine", MicrostructureEngine, "microstructure", "shared_market", "", 60, 2),
    ("OrderBlockEngine", OrderBlockEngine, "order_blocks", "shared_market", "", 900, 3),
    ("OrderFlowEngine", OrderFlowEngine, "order_flow", "shared_market", "", 60, 2),
    ("POCEngine", POCEngine, "poc", "shared_market", "", 900, 3),
    ("PoiEngine", PoiEngine, "poi", "shared_market", "", 900, 3),
    ("RetestEngine", RetestEngine, "retest", "shared_market", "", 300, 3),
    ("SessionEngine", SessionEngine, "session", "shared_market", "", 60, 2),
    ("SpreadEngine", SpreadEngine, "spread", "shared_market", "", 60, 2),
    ("SupplyDemandEngine", SupplyDemandEngine, "supply_demand", "shared_market", "", 900, 3),
    ("VolatilityEngine", VolatilityEngine, "volatility", "shared_market", "", 60, 2),
    ("VolumeProfileEngine", VolumeProfileEngine, "volume_profile", "shared_market", "", 60, 2),
    ("FVGEngine", FVGEngine, "fvg", "shared_market", "", 900, 3),
    # ICT leaf concept engines (linked to the 14 registered ict_* strategies)
    ("PremiumDiscountEngine", PremiumDiscountEngine, "premium_discount", "ict_leaf_concept", "ict_premium_discount", 900, 3),
    ("OTEEngine", OTEEngine, "ote", "ict_leaf_concept", "ict_ote", 900, 3),
    ("DOLEngine", DOLEngine, "dol", "ict_leaf_concept", "ict_dol", 3600, 3),
    ("DailyBiasEngine", DailyBiasEngine, "daily_bias", "ict_leaf_concept", "ict_daily_bias", 14400, 3),
    ("OrderBlockRetestEngine", OrderBlockRetestEngine, "order_block_retest", "ict_leaf_concept", "ict_order_block_retest", 900, 3),
    ("FVGEntryEngine", FVGEntryEngine, "fvg_entry", "ict_leaf_concept", "ict_fvg_entry", 900, 3),
    ("BreakerReversalEngine", BreakerReversalEngine, "breaker_reversal", "ict_leaf_concept", "ict_breaker_reversal", 900, 3),
    ("MitigationEntryEngine", MitigationEntryEngine, "mitigation_entry", "ict_leaf_concept", "ict_mitigation_entry", 900, 3),
    ("SupplyDemandZoneEngine", SupplyDemandZoneEngine, "supply_demand_zone", "ict_leaf_concept", "ict_supply_demand_zone", 900, 3),
    ("PremiumDiscountEntryEngine", PremiumDiscountEntryEngine, "premium_discount_entry", "ict_leaf_concept", "ict_premium_discount_entry", 900, 3),
    ("InducementResistantEngine", InducementResistantEngine, "inducement_resistant", "ict_leaf_concept", "ict_inducement_resistant", 900, 3),
    ("BOSContinuationEngine", BOSContinuationEngine, "bos_continuation", "ict_leaf_concept", "ict_bos_continuation", 900, 3),
    ("MtfTopDownEngine", MtfTopDownEngine, "mtf_top_down", "ict_leaf_concept", "ict_mtf_top_down", 900, 3),
    ("SweepMSSEngine", SweepMSSEngine, "sweep_mss_model", "ict_leaf_concept", "ict_sweep_mss", 900, 3),
)

ENGINE_MANIFEST: dict[str, dict[str, Any]] = {
    name: {
        "engine_class": name,
        "module": f"forex.analysis.{module}",
        "role": role,
        "linked_strategy": linked,
        "timeframe": tf,
        "min_bars": min_bars,
    }
    for name, _, module, role, linked, tf, min_bars in _MANIFEST_ROWS
}
for _spec in CONCEPT_SPECS:
    ENGINE_MANIFEST[_spec.engine_cls.__name__] = {
        "engine_class": _spec.engine_cls.__name__,
        "module": f"forex.analysis.{_spec.module}",
        "role": "unregistered_concept",
        "linked_strategy": "",
        "timeframe": _spec.timeframe,
        "min_bars": _spec.min_bars,
    }

LEAF_STRATEGY_TO_ENGINE = {
    row["linked_strategy"]: name
    for name, row in ENGINE_MANIFEST.items()
    if row["role"] == "ict_leaf_concept"
}


@dataclass
class EngineReport:
    engine_class: str
    module: str
    role: str
    linked_strategy: str = ""
    timeframe: int = 0
    min_bars: int = 0
    bars_seen: int = 0
    calls: int = 0
    events: int = 0
    setups: int = 0
    signals: int = 0
    orders: int = 0
    fills: int = 0
    unfilled: int = 0
    no_levels: int = 0
    errors: list[str] = field(default_factory=list)
    status: str = "NO_SETUP"
    reason: str = ""
    version: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    signal_ids: list[str] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)
    fill_ids: list[str] = field(default_factory=list)
    sufficient: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EngineCoverageTracker:
    def __init__(self) -> None:
        self.reports: dict[str, EngineReport] = {}
        for name, meta in ENGINE_MANIFEST.items():
            self.reports[name] = EngineReport(
                engine_class=name,
                module=meta["module"],
                role=meta["role"],
                linked_strategy=meta["linked_strategy"],
                timeframe=meta["timeframe"],
                min_bars=meta["min_bars"],
            )

    def get(self, engine_class: str) -> EngineReport:
        return self.reports[engine_class]

    def record_call(self, engine_class: str, *, bars: int | None = None, events: int = 0,
                    params: dict | None = None, version: str = "") -> None:
        report = self.reports.get(engine_class)
        if report is None:
            return
        report.calls += 1
        if bars is not None and bars > report.bars_seen:
            report.bars_seen = bars
        report.events += int(events)
        if params is not None:
            report.params = params
        if version:
            report.version = version

    def record_error(self, engine_class: str, exc: Exception) -> None:
        report = self.reports.get(engine_class)
        if report is None:
            return
        report.calls += 1
        report.errors.append(f"{type(exc).__name__}: {exc}")

    def record_setup(self, engine_class: str, signal_id: str, *, no_levels: bool) -> None:
        report = self.reports.get(engine_class)
        if report is None:
            return
        report.setups += 1
        report.signals += 1
        report.signal_ids.append(signal_id)
        if no_levels:
            report.no_levels += 1

    def record_trade(self, engine_class: str | None, trade: dict) -> None:
        if not engine_class:
            return
        report = self.reports.get(engine_class)
        if report is None:
            return
        if trade.get("order_id"):
            report.orders += 1
            report.order_ids.append(trade["order_id"])
        status = trade.get("order_status")
        if status == "FILLED":
            report.fills += 1
            if trade.get("fill_id"):
                report.fill_ids.append(trade["fill_id"])
        elif status == "UNFILLED":
            report.unfilled += 1
        elif status == "NO_LEVELS":
            report.no_levels += 1

    def finalize(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for report in self.reports.values():
            report.sufficient = report.bars_seen >= report.min_bars and report.min_bars > 0
            if report.errors:
                report.status = "ERROR"
                report.reason = "; ".join(report.errors[:3])
            elif report.calls == 0:
                report.status = "ERROR"
                report.reason = "engine was not exercised during replay"
            elif report.signals > 0:
                report.status = "SIGNAL"
                report.reason = f"{report.signals} setup(s) emitted"
            elif not report.sufficient:
                report.status = "INSUFFICIENT_HISTORY"
                report.reason = (
                    f"{report.bars_seen} bars seen < {report.min_bars} required "
                    f"on {report.timeframe}s timeframe"
                )
            else:
                report.status = "NO_SETUP"
                if not report.reason:
                    report.reason = "engine exercised; no setup emitted"
            out.append(report.to_dict())
        return out


def record_leaf_strategy_engine(tracker: EngineCoverageTracker, strategy_name: str,
                                bars_by_tf: dict[int, int], signal_id: str | None = None,
                                no_levels: bool = False) -> None:
    engine_class = LEAF_STRATEGY_TO_ENGINE.get(strategy_name)
    if not engine_class:
        return
    report = tracker.get(engine_class)
    bars = bars_by_tf.get(report.timeframe, 0)
    tracker.record_call(engine_class, bars=bars, version="strategy-linked")
    if signal_id:
        tracker.record_setup(engine_class, signal_id, no_levels=no_levels)


def _first_positive(payload: dict, *keys: str) -> float:
    for key in keys:
        try:
            value = float(payload.get(key) or 0.0)
        except (TypeError, ValueError):
            continue
        if value > 0.0:
            return value
    return 0.0


def extract_concept_setup(spec: ConceptSpec, payload: dict, event_name: str) -> dict[str, Any] | None:
    """Map an engine event payload to a directional setup; never fabricate levels."""
    if spec.name == "asian_range":
        direction = {"AR_HIGH_SWEPT": "SELL", "AR_LOW_SWEPT": "BUY"}.get(event_name)
        if not direction:
            return None
        return {"direction": direction, "entry": 0.0, "stop": 0.0, "target": 0.0,
                "no_levels_reason": "Asian range exposes range/sweep levels only; no explicit entry/stop/target"}
    if spec.name == "balanced_price_range":
        if event_name != "BPR_FORMED":
            return None
        raw = str(payload.get("direction") or "").upper()
        direction = "BUY" if raw in ("BULLISH", "BUY", "LONG") else "SELL" if raw in ("BEARISH", "SELL", "SHORT") else ""
        if not direction:
            return None
        return {"direction": direction, "entry": 0.0, "stop": 0.0, "target": 0.0,
                "no_levels_reason": "BPR exposes a balanced zone only; no explicit entry/stop/target"}
    if spec.name == "bread_butter_buy":
        if event_name != "BB_IN_BAND":
            return None
        direction = "BUY"
    elif spec.name == "bread_butter_sell":
        if event_name != "BBS_IN_BAND":
            return None
        direction = "SELL"
    elif spec.name == "breaker_blocks":
        if event_name != "BB_ROLE_FLIPPED":
            return None
        role = str(payload.get("role") or "").upper()
        direction = "BUY" if role == "DEMAND" else "SELL" if role == "SUPPLY" else ""
        if not direction:
            return None
    elif spec.name == "candle_range_theory":
        direction = {"CRT_SWEPT_HIGH": "SELL", "CRT_SWEPT_LOW": "BUY"}.get(event_name)
        if not direction:
            return None
    elif spec.name == "flip_zone":
        if event_name != "FZ_POLARITY_FLIPPED":
            return None
        after = str(payload.get("direction_after") or "").upper()
        direction = "BUY" if after == "DEMAND" else "SELL" if after == "SUPPLY" else ""
        if not direction:
            return None
    elif spec.name == "fractal_inversion":
        direction = {"FI_CONFIRMED_LONG": "BUY", "FI_CONFIRMED_SHORT": "SELL"}.get(event_name)
        if not direction:
            return None
    elif spec.name == "friday_seek_destroy":
        if event_name != "FSD_DESTROYED":
            return None
        raw = str(payload.get("direction") or "").upper()
        direction = "BUY" if raw in ("LONG", "BULLISH") else "SELL" if raw in ("SHORT", "BEARISH") else ""
        if not direction:
            return None
    elif spec.name == "inducement":
        if event_name != "IDM_HELD":
            return None
        raw = str(payload.get("direction") or "").upper()
        direction = "BUY" if raw == "BULLISH" else "SELL" if raw == "BEARISH" else ""
        if not direction:
            return None
    elif spec.name == "judas_swing":
        if event_name != "JS_JUDAS_DETECTED":
            return None
        state = str(payload.get("state") or "").upper()
        direction = "BUY" if state == "BULLISH_JUDAS" else "SELL" if state == "BEARISH_JUDAS" else ""
        if not direction:
            return None
    elif spec.name == "mitigation_blocks":
        if event_name != "MB_MITIGATED":
            return None
        raw = str(payload.get("direction") or "").upper()
        direction = "BUY" if raw == "BULLISH" else "SELL" if raw == "BEARISH" else ""
        if not direction:
            return None
    elif spec.name == "power_of_three":
        if event_name != "P3_DISTRIBUTION":
            return None
        raw = str(payload.get("distribution_direction") or "").upper()
        direction = "BUY" if raw == "UP" else "SELL" if raw == "DOWN" else ""
        if not direction:
            return None
    elif spec.name == "thirty_pips_day":
        if event_name != "TPD_IN_BAND":
            return None
        raw = str(payload.get("direction") or "").upper()
        direction = "BUY" if raw in ("LONG", "BULLISH") else "SELL" if raw in ("SHORT", "BEARISH") else ""
        if not direction:
            return None
    elif spec.name == "venom":
        direction = {"VN_STRIKE_DOWN": "BUY", "VN_STRIKE_UP": "SELL"}.get(event_name)
        if not direction:
            return None
    elif spec.name == "pd_array":
        return None
    else:
        return None

    entry = _first_positive(payload, "entry_price", "destroy_price", "entry")
    stop = _first_positive(payload, "stop_price", "stop_loss", "stop")
    target = _first_positive(payload, "target_price", "take_profit", "target")
    has_levels = entry > 0.0 and stop > 0.0 and target > 0.0
    if not has_levels:
        if spec.name in ("power_of_three", "venom", "candle_range_theory"):
            reason = "concept publishes a target but no explicit stop-loss; entry/stop not fabricated"
        else:
            reason = "concept event has no explicit entry/stop/target; levels not fabricated"
        entry = stop = target = 0.0
    else:
        reason = ""
    return {"direction": direction, "entry": entry, "stop": stop, "target": target,
            "no_levels_reason": reason}


def _to_epoch(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        try:
            return float(value.timestamp())
        except Exception:
            return value
    return value


def _module_candles(candles: list[dict]) -> list[dict]:
    out: list[dict] = []
    for c in candles or []:
        if not isinstance(c, dict):
            continue
        row = dict(c)
        for key in ("open_time", "time", "timestamp", "close_time"):
            if key in row:
                row[key] = _to_epoch(row.get(key))
        out.append(row)
    return out


def run_concept_spec(
    spec: ConceptSpec,
    engine: Any,
    candles: list[dict],
    tf: int,
    symbol: str,
    tracker: EngineCoverageTracker,
    zones: list[dict] | None = None,
) -> list[dict[str, Any]]:
    """Run one concept engine causally and return emitted setup payloads."""
    params: dict[str, Any] = {}
    config = getattr(engine, "config", None)
    if config is not None:
        try:
            params = asdict(config)
        except TypeError:
            params = {}
    report = tracker.get(spec.engine_cls.__name__)
    report.params = params
    report.version = spec.version
    report.timeframe = spec.timeframe
    report.min_bars = spec.min_bars

    module_candles = _module_candles(candles)
    if len(candles) < 2:
        tracker.record_call(spec.engine_cls.__name__, bars=len(candles), params=params, version=spec.version)
        return []
    if len(candles) < spec.min_bars:
        tracker.record_call(spec.engine_cls.__name__, bars=len(candles), params=params, version=spec.version)
        report.reason = f"only {len(candles)} bars available; need {spec.min_bars}"
        return []
    if report.reason.startswith("only ") and "bars available" in report.reason:
        report.reason = ""

    try:
        if spec.name == "flip_zone":
            events = engine.analyze(module_candles, tf=tf, symbol=symbol, zones=zones or [])
        elif spec.name == "pd_array":
            events = engine.analyze(module_candles, tf=tf, symbol=symbol, zones=zones or [], context={})
        else:
            events = engine.analyze(module_candles, tf=tf, symbol=symbol)
    except Exception as exc:  # noqa: BLE001 - report per-engine failure, keep replay causal
        tracker.record_error(spec.engine_cls.__name__, exc)
        return []

    events = events or []
    tracker.record_call(
        spec.engine_cls.__name__,
        bars=len(candles), events=len(events), params=params, version=spec.version,
    )
    setups: list[dict[str, Any]] = []
    for payload in events:
        event_name = str(payload.get("event") or "") if isinstance(payload, dict) else ""
        if spec.name == "pd_array":
            if event_name == "PD_ARRAY_CLASSIFIED":
                matched = bool(payload.get("matched"))
                report.reason = (
                    "informational classifier emitted PD_ARRAY_CLASSIFIED"
                    if matched else "informational classifier; no directional levels"
                )
            continue
        setup = extract_concept_setup(spec, payload or {}, event_name)
        if setup is None:
            continue
        setup["event"] = event_name
        setup["payload"] = payload or {}
        setup["params"] = params
        setup["version"] = spec.version
        setup["engine_class"] = spec.engine_cls.__name__
        setup["concept"] = spec.name
        setup["timeframe"] = spec.timeframe
        setups.append(setup)

    if spec.name == "friday_seek_destroy" and not setups:
        state = ""
        try:
            active = engine.get_active(limit=1)
            if active:
                state = str(active[-1].get("state") or "")
        except Exception:
            state = ""
        if state in ("NOT_FRIDAY", "NO_WEEK_RANGE"):
            report.reason = f"Friday/week-range history unavailable ({state}) on this dataset"

    return setups
