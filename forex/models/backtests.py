"""Persisted backtest outcomes."""
from __future__ import annotations

from django.conf import settings
from django.db import models


class BacktestResult(models.Model):
    """Persisted result of a backtest run (admin CSV upload)."""

    symbol = models.CharField(max_length=32, db_index=True)
    csv_name = models.CharField(max_length=255, blank=True, default="")
    initial_balance = models.FloatField()
    final_balance = models.FloatField()
    total_pnl = models.FloatField()
    overall_win_rate = models.FloatField()
    best_strategy = models.CharField(max_length=64, blank=True, default="")
    per_strategy = models.JSONField(default=list)
    trades = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
    )

    class Meta:
        db_table = "forex_backtest_results"
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover - admin convenience
        return f"{self.symbol} backtest {self.created_at}"
