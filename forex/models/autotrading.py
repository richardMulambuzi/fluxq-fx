"""Auto-trade decision and fill records."""
from __future__ import annotations

from django.db import models


class AutoTradeDecision(models.Model):
    STATUS_DRY_RUN = "DRY_RUN"
    STATUS_SKIPPED = "SKIPPED"
    STATUS_EXECUTED = "EXECUTED"
    STATUS_FAILED = "FAILED"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    symbol = models.CharField(max_length=32, db_index=True)
    side = models.CharField(max_length=8, blank=True, default="")
    strategy = models.CharField(max_length=64, blank=True, default="")
    signal_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    status = models.CharField(max_length=16, db_index=True)
    reason = models.CharField(max_length=255, blank=True, default="")
    volume = models.FloatField(null=True, blank=True)
    price = models.FloatField(null=True, blank=True)
    spread_pips = models.FloatField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_autotrade_decisions"
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover - admin convenience
        return f"{self.created_at} {self.symbol} {self.side} {self.status}"


class TradeFill(models.Model):
    STATUS_PENDING = "PENDING"
    STATUS_FILLED = "FILLED"
    STATUS_REJECTED = "REJECTED"
    STATUS_RECONCILED = "RECONCILED"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    decision = models.ForeignKey(AutoTradeDecision, on_delete=models.SET_NULL, null=True, blank=True, related_name="fills")
    symbol = models.CharField(max_length=32, db_index=True)
    side = models.CharField(max_length=8, blank=True, default="")
    status = models.CharField(max_length=16, default=STATUS_PENDING, db_index=True)
    requested_volume = models.FloatField(null=True, blank=True)
    filled_volume = models.FloatField(null=True, blank=True)
    requested_price = models.FloatField(null=True, blank=True)
    fill_price = models.FloatField(null=True, blank=True)
    fee = models.FloatField(null=True, blank=True)
    slippage = models.FloatField(null=True, blank=True)
    broker_order_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_trade_fills"
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover - admin convenience
        return f"{self.created_at} {self.symbol} {self.side} {self.status}"
