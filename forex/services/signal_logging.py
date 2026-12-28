"""Signal persistence + lifecycle enforcement + pending watch promotion."""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any

from django.db import transaction

from forex.models import PendingWatch, SignalFill, SignalOrder, SignalPosition, SignalRecord, SignalTransition

VALID_TRANSITIONS = {
    "pending": {"confirmed", "invalidated", "expired", "decayed"},
    "confirmed": {"active", "invalidated", "expired"},
    "active": {"filled", "partially_filled", "rejected", "cancelled", "expired"},
    "partially_filled": {"filled", "cancelled", "expired", "closed_tp", "closed_sl", "closed_time_stop", "closed_manual"},
    "filled": {"closed_tp", "closed_sl", "closed_time_stop", "closed_manual"},
    "invalidated": set(),
    "expired": set(),
    "decayed": set(),
    "rejected": set(),
    "cancelled": set(),
    "closed_tp": set(),
    "closed_sl": set(),
    "closed_time_stop": set(),
    "closed_manual": set(),
}
TERMINAL = {k for k, v in VALID_TRANSITIONS.items() if not v}


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@transaction.atomic
def log_signal(signal: dict[str, Any]) -> SignalRecord:
    required = ["signal_id","strategy_id","strategy_version","symbol","created_at","direction","entry_price","stop_loss","take_profit","confidence","timeframes_used","model_params","data_window","reason","status","lifecycle"]
    missing = [k for k in required if signal.get(k) in (None, "")]
    if missing:
        raise ValueError(f"missing mandatory signal fields: {missing}")
    defaults = dict(signal)
    defaults["created_at"] = _utc(defaults["created_at"])
    defaults["entry_time"] = _utc(defaults.get("entry_time"))
    defaults["expiry"] = _utc(defaults.get("expiry"))
    rec, _ = SignalRecord.objects.update_or_create(signal_id=signal["signal_id"], defaults=defaults)
    if rec.lifecycle == "pending":
        PendingWatch.objects.update_or_create(
            signal=rec,
            defaults={
                "trigger_price": rec.trigger_price,
                "invalidation_price": rec.invalidation_price,
                "confirmation_timeframes": rec.confirmation_timeframes or [],
                "expiry": rec.expiry,
                "status": PendingWatch.STATUS_ACTIVE,
            },
        )
    return rec


@transaction.atomic
def transition_signal(signal_id: str, to_lifecycle: str, *, reason: str, actor: str = "system", transitioned_at: datetime, metadata: dict | None = None) -> SignalRecord:
    rec = SignalRecord.objects.select_for_update().get(signal_id=signal_id)
    frm = rec.lifecycle
    allowed = VALID_TRANSITIONS.get(frm, set())
    if to_lifecycle not in allowed:
        raise ValueError(f"illegal transition {frm}->{to_lifecycle} for {signal_id}")
    if to_lifecycle in TERMINAL and not reason:
        raise ValueError(f"terminal state {to_lifecycle} requires reason")
    SignalTransition.objects.create(signal=rec, from_lifecycle=frm, to_lifecycle=to_lifecycle, transitioned_at=_utc(transitioned_at), reason=reason, actor=actor, metadata=metadata or {})
    rec.lifecycle = to_lifecycle
    rec.status = to_lifecycle
    if to_lifecycle == "confirmed":
        rec.tradability = "tradeable"
    if to_lifecycle in {"invalidated","expired","decayed","rejected","cancelled"}:
        rec.tradability = "blocked"
    rec.save()
    if hasattr(rec, "watch"):
        if to_lifecycle == "confirmed":
            rec.watch.status = PendingWatch.STATUS_TRIGGERED
        elif to_lifecycle == "invalidated":
            rec.watch.status = PendingWatch.STATUS_INVALIDATED
        elif to_lifecycle == "expired":
            rec.watch.status = PendingWatch.STATUS_EXPIRED
        rec.watch.last_evaluated_at = _utc(transitioned_at)
        rec.watch.save()
    return rec


def _promote_pending(rec: SignalRecord, bar: dict) -> dict:
    missing = list(rec.missing_conditions or [])
    vol = float(bar.get("volume", 0.0) or 0.0)
    rule = (rec.promotion_rule or "").lower()
    needs_volume = ("volume confirms" in rule) or ("volume > 20-bar avg" in rule)
    if needs_volume and vol <= 0:
        if "volume > 20-bar avg" not in missing:
            missing.append("volume > 20-bar avg")
    strength = rec.strength
    if rec.trend == "counter_trend":
        strength = "medium"
    elif missing:
        strength = "weak"
    elif needs_volume and vol > 0:
        strength = "strong" if rec.strength in ("strong", "medium") else rec.strength
    elif not needs_volume:
        strength = "strong" if rec.strength in ("strong", "medium") else rec.strength
    return {"strength": strength, "missing_conditions": missing, "confirmation_checks": list(rec.confirmation_checks or [])}


@transaction.atomic
def evaluate_pending_watches(bars: list[dict]) -> list[dict[str, Any]]:
    """Bar-driven evaluation. Uses only the passed bar's close/high/low (no future bars)."""
    out = []
    for bar in bars:
        bar_close = _utc(bar["close_time"])
        bar_high = float(bar["high"]); bar_low = float(bar["low"]); bar_close_px = float(bar["close"])
        for w in PendingWatch.objects.select_related("signal").filter(status=PendingWatch.STATUS_ACTIVE):
            s = w.signal
            if s.expiry and bar_close > _utc(s.expiry):
                transition_signal(s.signal_id, "expired", reason="expiry reached", transitioned_at=bar_close, metadata={"bar_close":bar_close.isoformat()})
                out.append({"signal_id":s.signal_id, "result":"expired"}); continue
            inv = w.invalidation_price
            trig = w.trigger_price
            if inv is not None and bar_low <= float(inv):
                transition_signal(s.signal_id, "invalidated", reason="invalidation price hit", transitioned_at=bar_close, metadata={"invalidation_price":inv, "bar_close":bar_close.isoformat()})
                out.append({"signal_id":s.signal_id, "result":"invalidated"}); continue
            if trig is not None and bar_high >= float(trig):
                promo = _promote_pending(s, bar)
                transition_signal(s.signal_id, "confirmed", reason="trigger condition met", transitioned_at=bar_close, metadata={"trigger_price":trig, "bar_close":bar_close.isoformat(), "promotion":promo})
                s.refresh_from_db()
                s.strength = promo["strength"]; s.missing_conditions = promo["missing_conditions"]; s.status="confirmed"; s.tradability="tradeable"
                if s.trend == "counter_trend":
                    s.confidence = min(float(s.confidence), 0.70); s.strict_sl=True; s.size_multiplier=min(float(s.size_multiplier or 0.15),0.25)
                    s.max_holding_time_seconds = s.max_holding_time_seconds or 7200
                    s.rr_ratio = min(float(s.rr_ratio or 1.0), 1.0)
                s.save()
                out.append({"signal_id":s.signal_id, "result":"confirmed", "strength":s.strength}); continue
            w.last_evaluated_at = bar_close; w.save(update_fields=["last_evaluated_at"])
    return out


@transaction.atomic
def create_order_for_signal(signal_id: str, *, order_id: str, created_at: datetime, order_type: str = "LIMIT") -> SignalOrder:
    s = SignalRecord.objects.select_for_update().get(signal_id=signal_id)
    existing = SignalOrder.objects.filter(signal=s).first()
    if existing:
        return existing
    if s.lifecycle != "confirmed" or s.tradability != "tradeable":
        raise ValueError("signal not tradeable/confirmed")
    o = SignalOrder.objects.create(order_id=order_id, signal=s, symbol=s.symbol, side=s.direction.upper(), order_type=order_type, quantity=max(0.01, float(s.size_multiplier or 1.0)), status="ACCEPTED", created_at=_utc(created_at), price=s.entry_price, stop_loss=s.stop_loss, take_profit=s.take_profit, reason="created from confirmed signal")
    transition_signal(signal_id, "active", reason="order created", transitioned_at=created_at, metadata={"order_id":order_id})
    return o


@transaction.atomic
def fill_order(order_id: str, *, fill_id: str, fill_price: float, filled_volume: float, created_at: datetime, fee: float = 0.0, slippage: float = 0.0) -> SignalFill:
    o = SignalOrder.objects.select_for_update().get(order_id=order_id)
    s = SignalRecord.objects.select_for_update().get(signal_id=o.signal_id)
    f = SignalFill.objects.create(fill_id=fill_id, order=o, signal=s, symbol=o.symbol, side=o.side, status="FILLED", filled_volume=filled_volume, fill_price=fill_price, fee=fee, slippage=slippage, created_at=_utc(created_at), reason="filled")
    o.status = "FILLED"; o.updated_at=_utc(created_at); o.save()
    transition_signal(s.signal_id, "filled", reason="order filled", transitioned_at=created_at, metadata={"fill_id":fill_id,"order_id":order_id})
    return f


@transaction.atomic
def open_position(fill_id: str, *, position_id: str, opened_at: datetime) -> SignalPosition:
    f = SignalFill.objects.select_related("signal").get(fill_id=fill_id)
    return SignalPosition.objects.create(position_id=position_id, signal=f.signal, entry_fill=f, symbol=f.symbol, status="open", opened_at=_utc(opened_at), reason="position opened")


@transaction.atomic
def close_position(position_id: str, *, exit_fill_id: str, exit_signal_id: str | None, closed_at: datetime, reason: str, outcome_status: str) -> SignalPosition:
    p = SignalPosition.objects.select_for_update().get(position_id=position_id)
    p.exit_fill_id = exit_fill_id
    if exit_signal_id:
        p.exit_signal_id = exit_signal_id
    p.status = outcome_status
    p.closed_at = _utc(closed_at)
    p.reason = reason
    p.save()
    transition_signal(p.signal_id, outcome_status, reason=reason, transitioned_at=closed_at, metadata={"position_id":position_id,"exit_fill_id":exit_fill_id})
    return p
