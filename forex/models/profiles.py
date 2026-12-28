"""Trading journal profiles and manual trades."""
from __future__ import annotations

from django.conf import settings
from django.db import models


class TradingProfile(models.Model):
    KIND_CHOICES = [
        ("manual", "Manual"),
        ("demo", "Demo"),
        ("live", "Live"),
        ("backtest", "Backtest"),
        ("autotrade", "Auto Trade"),
    ]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="trading_profiles")
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="manual")
    broker_name = models.CharField(max_length=120, blank=True, default="")
    broker_details = models.CharField(max_length=255, blank=True, default="")
    strategy = models.CharField(max_length=120, blank=True, default="")
    symbols = models.JSONField(default=list, blank=True)
    account_balance = models.FloatField(default=0.0)
    is_active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_active", "-updated_at"]

    def __str__(self):
        return f"{self.name} ({self.kind})"


class ManualTrade(models.Model):
    SIDE_CHOICES = [("BUY", "BUY"), ("SELL", "SELL")]
    RESULT_CHOICES = [("open", "open"), ("win", "win"), ("loss", "loss"), ("breakeven", "breakeven")]
    profile = models.ForeignKey(TradingProfile, on_delete=models.CASCADE, related_name="trades")
    symbol = models.CharField(max_length=32)
    side = models.CharField(max_length=8, choices=SIDE_CHOICES)
    entry_price = models.FloatField(null=True, blank=True)
    exit_price = models.FloatField(null=True, blank=True)
    stop_loss = models.FloatField(null=True, blank=True)
    take_profit = models.FloatField(null=True, blank=True)
    lot_size = models.FloatField(null=True, blank=True)
    pnl = models.FloatField(null=True, blank=True)
    rr = models.FloatField(null=True, blank=True)
    risk_percent = models.FloatField(null=True, blank=True)
    strategy = models.CharField(max_length=120, blank=True, default="")
    session = models.CharField(max_length=40, blank=True, default="")
    result = models.CharField(max_length=16, choices=RESULT_CHOICES, default="open")
    notes = models.TextField(blank=True, default="")
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-opened_at", "-created_at"]
