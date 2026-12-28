"""Chart drawing annotations stored per symbol in the local database."""
from __future__ import annotations

from django.db import models


class ChartDrawing(models.Model):
    """A single drawn shape (trendline or order-block rectangle) on a chart."""

    KIND_TREND = "trend"
    KIND_RECT = "rect"

    symbol = models.CharField(max_length=32, db_index=True)
    kind = models.CharField(max_length=8, choices=[(KIND_TREND, "trend"), (KIND_RECT, "rect")])
    # Chart coordinates: t = epoch seconds (bar time), p = price.
    t1 = models.FloatField()
    p1 = models.FloatField()
    t2 = models.FloatField()
    p2 = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "forex_chart_drawings"
        ordering = ["created_at"]

    def __str__(self) -> str:  # pragma: no cover - admin convenience
        return f"{self.symbol} {self.kind} @{self.t1}"
