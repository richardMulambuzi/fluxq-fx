"""Malaysian SNR strategy.

Standalone strategy definition for Malaysian SNR. Execution logic lives in
``SignalEngine._analyze_snr``; this file owns the strategy identity/contract so
the concept is isolated and can evolve independently.
"""
from __future__ import annotations

from typing import Any

from forex.analysis.strategy import Strategy


class MalysianStrategy(Strategy):
    """Wraps the Malaysian SNR (support/resistance + liquidity sweep) logic."""

    name = "malysian"
    PARAMS = (
        "min_stop_pips",
        "min_rr",
        "max_rr",
        "retest_max_age",
        "breakout_max_age",
        "stale_bars",
        "h4_recent_bars",
        "rejection_offset",
        "book_validation_offset",
        "book_max_scan",
        "level_scan",
        "touch_pct",
        "clean_pct",
        "ltf_zone_search",
        "trend_h1_lookback",
        "confidence_base",
        "weight_engulfing",
        "weight_pin_bar",
        "weight_fresh",
    )
    DEFAULT_PARAMS = {
        "min_stop_pips": 10.0,
        "min_rr": 1.5,
        "max_rr": 3.0,
        "retest_max_age": 2,
        "breakout_max_age": 4,
        "stale_bars": 2,
        "h4_recent_bars": 2,
        "rejection_offset": 2,
        "book_validation_offset": 2,
        "book_max_scan": 10,
        "level_scan": 120,
        "touch_pct": 0.0005,
        "clean_pct": 0.001,
        "ltf_zone_search": 3,
        "trend_h1_lookback": 20,
        "confidence_base": 50.0,
        "weight_engulfing": 1.0,
        "weight_pin_bar": 0.5,
        "weight_fresh": 1.0,
    }

    def evaluate(self, symbol: str, context: Any, engine: Any, for_signals: bool = False):
        return engine._analyze_snr(symbol, for_signals=for_signals, params=self.params)
