"""Quant model run records."""
from __future__ import annotations

from django.db import models


class QuantModelRun(models.Model):
    STATUS_SHADOW = "SHADOW"
    STATUS_PROMOTED = "PROMOTED"
    STATUS_BLOCKED = "BLOCKED"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    symbol = models.CharField(max_length=32, db_index=True)
    timeframe = models.CharField(max_length=16, default="M5")
    model_type = models.CharField(max_length=32, default="ridge")
    status = models.CharField(max_length=16, db_index=True)
    accuracy = models.FloatField(null=True, blank=True)
    n = models.IntegerField(null=True, blank=True)
    promote = models.BooleanField(default=False)
    reasons = models.JSONField(default=list, blank=True)
    metrics = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "forex_quant_model_runs"
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.created_at} {self.symbol} {self.model_type} {self.status}"
