"""Orthogonal signal taxonomy (strength/trend/lifecycle + action/consensus/etc.).

User spec: strong/weak/counter-trend/pending are different axes; do not force into
one enum. Pending is a watch (no order) until confirmed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


class SignalStrength(str, Enum):
    STRONG = "strong"
    MEDIUM = "medium"
    WEAK = "weak"


class TrendRelation(str, Enum):
    WITH_TREND = "with_trend"
    COUNTER_TREND = "counter_trend"
    NEUTRAL = "neutral"


class SignalLifecycle(str, Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"
    DECAYED = "decayed"


class SignalAction(str, Enum):
    ENTRY = "entry"
    EXIT = "exit"
    SCALE_IN = "scale_in"
    SCALE_OUT = "scale_out"
    HOLD = "hold"
    HEDGE = "hedge"
    FLATTEN = "flatten"
    ROLL = "roll"
    REBALANCE = "rebalance"
    AMEND = "amend"
    CANCEL = "cancel"


class ExitSubtype(str, Enum):
    TAKE_PROFIT = "take_profit"
    STOP_LOSS = "stop_loss"
    TRAILING_STOP = "trailing_stop"
    TIME_STOP = "time_stop"
    REGIME_EXIT = "regime_exit"
    SIGNAL_EXIT = "signal_exit"
    RISK_EXIT = "risk_exit"
    MANUAL_EXIT = "manual_exit"


class StrategyFamily(str, Enum):
    MOMENTUM = "momentum"
    MEAN_REVERSION = "mean_reversion"
    BREAKOUT = "breakout"
    REVERSAL = "reversal"
    STRUCTURE = "structure"
    PATTERN = "pattern"
    CARRY = "carry"
    VALUE = "value"
    EVENT = "event"
    ARBITRAGE = "arbitrage"
    STAT_ARB = "stat_arb"
    MICROSTRUCTURE = "microstructure"
    ML = "ml"
    DISCRETIONARY = "discretionary"
    EXTERNAL = "external"


class Consensus(str, Enum):
    UNANIMOUS = "unanimous"
    MAJORITY = "majority"
    WEIGHTED = "weighted"
    SPLIT = "split"
    VETOED = "vetoed"


class Novelty(str, Enum):
    FRESH = "fresh"
    REPEATED = "repeated"
    DUPLICATE = "duplicate"
    CONFLICTING = "conflicting"
    SUPERSEDED = "superseded"


class Tradability(str, Enum):
    TRADEABLE = "tradeable"
    WATCH_ONLY = "watch_only"
    RESTRICTED = "restricted"
    BLOCKED = "blocked"
    PAPER_ONLY = "paper_only"


class ExecutionIntent(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"
    TRAILING_STOP = "trailing_stop"


class TerminalOutcome(str, Enum):
    CONFIRMED = "confirmed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"
    ACTIVE = "active"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CLOSED_TP = "closed_tp"
    CLOSED_SL = "closed_sl"
    CLOSED_TIME_STOP = "closed_time_stop"
    CLOSED_MANUAL = "closed_manual"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


# confidence bounds by (strength, trend)
CONFIDENCE_BOUNDS = {
    (SignalStrength.STRONG, TrendRelation.WITH_TREND): (0.70, 1.00),
    (SignalStrength.STRONG, TrendRelation.NEUTRAL): (0.70, 1.00),
    (SignalStrength.STRONG, TrendRelation.COUNTER_TREND): (0.30, 0.70),  # hard cap
    (SignalStrength.MEDIUM, TrendRelation.WITH_TREND): (0.50, 0.84),
    (SignalStrength.MEDIUM, TrendRelation.NEUTRAL): (0.50, 0.84),
    (SignalStrength.MEDIUM, TrendRelation.COUNTER_TREND): (0.30, 0.70),
    (SignalStrength.WEAK, TrendRelation.WITH_TREND): (0.40, 0.69),
    (SignalStrength.WEAK, TrendRelation.NEUTRAL): (0.40, 0.69),
    (SignalStrength.WEAK, TrendRelation.COUNTER_TREND): (0.30, 0.60),
}

SIZE_MULTIPLIER = {
    (SignalStrength.STRONG, TrendRelation.WITH_TREND): 1.0,
    (SignalStrength.STRONG, TrendRelation.NEUTRAL): 1.0,
    (SignalStrength.STRONG, TrendRelation.COUNTER_TREND): 0.25,
    (SignalStrength.MEDIUM, TrendRelation.WITH_TREND): 0.5,
    (SignalStrength.MEDIUM, TrendRelation.NEUTRAL): 0.5,
    (SignalStrength.MEDIUM, TrendRelation.COUNTER_TREND): 0.2,
    (SignalStrength.WEAK, TrendRelation.WITH_TREND): 0.35,
    (SignalStrength.WEAK, TrendRelation.NEUTRAL): 0.35,
    (SignalStrength.WEAK, TrendRelation.COUNTER_TREND): 0.1,
}


def cap_confidence(strength: SignalStrength, trend: TrendRelation, confidence: float) -> float:
    lo, hi = CONFIDENCE_BOUNDS.get((strength, trend), (0.0, 1.0))
    return max(lo, min(hi, float(confidence)))


def size_multiplier(strength: SignalStrength, trend: TrendRelation) -> float:
    return SIZE_MULTIPLIER.get((strength, trend), 0.25)


def preferred_order_type(strength: SignalStrength, trend: TrendRelation, lifecycle: SignalLifecycle) -> Optional[ExecutionIntent]:
    if lifecycle == SignalLifecycle.PENDING:
        return None  # no order
    if trend == TrendRelation.COUNTER_TREND:
        return ExecutionIntent.LIMIT
    if strength == SignalStrength.WEAK:
        return ExecutionIntent.LIMIT
    return ExecutionIntent.MARKET


def to_ctrader_order_type(intent: ExecutionIntent | str | None) -> str | None:
    if intent is None:
        return None
    v = intent.value if isinstance(intent, ExecutionIntent) else str(intent).lower()
    return {"market": "MARKET", "limit": "LIMIT", "stop": "STOP", "stop_limit": "STOP_LIMIT"}.get(v)


@dataclass
class SignalSchema:
    signal_id: str
    strategy_id: str
    strategy_version: str
    symbol: str
    strength: SignalStrength = SignalStrength.MEDIUM
    trend: TrendRelation = TrendRelation.NEUTRAL
    lifecycle: SignalLifecycle = SignalLifecycle.PENDING
    action: SignalAction = SignalAction.ENTRY
    exit_subtype: Optional[ExitSubtype] = None
    family: Optional[StrategyFamily] = None
    consensus: Optional[Consensus] = None
    novelty: Novelty = Novelty.FRESH
    tradability: Tradability = Tradability.TRADEABLE
    execution_intent: Optional[ExecutionIntent] = None
    direction: str = "undecided"  # buy/sell/flat/undecided
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    entry_time: Optional[datetime] = None
    expiry: Optional[datetime] = None
    entry_price: float = 0.0
    stop_loss: float = 0.0
    take_profit: float = 0.0
    tp1: Optional[float] = None
    tp2: Optional[float] = None
    rr_ratio: float = 0.0
    confidence: float = 0.0
    confidence_tier: str = "C"
    timeframes_used: list[str] = field(default_factory=list)
    model_params: dict[str, Any] = field(default_factory=dict)
    data_window: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    confirmation_checks: list[str] = field(default_factory=list)
    missing_conditions: list[str] = field(default_factory=list)
    trigger_price: Optional[float] = None
    trigger_condition: str = ""
    invalidation_price: Optional[float] = None
    invalidation_condition: str = ""
    max_holding_time_seconds: Optional[int] = None
    strict_sl: bool = False
    size_multiplier_value: float = 0.0
    parent_pending_id: Optional[str] = None
    correlation_id: Optional[str] = None
    features_snapshot: dict[str, Any] = field(default_factory=dict)
    spread_at_signal: Optional[float] = None
    session: Optional[str] = None
    news_flag: bool = False
    regime: Optional[str] = None
    regime_confidence: Optional[float] = None
    origin: str = "internal"
    derivation: str = "rule_based"
    priority: str = "normal"

    def __post_init__(self) -> None:
        if self.lifecycle == SignalLifecycle.PENDING:
            self.execution_intent = None
            self.size_multiplier_value = 0.0
        else:
            if self.execution_intent is None:
                self.execution_intent = preferred_order_type(self.strength, self.trend, self.lifecycle)
            if not self.size_multiplier_value:
                self.size_multiplier_value = size_multiplier(self.strength, self.trend)
        if self.trend == TrendRelation.COUNTER_TREND:
            self.strict_sl = True
            self.confidence = cap_confidence(self.strength, self.trend, self.confidence)
        if self.rr_ratio == 0.0 and abs(self.entry_price - self.stop_loss) > 0:
            self.rr_ratio = abs(self.take_profit - self.entry_price) / abs(self.entry_price - self.stop_loss)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id, "strategy_id": self.strategy_id, "strategy_version": self.strategy_version,
            "symbol": self.symbol, "strength": self.strength.value, "trend": self.trend.value,
            "lifecycle": self.lifecycle.value, "action": self.action.value,
            "exit_subtype": self.exit_subtype.value if self.exit_subtype else None,
            "family": self.family.value if self.family else None,
            "consensus": self.consensus.value if self.consensus else None,
            "novelty": self.novelty.value, "tradability": self.tradability.value,
            "execution_intent": self.execution_intent.value if self.execution_intent else None,
            "direction": self.direction, "created_at": self.created_at.isoformat(),
            "entry_time": self.entry_time.isoformat() if self.entry_time else None,
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "entry_price": self.entry_price, "stop_loss": self.stop_loss, "take_profit": self.take_profit,
            "tp1": self.tp1, "tp2": self.tp2, "rr_ratio": self.rr_ratio,
            "confidence": self.confidence, "confidence_tier": self.confidence_tier,
            "timeframes_used": self.timeframes_used, "model_params": self.model_params,
            "data_window": self.data_window, "reason": self.reason,
            "confirmation_checks": self.confirmation_checks, "missing_conditions": self.missing_conditions,
            "trigger_price": self.trigger_price, "trigger_condition": self.trigger_condition,
            "invalidation_price": self.invalidation_price, "invalidation_condition": self.invalidation_condition,
            "max_holding_time_seconds": self.max_holding_time_seconds, "strict_sl": self.strict_sl,
            "size_multiplier": self.size_multiplier_value, "parent_pending_id": self.parent_pending_id,
            "correlation_id": self.correlation_id, "features_snapshot": self.features_snapshot,
            "spread_at_signal": self.spread_at_signal, "session": self.session, "news_flag": self.news_flag,
            "regime": self.regime, "regime_confidence": self.regime_confidence,
            "origin": self.origin, "derivation": self.derivation, "priority": self.priority,
        }
