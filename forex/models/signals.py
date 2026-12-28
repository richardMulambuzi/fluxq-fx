"""Signal logging, lifecycle transitions, watches, and trade reconciliation."""
from __future__ import annotations

from django.db import models


class SignalRecord(models.Model):
    signal_id = models.CharField(max_length=128, primary_key=True)
    strategy_id = models.CharField(max_length=64, db_index=True)
    strategy_version = models.CharField(max_length=32, default="")
    symbol = models.CharField(max_length=32, db_index=True)
    created_at = models.DateTimeField(db_index=True)
    direction = models.CharField(max_length=16, default="undecided")
    entry_price = models.FloatField()
    stop_loss = models.FloatField()
    take_profit = models.FloatField()
    entry_time = models.DateTimeField(null=True, blank=True)
    expiry = models.DateTimeField(null=True, blank=True)
    confidence = models.FloatField(default=0.0)
    timeframes_used = models.JSONField(default=list, blank=True)
    model_params = models.JSONField(default=dict, blank=True)
    data_window = models.JSONField(default=dict, blank=True)
    reason = models.TextField(default="")
    status = models.CharField(max_length=32, db_index=True, default="pending")
    # axes
    strength = models.CharField(max_length=16, default="medium", db_index=True)
    trend = models.CharField(max_length=24, default="neutral", db_index=True)
    lifecycle = models.CharField(max_length=24, default="pending", db_index=True)
    action = models.CharField(max_length=16, default="entry", db_index=True)
    exit_subtype = models.CharField(max_length=24, null=True, blank=True)
    consensus = models.CharField(max_length=16, null=True, blank=True)
    novelty = models.CharField(max_length=16, default="fresh")
    tradability = models.CharField(max_length=16, default="watch_only", db_index=True)
    execution_intent = models.CharField(max_length=16, null=True, blank=True)
    # type-specific / audit
    rr_ratio = models.FloatField(default=0.0)
    size_multiplier = models.FloatField(default=0.0)
    max_slippage = models.FloatField(null=True, blank=True)
    confirmation_checks = models.JSONField(default=list, blank=True)
    missing_conditions = models.JSONField(default=list, blank=True)
    entry_preference = models.CharField(max_length=16, default="")
    opposing_trend_strength = models.FloatField(null=True, blank=True)
    max_holding_time_seconds = models.IntegerField(null=True, blank=True)
    strict_sl = models.BooleanField(default=False)
    trigger_price = models.FloatField(null=True, blank=True)
    trigger_condition = models.TextField(default="")
    confirmation_timeframes = models.JSONField(default=list, blank=True)
    invalidation_price = models.FloatField(null=True, blank=True)
    invalidation_condition = models.TextField(default="")
    promotion_rule = models.TextField(default="")
    parent_pending_id = models.CharField(max_length=128, null=True, blank=True, db_index=True)
    correlation_id = models.CharField(max_length=128, null=True, blank=True)
    features_snapshot = models.JSONField(default=dict, blank=True)
    spread_at_signal = models.FloatField(null=True, blank=True)
    session = models.CharField(max_length=32, null=True, blank=True)
    news_flag = models.BooleanField(default=False)
    regime = models.CharField(max_length=32, null=True, blank=True)
    regime_confidence = models.FloatField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_signals"
        ordering = ["-created_at"]


class SignalTransition(models.Model):
    transition_id = models.BigAutoField(primary_key=True)
    signal = models.ForeignKey(SignalRecord, on_delete=models.CASCADE, related_name="transitions")
    from_lifecycle = models.CharField(max_length=24)
    to_lifecycle = models.CharField(max_length=24)
    transitioned_at = models.DateTimeField(db_index=True)
    reason = models.TextField()
    actor = models.CharField(max_length=32, default="system")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_signal_transitions"
        ordering = ["transitioned_at"]


class PendingWatch(models.Model):
    STATUS_ACTIVE = "active"
    STATUS_TRIGGERED = "triggered"
    STATUS_INVALIDATED = "invalidated"
    STATUS_EXPIRED = "expired"

    signal = models.OneToOneField(SignalRecord, on_delete=models.CASCADE, related_name="watch", primary_key=True)
    trigger_price = models.FloatField(null=True, blank=True)
    invalidation_price = models.FloatField(null=True, blank=True)
    confirmation_timeframes = models.JSONField(default=list, blank=True)
    expiry = models.DateTimeField(null=True, blank=True)
    last_evaluated_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=24, default=STATUS_ACTIVE, db_index=True)

    class Meta:
        db_table = "forex_pending_watches"


class SignalOrder(models.Model):
    order_id = models.CharField(max_length=128, primary_key=True)
    signal = models.OneToOneField(SignalRecord, on_delete=models.CASCADE, related_name="order")
    symbol = models.CharField(max_length=32, db_index=True)
    side = models.CharField(max_length=8)
    order_type = models.CharField(max_length=24)
    quantity = models.FloatField()
    status = models.CharField(max_length=24, db_index=True)
    created_at = models.DateTimeField(db_index=True)
    updated_at = models.DateTimeField(null=True, blank=True)
    price = models.FloatField(null=True, blank=True)
    stop_loss = models.FloatField(null=True, blank=True)
    take_profit = models.FloatField(null=True, blank=True)
    reason = models.TextField(default="")
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_signal_orders"


class SignalFill(models.Model):
    fill_id = models.CharField(max_length=128, primary_key=True)
    order = models.ForeignKey(SignalOrder, on_delete=models.CASCADE, related_name="fills")
    signal = models.ForeignKey(SignalRecord, on_delete=models.CASCADE, related_name="fills")
    symbol = models.CharField(max_length=32, db_index=True)
    side = models.CharField(max_length=8)
    status = models.CharField(max_length=24, db_index=True)
    filled_volume = models.FloatField(default=0.0)
    fill_price = models.FloatField(null=True, blank=True)
    fee = models.FloatField(default=0.0)
    slippage = models.FloatField(default=0.0)
    pnl_gross = models.FloatField(default=0.0)
    pnl_net = models.FloatField(default=0.0)
    created_at = models.DateTimeField(db_index=True)
    reason = models.TextField(default="")
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_signal_fills"


class SignalPosition(models.Model):
    position_id = models.CharField(max_length=128, primary_key=True)
    signal = models.ForeignKey(SignalRecord, on_delete=models.CASCADE, related_name="positions")
    entry_fill = models.ForeignKey(SignalFill, on_delete=models.CASCADE, related_name="entry_positions")
    exit_fill = models.ForeignKey(SignalFill, on_delete=models.SET_NULL, null=True, blank=True, related_name="exit_positions")
    exit_signal = models.ForeignKey(SignalRecord, on_delete=models.SET_NULL, null=True, blank=True, related_name="exit_positions")
    symbol = models.CharField(max_length=32, db_index=True)
    status = models.CharField(max_length=24, db_index=True)
    opened_at = models.DateTimeField(db_index=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(default="")
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_signal_positions"
