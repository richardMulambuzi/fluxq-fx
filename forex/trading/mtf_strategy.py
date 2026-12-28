"""
MultiTimeframeStrategy — macro trend alignment across 7 timeframes.

The strategy computes a 10-period simple moving average of the close for each
timeframe (1M / 5M / 15M / 30M / 1H / 4H / 1D) and derives a single market
alignment signal:

* ``BUY``  — every close (from the first full 10-bar window onward) sits
  strictly ABOVE its rolling 10-SMA on every timeframe.
* ``SELL`` — every close sits strictly BELOW its rolling 10-SMA on every
  timeframe.
* ``HOLD`` — mixed alignment, a close touching its SMA, insufficient data,
  or empty bars.

Note on the "ALL closes > SMA" rule: comparing every close against a single
SMA of the same window is mathematically unsatisfiable (the window's own mean
can never be below every element), so the rolling per-bar comparison is used —
the standard "price consistently above its moving average" trend definition.

Bars come from ClickHouse via :func:`forex.clickhouse.schema.get_ohlc_bars`
(best-effort — returns ``[]`` on failure, which maps to ``HOLD``).
"""
from __future__ import annotations

import logging
from typing import Any

from forex.clickhouse.connection import get_clickhouse_client
from forex.clickhouse.schema import get_ohlc_bars

logger = logging.getLogger("forex.mtf")

# Timeframe label -> aggregation window in minutes (1D = 1440 minutes).
TIMEFRAMES: dict[str, int] = {
    "1M": 1,
    "5M": 5,
    "15M": 15,
    "30M": 30,
    "1H": 60,
    "4H": 240,
    "1D": 1440,
}

SMA_PERIOD = 10
BARS_PER_TIMEFRAME = 20


class MultiTimeframeStrategy:
    """Computes macro trend alignment from multi-timeframe OHLC bars."""

    def __init__(
        self,
        context_engine: Any | None = None,
        timeframes: dict[str, int] | None = None,
        sma_period: int = SMA_PERIOD,
        bars_per_timeframe: int = BARS_PER_TIMEFRAME,
        min_agreeing_timeframes: int = 4,
        max_confidence_score: float = 89.0,
    ) -> None:
        if int(sma_period) <= 0:
            raise ValueError("sma_period must be positive")
        if int(bars_per_timeframe) <= 0:
            raise ValueError("bars_per_timeframe must be positive")
        if int(min_agreeing_timeframes) <= 0:
            raise ValueError("min_agreeing_timeframes must be positive")
        self._context_engine = context_engine
        self.timeframes = dict(timeframes or TIMEFRAMES)
        self.sma_period = int(sma_period)
        self.bars_per_timeframe = int(bars_per_timeframe)
        self.min_agreeing_timeframes = int(min_agreeing_timeframes)
        self.max_confidence_score = float(max_confidence_score)

    # ── Context-backed alignment (improve.md §17) ────────────────────────
    # Replaces the 7 blocking ClickHouse queries with the shared context's
    # per-timeframe structure bias.  Falls back to the CH path when no context
    # engine is supplied (backward compatible).

    def _nearest_tf(self, minutes: int, mtf: dict) -> int:
        if minutes in mtf:
            return minutes
        keys = list(mtf.keys())
        if not keys:
            return minutes
        return min(keys, key=lambda k: abs(k - minutes))

    def _context_alignment(self, symbol: str) -> str:
        mtf = (
            self._context_engine.get(symbol).multi_timeframe_context
            if self._context_engine is not None
            else {}
        )
        if not mtf:
            return "HOLD"
        signals: list[str] = []
        for minutes in self.timeframes.values():
            bias = mtf.get(self._nearest_tf(minutes, mtf))
            if bias == "bullish":
                signals.append("BUY")
            elif bias == "bearish":
                signals.append("SELL")
            else:
                return "HOLD"
        if signals and all(s == "BUY" for s in signals):
            return "BUY"
        if signals and all(s == "SELL" for s in signals):
            return "SELL"
        return "HOLD"
    def _context_alignment_with_score(self, symbol: str):
        mtf = (
            self._context_engine.get(symbol).multi_timeframe_context
            if self._context_engine is not None
            else {}
        )
        results: dict[str, str] = {}
        buy = sell = total = 0
        for label, minutes in self.timeframes.items():
            total += 1
            bias = mtf.get(self._nearest_tf(minutes, mtf))
            if bias == "bullish":
                results[label] = "BUY"
                buy += 1
            elif bias == "bearish":
                results[label] = "SELL"
                sell += 1
            else:
                results[label] = "HOLD"
        if total == 0:
            return "HOLD", 0.0, results
        if buy > sell and buy >= self.min_agreeing_timeframes:
            return "BUY", round(buy / total * self.max_confidence_score, 1), results
        if sell > buy and sell >= self.min_agreeing_timeframes:
            return "SELL", round(sell / total * self.max_confidence_score, 1), results
        return "HOLD", 0.0, results
    def calculate_simple_moving_average(
        self, bars: list[dict], period: int
    ) -> float | None:
        """
        Return the simple moving average of the last ``period`` closes.

        ``bars`` is a list of dicts ``{time, open, high, low, close}``.
        Returns ``None`` when there are fewer than ``period`` bars (the SMA
        is undefined — callers must treat ``None`` as "no signal").
        """
        closes = [b["close"] for b in bars]
        if len(closes) < period:
            return None
        return sum(closes[-period:]) / period

    def _rolling_alignment(self, bars: list[dict]) -> str | None:
        period = self.sma_period
        if len(bars) < period:
            return None
        closes = [float(b["close"]) for b in bars]
        above = below = 0
        for i in range(period - 1, len(closes)):
            window = closes[i - period + 1:i + 1]
            sma = sum(window) / period
            close = closes[i]
            if close > sma:
                above += 1
            elif close < sma:
                below += 1
            else:
                return "HOLD"
        if above and below == 0:
            return "BUY"
        if below and above == 0:
            return "SELL"
        return "HOLD"
    def check_market_alignment(self, symbol: str) -> str:
        if self._context_engine is not None:
            return self._context_alignment(symbol)
        client = get_clickhouse_client()
        signals: list[str] = []
        for timeframe, minutes in self.timeframes.items():
            bars = get_ohlc_bars(client, symbol, minutes, limit=self.bars_per_timeframe)
            if not bars:
                logger.info("No OHLC bars for %s %s (%d minutes)", symbol, timeframe, minutes)
                return "HOLD"
            signal_value = self._rolling_alignment(bars)
            if signal_value is None:
                logger.info("Insufficient bars for %s %s (%d minutes)", symbol, timeframe, minutes)
                return "HOLD"
            signals.append(signal_value)
        if signals and all(s == "BUY" for s in signals):
            return "BUY"
        if signals and all(s == "SELL" for s in signals):
            return "SELL"
        return "HOLD"
    def check_market_alignment_with_score(self, symbol: str):
        if self._context_engine is not None:
            return self._context_alignment_with_score(symbol)
        client = get_clickhouse_client()
        results: dict[str, str] = {}
        buy_count = sell_count = total = 0
        for timeframe, minutes in self.timeframes.items():
            bars = get_ohlc_bars(client, symbol, minutes, limit=self.bars_per_timeframe)
            if not bars:
                results[timeframe] = "NO_DATA"
                continue
            signal_value = self._rolling_alignment(bars)
            results[timeframe] = signal_value or "HOLD"
            total += 1
            if signal_value == "BUY":
                buy_count += 1
            elif signal_value == "SELL":
                sell_count += 1
        if total == 0:
            return "HOLD", 0.0, results
        if buy_count > sell_count and buy_count >= self.min_agreeing_timeframes:
            direction = "BUY"
            score = buy_count / total * self.max_confidence_score
        elif sell_count > buy_count and sell_count >= self.min_agreeing_timeframes:
            direction = "SELL"
            score = sell_count / total * self.max_confidence_score
        else:
            direction = "HOLD"
            score = 0.0
        return direction, round(score, 1), results