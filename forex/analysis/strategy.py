"""
Strategy interface + registry (improve.md §20 — Phase 7).

Replaces the hardcoded if/elif dispatch in SignalEngine.evaluate() with a
registry of pluggable strategies. Every strategy reports its full status via
``StrategyReport`` (active/inactive, applicable, direction, preconditions,
confirmations, missing confirmations, invalidations, confidence, candidate
setup, reason) so the UI (§45) and strategy-agreement logic (§21) can surface
disagreement instead of hiding it.

The actual signal-building logic stays in SignalEngine (``_evaluate_confluence``
/ ``_evaluate_mtf``); a strategy's ``evaluate`` produces a *status report* by
delegating to the engine's analysis helpers (``_analyze_confluence`` /
``_analyze_mtf``). This keeps the strategy layer thin and the business logic in
one place.
"""
from __future__ import annotations

import copy
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Optional, Type

from forex.analysis.context import MarketContextState

logger = logging.getLogger("forex.analysis.strategy")


def _bias_to_direction(bias: str) -> str:
    """Map a context bias/regime string to a StrategyReport direction."""
    if not bias:
        return "NEUTRAL"
    b = bias.lower()
    if "bull" in b or b == "buy":
        return "BULLISH"
    if "bear" in b or b == "sell":
        return "BEARISH"
    return "NEUTRAL"


@dataclass
class StrategyReport:
    """Full status of one strategy for one symbol (improve.md §20)."""

    name: str
    active: bool
    applicable: bool
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    preconditions: list[str] = field(default_factory=list)
    confirmations: list[str] = field(default_factory=list)
    missing_confirmations: list[str] = field(default_factory=list)
    invalidations: list[str] = field(default_factory=list)
    confidence: float = 0.0  # 0-100
    candidate_setup: Optional[dict] = None  # entry/sl/tp (+ rr) when a setup exists
    reason: str = ""
    strategy_id: str = ""
    version: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "active": self.active,
            "applicable": self.applicable,
            "direction": self.direction,
            "preconditions": self.preconditions,
            "confirmations": self.confirmations,
            "missing_confirmations": self.missing_confirmations,
            "invalidations": self.invalidations,
            "confidence": self.confidence,
            "candidate_setup": self.candidate_setup,
            "reason": self.reason,
            "strategy_id": self.strategy_id,
            "version": self.version,
            "params": self.params,
        }


class Strategy(ABC):
    """Base class for all trading strategies."""

    name: str = ""  # registry key — must be set by subclasses
    version: str = "1.0.0"
    PARAMS: tuple[str, ...] = ()
    DEFAULT_PARAMS: dict[str, Any] = {}
    REQUIRED_PARAMS: tuple[str, ...] = ()

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        evaluate = cls.__dict__.get("evaluate")
        if evaluate is not None and not getattr(evaluate, "_strategy_metadata_wrapped", False):
            @wraps(evaluate)
            def wrapped(self, *args, **kwargs):
                report = evaluate(self, *args, **kwargs)
                if isinstance(report, StrategyReport):
                    self.attach_metadata(report)
                return report

            wrapped._strategy_metadata_wrapped = True
            setattr(cls, "evaluate", wrapped)

    def __init__(self, params: Optional[dict[str, Any]] = None) -> None:
        if params is not None and not isinstance(params, dict):
            raise TypeError("strategy params must be a dict or None")
        unknown = sorted(set(params or {}) - set(self.PARAMS))
        if unknown:
            raise ValueError(f"unknown config override: {', '.join(unknown)}")
        merged = copy.deepcopy(self.DEFAULT_PARAMS)
        merged.update(copy.deepcopy(params or {}))
        missing = [p for p in self.REQUIRED_PARAMS if p not in merged or merged[p] is None]
        if missing:
            raise ValueError(f"missing required strategy params: {', '.join(missing)}")
        self.params = merged
        self._explicit_params = set(params or {})
        self.initialize()

    def initialize(self) -> None:
        """Set up instance state from the copied params."""

    def metadata(self) -> dict[str, Any]:
        return {
            "strategy_id": self.name,
            "version": self.version,
            "params": copy.deepcopy(self.params),
        }

    def attach_metadata(self, report: StrategyReport) -> StrategyReport:
        meta = self.metadata()
        report.strategy_id = meta["strategy_id"]
        report.version = meta["version"]
        report.params = meta["params"]
        return report

    @abstractmethod
    def evaluate(
        self,
        symbol: str,
        context: Optional[MarketContextState],
        engine: Any,
        for_signals: bool = False,
    ) -> StrategyReport:
        """
        Report this strategy's status against the shared market context.

        ``for_signals=True`` runs the heavier contradiction check so the report
        includes INVALIDATE reasons (used by get_strategy_reports). The hot
        signal path passes ``for_signals=False`` to avoid double-running the
        contradiction engine that SignalEngine.evaluate() runs again when it
        builds the actual signal.
        """
        ...


class StrategyRegistry:
    """Dict-based registry of strategy classes keyed by ``Strategy.name``."""

    _registry: dict[str, Type[Strategy]] = {}

    @classmethod
    def register(cls, strategy_cls: Type[Strategy]) -> Type[Strategy]:
        if not strategy_cls.name:
            raise ValueError(
                f"{strategy_cls.__name__} must define a non-empty 'name' class attribute"
            )
        unknown = set(strategy_cls.DEFAULT_PARAMS) - set(strategy_cls.PARAMS)
        if unknown:
            raise ValueError(
                f"{strategy_cls.__name__} DEFAULT_PARAMS contains undeclared params: {sorted(unknown)}"
            )
        cls._registry[strategy_cls.name] = strategy_cls
        logger.debug("[STRATEGY] registered %s as '%s'", strategy_cls.__name__, strategy_cls.name)
        return strategy_cls

    @classmethod
    def get(cls, name: str) -> Optional[Type[Strategy]]:
        return cls._registry.get(name)

    @classmethod
    def all(cls) -> list[Type[Strategy]]:
        return list(cls._registry.values())

    @classmethod
    def names(cls) -> list[str]:
        return list(cls._registry.keys())


def register_strategy(strategy_cls: Type[Strategy]) -> Type[Strategy]:
    """Decorator form of ``StrategyRegistry.register``."""
    return StrategyRegistry.register(strategy_cls)


from forex.analysis.malaysian_snr_strategy import MalysianStrategy  # noqa: E402

# Register Malaysian SNR as a standalone strategy identity.
MalysianStrategy = register_strategy(MalysianStrategy)


@register_strategy
class MovingAveragesStrategy(Strategy):
    """Wraps the multi-timeframe (Moving_averages) SMA-alignment logic."""

    name = "Moving_averages"
    PARAMS = (
        "timeframes",
        "sma_period",
        "bars_per_timeframe",
        "min_agreeing_timeframes",
        "max_confidence_score",
    )
    DEFAULT_PARAMS = {
        "timeframes": {
            "1M": 1, "5M": 5, "15M": 15, "30M": 30,
            "1H": 60, "4H": 240, "1D": 1440,
        },
        "sma_period": 10,
        "bars_per_timeframe": 20,
        "min_agreeing_timeframes": 4,
        "max_confidence_score": 89.0,
    }

    def evaluate(
        self,
        symbol: str,
        context: Optional[MarketContextState],
        engine: Any,
        for_signals: bool = False,
    ) -> StrategyReport:
        return engine._analyze_mtf(symbol, for_signals=for_signals, params=self.params)


@register_strategy
class OrderBlockStrategy(Strategy):
    """Reports status from the most recent active order block in context/engines."""

    name = "order_block"
    PARAMS = ("timeframes", "active_states", "fallback_confidence")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 14400, 300),
        "active_states": ("VALID", "PARTIALLY_MITIGATED"),
        "fallback_confidence": 55.0,
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        obs = list((getattr(context, "order_blocks", None) or []))
        if not obs and engine is not None:
            for tf in self.params["timeframes"]:
                eng = (getattr(engine, "_obs", None) or {}).get(tf)
                if eng is None:
                    continue
                try:
                    for o in eng.get_active(limit=5):
                        obs.append(o.to_dict() if hasattr(o, "to_dict") else {
                            "direction": getattr(getattr(o, "direction", None), "name", str(getattr(o, "direction", ""))),
                            "state": getattr(getattr(o, "state", None), "name", str(getattr(o, "state", ""))),
                            "low": getattr(o, "low", None), "high": getattr(o, "high", None),
                            "quality_score": getattr(o, "quality_score", 50.0),
                        })
                except Exception:
                    pass
        if not obs:
            return StrategyReport(name="order_block", active=active, applicable=False, direction="NEUTRAL",
                preconditions=["an active order block exists"], missing_confirmations=["no order block in market context"],
                reason="no order blocks in market context")
        active_obs = [o for o in obs if o.get("state") in self.params["active_states"]]
        if not active_obs:
            return StrategyReport(name="order_block", active=active, applicable=False, direction="NEUTRAL",
                preconditions=["an active order block exists"], missing_confirmations=["no VALID/PARTIALLY_MITIGATED order block"],
                invalidations=["order block not in active state"], reason="order blocks present but none active/valid")
        ob = active_obs[-1]
        direction = "BULLISH" if ob.get("direction") in ("BULLISH_OB", "BULLISH") else "BEARISH" if ob.get("direction") in ("BEARISH_OB", "BEARISH") else "NEUTRAL"
        price = float(getattr(context, "current_price", 0.0) or 0.0)
        ob_low, ob_high = ob.get("low"), ob.get("high")
        near = ob_low is not None and ob_high is not None and price and float(ob_low) <= price <= float(ob_high)
        return StrategyReport(name="order_block", active=active, applicable=direction != "NEUTRAL", direction=direction,
            preconditions=["an active order block exists"],
            confirmations=[f"active OB {ob.get('direction')} state={ob.get('state')}"] + (["price inside order block zone"] if near else []),
            missing_confirmations=[] if near else ["price not yet at order block"],
            invalidations=[],
            confidence=float(ob.get("quality_score", 0.0) or self.params["fallback_confidence"]),
            candidate_setup={"entry_zone_low": ob_low, "entry_zone_high": ob_high} if ob_low is not None and ob_high is not None else None,
            reason=f"order block {ob.get('direction')} ({ob.get('state')})")


@register_strategy
class FVGStrategy(Strategy):
    """Reports status from the most recent FVG in context/engines."""

    name = "fvg"
    PARAMS = ("timeframes", "invalid_statuses")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 300, 14400),
        "invalid_statuses": ("FILLED", "INVALIDATED"),
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        fvgs = list((getattr(context, "fvgs", None) or []))
        if not fvgs and engine is not None:
            for tf in self.params["timeframes"]:
                eng = (getattr(engine, "_fvgs", None) or {}).get(tf)
                if eng is None:
                    continue
                try:
                    items = eng.get_active(symbol=symbol, timeframe=tf) if hasattr(eng, 'get_active') else []
                    for f in items:
                        fvgs.append(f.to_dict() if hasattr(f, 'to_dict') else {
                            "direction": getattr(f, "direction", None), "status": getattr(getattr(f, "status", None), "name", str(getattr(f, "status", ""))),
                            "lower_boundary": getattr(f, "lower_boundary", None), "upper_boundary": getattr(f, "upper_boundary", None),
                            "filled_percentage": getattr(f, "filled_percentage", 0.0),
                        })
                except Exception:
                    pass
        if not fvgs:
            return StrategyReport(name="fvg", active=active, applicable=False, direction="NEUTRAL", preconditions=["an FVG exists"], missing_confirmations=["no FVG in market context"], reason="no FVGs in market context")
        fvg = fvgs[-1]
        direction = "BULLISH" if fvg.get("direction") == "BULLISH" else "BEARISH" if fvg.get("direction") == "BEARISH" else "NEUTRAL"
        status = fvg.get("status")
        price = float(getattr(context, "current_price", 0.0) or 0.0)
        low_b, high_b = fvg.get("lower_boundary"), fvg.get("upper_boundary")
        in_fvg = low_b is not None and high_b is not None and price and float(low_b) <= price <= float(high_b)
        filled = float(fvg.get("filled_percentage", 0.0) or 0.0)
        confidence = round((1.0 - filled) * 100.0, 1)
        return StrategyReport(name="fvg", active=active, applicable=direction != "NEUTRAL" and status not in self.params["invalid_statuses"], direction=direction,
            preconditions=["an FVG exists"], confirmations=[f"FVG {fvg.get('direction')} status={status}"] + (["price inside FVG"] if in_fvg else []),
            missing_confirmations=[] if in_fvg else ["price not yet in FVG"], invalidations=["FVG filled/invalidated"] if status in self.params["invalid_statuses"] else [],
            confidence=confidence, candidate_setup={"entry_zone_low": low_b, "entry_zone_high": high_b} if low_b is not None and high_b is not None else None,
            reason=f"FVG {fvg.get('direction')} ({status}, fill={filled:.0%})")


@register_strategy
class LiquidityStrategy(Strategy):
    """Reports status from a recent liquidity sweep in context/engines."""

    name = "liquidity"
    PARAMS = ("timeframes", "confidence", "low_pools", "high_pools")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 300, 14400),
        "confidence": 55.0,
        "low_pools": frozenset({"EQUAL_LOW", "SWING_LOW", "PDL", "PWL", "SESSION_LOW", "RANGE_LOW", "LOW"}),
        "high_pools": frozenset({"EQUAL_HIGH", "SWING_HIGH", "PDH", "PWH", "SESSION_HIGH", "RANGE_HIGH", "HIGH"}),
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        sweeps = list((getattr(context, "liquidity_sweeps", None) or []))
        if not sweeps and engine is not None:
            for tf in self.params["timeframes"]:
                eng = (getattr(engine, "_liquidity", None) or {}).get(tf)
                if eng is None:
                    continue
                try:
                    for ev in eng.get_events(10):
                        if str(ev.get("event", "")).upper() == "SWEEP_DETECTED":
                            sweeps.append({"pool_type": ev.get("pool_type",""), "price": ev.get("price"), "state": "SWEPT"})
                except Exception:
                    pass
        if not sweeps:
            return StrategyReport(name="liquidity", active=active, applicable=False, direction="NEUTRAL", preconditions=["a liquidity sweep exists"], missing_confirmations=["no liquidity sweep in market context"], reason="no liquidity sweeps in market context")
        sweep = sweeps[-1]
        pool_type = (sweep.get("pool_type") or "").upper()
        _LOW_POOLS = self.params["low_pools"]
        _HIGH_POOLS = self.params["high_pools"]
        direction = "BULLISH" if pool_type in _LOW_POOLS or "LOW" in pool_type else "BEARISH" if pool_type in _HIGH_POOLS or "HIGH" in pool_type else "NEUTRAL"
        return StrategyReport(name="liquidity", active=active, applicable=direction != "NEUTRAL", direction=direction,
            preconditions=["a liquidity sweep exists"], confirmations=[f"sweep of {pool_type} @ {sweep.get('price')}"],
            missing_confirmations=[], invalidations=[],
            confidence=self.params["confidence"], reason=f"liquidity sweep {pool_type} -> {direction}")


@register_strategy
class StructureStrategy(Strategy):
    """Reports status from market structure bias in context/engines."""

    name = "structure"
    PARAMS = ("timeframes", "default_confidence")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 300, 14400),
        "default_confidence": 50.0,
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        bias = None
        if context is not None:
            bias = context.structure_state or context.market_structure or context.trend
        if not bias and engine is not None:
            for tf in self.params["timeframes"]:
                eng = (getattr(engine, "_structure_engines", None) or {}).get(tf)
                if eng is None:
                    continue
                try:
                    st = eng.get_state(tf)
                    b = str(getattr(getattr(st, "bias", None), "value", getattr(st, "bias", "")) or "")
                    if b:
                        bias = b
                        break
                except Exception:
                    pass
        direction = _bias_to_direction(bias)
        if not bias or direction == "NEUTRAL":
            return StrategyReport(name="structure", active=active, applicable=False, direction="NEUTRAL", preconditions=["structure state exists"], missing_confirmations=["no structure bias in context"], reason="no market structure bias in context")
        confidence = round(float(getattr(context, "trend_strength", 0.0) or 0.0) * 100.0, 1) if context else self.params["default_confidence"]
        if confidence <= 0:
            confidence = self.params["default_confidence"]
        return StrategyReport(name="structure", active=active, applicable=True, direction=direction, preconditions=["structure state exists"], confirmations=[f"structure bias={bias}"], missing_confirmations=[], invalidations=[], confidence=confidence, reason=f"market structure {bias}")


@register_strategy
class SupplyDemandStrategy(Strategy):
    """Supply/Demand concept: bullish demand zones (bullish OB/FVG) / bearish supply zones."""

    name = "supply_demand"
    PARAMS = ("timeframes", "active_states", "invalid_statuses", "near_confidence", "far_confidence")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 300, 14400),
        "active_states": ("VALID", "PARTIALLY_MITIGATED"),
        "invalid_statuses": ("FILLED", "INVALIDATED"),
        "near_confidence": 60.0,
        "far_confidence": 45.0,
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        zones = []
        obs = list((getattr(context, "order_blocks", None) or []))
        fvgs = list((getattr(context, "fvgs", None) or []))
        if not obs and engine is not None:
            for tf in self.params["timeframes"]:
                eng=(getattr(engine,'_obs',None) or {}).get(tf)
                if not eng: continue
                try:
                    for o in eng.get_active(limit=5):
                        obs.append(o.to_dict() if hasattr(o,'to_dict') else {"direction":getattr(getattr(o,'direction',None),'name',str(getattr(o,'direction',''))),"state":getattr(getattr(o,'state',None),'name',str(getattr(o,'state',''))),"low":getattr(o,'low',None),"high":getattr(o,'high',None)})
                except Exception: pass
        if not fvgs and engine is not None:
            for tf in self.params["timeframes"]:
                eng=(getattr(engine,'_fvgs',None) or {}).get(tf)
                if not eng: continue
                try:
                    for f in (eng.get_active(symbol=symbol,timeframe=tf) if hasattr(eng,'get_active') else []):
                        fvgs.append(f.to_dict() if hasattr(f,'to_dict') else {"direction":getattr(f,'direction',None),"status":getattr(getattr(f,'status',None),'name',str(getattr(f,'status',''))),"lower_boundary":getattr(f,'lower_boundary',None),"upper_boundary":getattr(f,'upper_boundary',None)})
                except Exception: pass
        for ob in obs:
            if ob.get("state") in self.params["active_states"]:
                zones.append(("BULLISH" if ob.get("direction") in ("BULLISH_OB","BULLISH") else "BEARISH", ob.get("low"), ob.get("high"), "ob"))
        for fvg in fvgs:
            if fvg.get("status") not in self.params["invalid_statuses"]:
                zones.append((fvg.get("direction"), fvg.get("lower_boundary"), fvg.get("upper_boundary"), "fvg"))
        if not zones:
            return StrategyReport(name=self.name, active=active, applicable=False, direction="NEUTRAL", missing_confirmations=["no supply/demand zone"], reason="no supply/demand zones")
        # prefer zone containing/nearest to price
        price = float(getattr(context, "current_price", 0.0) or 0.0)
        best = None
        best_dist = 1e18
        for direction, low, high, kind in zones:
            if low is None or high is None:
                continue
            low, high = float(low), float(high)
            dist = 0.0 if low <= price <= high else min(abs(price - low), abs(price - high))
            if dist < best_dist:
                best_dist = dist
                best = (direction, low, high, kind)
        if best is None or best[0] not in ("BULLISH", "BEARISH"):
            return StrategyReport(name=self.name, active=active, applicable=False, direction="NEUTRAL", reason="no usable supply/demand zone")
        direction, low, high, kind = best
        near = low <= price <= high
        return StrategyReport(
            name=self.name, active=active, applicable=True, direction=direction,
            preconditions=["supply/demand zone exists"],
            confirmations=[f"{kind} {direction} zone {low}-{high}"] + (["price inside zone"] if near else []),
            missing_confirmations=[] if near else ["price not yet in zone"],
            invalidations=[],
            confidence=self.params["near_confidence"] if near else self.params["far_confidence"],
            candidate_setup={"entry_zone_low": low, "entry_zone_high": high},
            reason=f"supply_demand {direction} via {kind}",
        )


@register_strategy
class OrderFlowStrategy(Strategy):
    """Order flow concept: uses order-flow engine state (delta/imbalance) when available."""

    name = "order_flow"
    PARAMS = ("timeframes", "default_confidence", "delta_confidence")
    DEFAULT_PARAMS = {
        "timeframes": (900, 300, 3600, 60),
        "default_confidence": 50.0,
        "delta_confidence": 45.0,
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None
        if context is None:
            return StrategyReport(name=self.name, active=False, applicable=False, direction="NEUTRAL", reason="no market context")
        of = getattr(context, "order_flow", None) or {}
        if not of and engine is not None and getattr(engine, "_order_flow", None) is not None:
            try:
                eng = engine._order_flow
                for tf in self.params["timeframes"]:
                    st = eng.get_state(symbol, tf) if hasattr(eng, "get_state") else None
                    if st:
                        of = st if isinstance(st, dict) else {"bias": getattr(st, "bias", None), "delta": getattr(st, "delta", None), "confidence": getattr(st, "confidence", None)}
                        break
            except Exception:
                pass
        # Accept common shapes: {"bias":"BULLISH","confidence":..} or {"direction":...}
        direction = _bias_to_direction(str(of.get("bias") or of.get("direction") or of.get("state") or ""))
        conf = of.get("confidence")
        try:
            confidence = float(conf) if conf is not None else 0.0
        except Exception:
            confidence = 0.0
        if direction == "NEUTRAL":
            # infer from delta if present
            delta = of.get("delta") or of.get("cumulative_delta")
            try:
                d = float(delta)
            except Exception:
                d = 0.0
            if d > 0:
                direction, confidence = "BULLISH", max(confidence, self.params["delta_confidence"])
            elif d < 0:
                direction, confidence = "BEARISH", max(confidence, self.params["delta_confidence"])
        applicable = direction in ("BULLISH", "BEARISH")
        return StrategyReport(
            name=self.name, active=active, applicable=applicable, direction=direction if applicable else "NEUTRAL",
            preconditions=["order flow state exists"],
            confirmations=[f"order_flow={of}"] if of else [],
            missing_confirmations=[] if applicable else ["no directional order flow"],
            invalidations=[],
            confidence=confidence or (self.params["default_confidence"] if applicable else 0.0),
            candidate_setup=None,
            reason=f"order flow {direction.lower() if applicable else 'neutral'}",
        )


@register_strategy
class POIStrategy(Strategy):
    """Point of Interest: overlap/confluence of OB and FVG zones."""

    name = "poi"
    PARAMS = ("timeframes", "active_states", "invalid_statuses", "confidence")
    DEFAULT_PARAMS = {
        "timeframes": (900, 3600, 300, 14400),
        "active_states": ("VALID", "PARTIALLY_MITIGATED"),
        "invalid_statuses": ("FILLED", "INVALIDATED"),
        "confidence": 65.0,
    }

    def evaluate(self, symbol, context, engine, for_signals=False):
        active = context is not None or engine is not None
        obs = [o for o in (getattr(context, "order_blocks", None) or []) if o.get("state") in self.params["active_states"]]
        fvgs = [f for f in (getattr(context, "fvgs", None) or []) if f.get("status") not in self.params["invalid_statuses"]]
        if not obs and engine is not None:
            for tf in self.params["timeframes"]:
                eng=(getattr(engine,'_obs',None) or {}).get(tf)
                if not eng: continue
                try:
                    for o in eng.get_active(limit=5):
                        d=o.to_dict() if hasattr(o,'to_dict') else {"direction":getattr(getattr(o,'direction',None),'name',str(getattr(o,'direction',''))),"state":getattr(getattr(o,'state',None),'name',str(getattr(o,'state',''))),"low":getattr(o,'low',None),"high":getattr(o,'high',None)}
                        if d.get('state') in self.params["active_states"]: obs.append(d)
                except Exception: pass
        if not fvgs and engine is not None:
            for tf in self.params["timeframes"]:
                eng=(getattr(engine,'_fvgs',None) or {}).get(tf)
                if not eng: continue
                try:
                    for f in (eng.get_active(symbol=symbol,timeframe=tf) if hasattr(eng,'get_active') else []):
                        d=f.to_dict() if hasattr(f,'to_dict') else {"direction":getattr(f,'direction',None),"status":getattr(getattr(f,'status',None),'name',str(getattr(f,'status',''))),"lower_boundary":getattr(f,'lower_boundary',None),"upper_boundary":getattr(f,'upper_boundary',None)}
                        if d.get('status') not in self.params["invalid_statuses"]: fvgs.append(d)
                except Exception: pass
        best = None
        for ob in obs:
            ob_dir = "BULLISH" if ob.get("direction") == "BULLISH_OB" else "BEARISH" if ob.get("direction") == "BEARISH_OB" else None
            o1, o2 = ob.get("low"), ob.get("high")
            if ob_dir is None or o1 is None or o2 is None:
                continue
            o1, o2 = float(o1), float(o2)
            for fvg in fvgs:
                if fvg.get("direction") != ob_dir:
                    continue
                f1, f2 = fvg.get("lower_boundary"), fvg.get("upper_boundary")
                if f1 is None or f2 is None:
                    continue
                f1, f2 = float(f1), float(f2)
                lo, hi = max(o1, f1), min(o2, f2)
                if hi > lo:
                    best = (ob_dir, lo, hi)
                    break
            if best:
                break
        if best is None:
            return StrategyReport(name=self.name, active=active, applicable=False, direction="NEUTRAL", missing_confirmations=["no OB/FVG POI overlap"], reason="no POI overlap")
        direction, low, high = best
        return StrategyReport(
            name=self.name, active=active, applicable=True, direction=direction,
            preconditions=["OB and FVG overlap"],
            confirmations=[f"POI {direction} overlap {low}-{high}"],
            missing_confirmations=[],
            invalidations=[],
            confidence=self.params["confidence"],
            candidate_setup={"entry_zone_low": low, "entry_zone_high": high},
            reason=f"POI {direction} OB+FVG overlap",
        )
