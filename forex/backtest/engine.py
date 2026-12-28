"""
Backtest engine.

Replays base-timeframe historical candles (1m by default, or a real MT4 M15
upload via ``base_timeframe``) through the SAME analysis pipeline the live
``TicksEngine`` uses (``CandleRegistry`` -> ``HotCache`` -> structure / liquidity
/ order-block / FVG / POC / microstructure engines -> ``MarketContextEngine`` ->
``SignalEngine``), then simulates each CONFIRMED signal as a trade and computes
per-strategy performance metrics including the 70% win-rate gate.

Wiring mirrors ``forex/ctrader/ticks_engine.py:_on_candle_close`` (lines
412-534) so backtest results reflect production behaviour.  The signal engine is
the only component that may be injected (for tests); when omitted the full real
pipeline is built automatically.
"""
from __future__ import annotations

import bisect
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from forex.analysis.candle_engine import CandleRegistry
from forex.analysis.cache import HotCache
from forex.analysis.context import MarketContextEngine
from forex.analysis.fvg import FVGEngine
from forex.analysis.liquidity import LiquidityEngine
from forex.analysis.market_structure import MarketStructureEngine
from forex.analysis.microstructure import MicrostructureEngine
from forex.analysis.metrics import EngineMetrics
from forex.analysis.order_blocks import OrderBlockEngine
from forex.analysis.order_flow import OrderFlowEngine
from forex.analysis.poc import POCEngine
from forex.analysis.poi import PoiEngine
from forex.analysis.retest import RetestEngine
from forex.analysis.session import SessionEngine
from forex.analysis.signal_engine import SignalEngine
from forex.analysis.signal_lifecycle import Signal, SignalLifecycleManager, SignalState
from forex.analysis.spread import SpreadEngine
from forex.analysis.strategy import StrategyRegistry
from forex.analysis.supply_demand import SupplyDemandEngine
from forex.analysis.volatility import VolatilityEngine
from forex.analysis.volume_profile import VolumeProfileEngine
from forex.backtest.all_engines import (
    CONCEPT_SPECS,
    LEAF_STRATEGY_TO_ENGINE,
    EngineCoverageTracker,
    record_leaf_strategy_engine,
    run_concept_spec,
)

logger = logging.getLogger("forex.backtest.engine")

# Timeframes the live pipeline aggregates (seconds).  Must match
# ticks_engine.py:194 so higher-TF candles reach the intelligence engines.
TIMEFRAMES = (60, 300, 900, 1800, 3600, 14400, 86400)

# ponytail: SL is checked before TP on a single bar (whipsaws hit stop first).
# Conservative but deterministic; upgrade to intrabar sequencing if tick data
# is ever replayed instead of 1m bars.
GATE_WIN_RATE = 70.0


@dataclass
class StrategyBacktestResult:
    """Per-strategy aggregated metrics for one backtest run."""

    strategy: str
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    expired: int = 0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    total_pnl: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_drawdown: float = 0.0
    expectancy: float = 0.0
    passes_70_gate: bool = False

    def __post_init__(self) -> None:
        if self.total_trades:
            self.win_rate = self.wins / self.total_trades * 100.0
        self.passes_70_gate = self.win_rate >= GATE_WIN_RATE

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "total_trades": self.total_trades,
            "wins": self.wins,
            "losses": self.losses,
            "expired": self.expired,
            "win_rate": round(self.win_rate, 2),
            "profit_factor": round(self.profit_factor, 2),
            "total_pnl": round(self.total_pnl, 2),
            "avg_win": round(self.avg_win, 2),
            "avg_loss": round(self.avg_loss, 2),
            "max_drawdown": round(self.max_drawdown, 2),
            "expectancy": round(self.expectancy, 2),
            "passes_70_gate": self.passes_70_gate,
        }


@dataclass
class BacktestResult:
    """Full result of a backtest run."""

    symbol: str
    initial_balance: float
    final_balance: float
    total_pnl: float
    overall_win_rate: float
    per_strategy: list[StrategyBacktestResult] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    best_strategy: Optional[str] = None
    engine_results: list[dict] = field(default_factory=list)
    strategy_results: list[dict] = field(default_factory=list)
    robustness: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "initial_balance": self.initial_balance,
            "final_balance": round(self.final_balance, 2),
            "total_pnl": round(self.total_pnl, 2),
            "overall_win_rate": round(self.overall_win_rate, 2),
            "best_strategy": self.best_strategy,
            "per_strategy": [s.to_dict() for s in self.per_strategy],
            "trades": self.trades,
            "engine_results": self.engine_results,
            "strategy_results": self.strategy_results,
            "robustness": self.robustness,
        }


def build_execution_steps(sig: Any) -> list[str]:
    """
    Turn a signal's ``confidence_evidence`` + ``explanation`` into a readable,
    ordered list of execution steps (WHERE the signal was taken and WHY).
    """
    ev = getattr(sig, "confidence_evidence", None) or {}
    steps: list[str] = []

    simple = {
        "htf_bias": "HTF bias confirmed",
        "ob_quality": "Order block quality",
        "fvg_imbalance": "FVG imbalance detected",
        "liquidity_sweep": "Liquidity sweep",
        "mss": "Market structure shift (MSS)",
        "displacement": "Displacement",
        "poc_interaction": "POC interaction",
        "entry_confirmation": "Entry confirmation / microstructure trigger",
        "spread": "Spread",
        "data_quality": "Market data healthy",
    }
    for key, label in simple.items():
        if key in ev:
            val = ev[key]
            if isinstance(val, (int, float)) and val != 0:
                steps.append(f"{label} (+{val} conf)")
            else:
                steps.append(label)

    for key in ("ob_retest", "fvg_retest"):
        for item in ev.get(key) or []:
            if not isinstance(item, dict):
                continue
            reaction = item.get("reaction")
            zone = item.get("zone_top") or item.get("zone_high")
            label = key.split("_")[0].upper()
            step = f"{label} retest {reaction}"
            if zone is not None:
                step += f" at {zone}"
            steps.append(step)

    mtf = ev.get("mtf_breakdown")
    if isinstance(mtf, dict):
        for tf, direction in mtf.items():
            steps.append(f"{tf} alignment: {direction}")

    contra = ev.get("contradiction")
    if isinstance(contra, dict):
        rec = contra.get("recommendation", "none")
        sev = contra.get("severity")
        reasons = contra.get("reasons") or []
        step = f"Contradiction: {rec}"
        if sev:
            step += f" ({sev})"
        if reasons:
            step += ": " + "; ".join(str(r) for r in reasons)
        steps.append(step)

    qg = ev.get("quality_gate")
    if isinstance(qg, dict):
        steps.append(f"Quality gate passed: {qg.get('passed')}")

    if not steps:
        expl = getattr(sig, "explanation", "") or ""
        steps.append(expl if expl else "No evidence captured")
    return steps


class BacktestEngine:
    """Replay 1m candles through the analysis pipeline and simulate trades."""

    def __init__(self, signal_engine: Optional[SignalEngine] = None,
                 strategy_mode: str = "malysian", fast: bool = False,
                 all_engines: bool = False) -> None:
        self._strategy_mode = strategy_mode
        self._signal_engine = signal_engine
        self._real_pipeline = signal_engine is None
        self._all_engines = all_engines
        # ponytail: fast=True skips the per-candle intelligence engines
        # (volatility/context/OB/FVG/POC/microstructure) that only feed the
        # contradiction engine's market_state. The SNR family treats contradiction
        # as advisory and falls back to a neutral market_state when context is
        # absent, so those engines are dead weight for an SNR-only backtest —
        # they were ~40% of runtime.
        self._fast = fast

        self._hot_cache = HotCache()
        self._candle_registry = CandleRegistry(
            timeframes=TIMEFRAMES, on_candle_close=self._on_candle_close
        )

        # Real-pipeline engine slots (populated only when building the pipeline).
        self._microstructure = None
        self._spread_engine = None
        self._volatility = None
        self._session = None
        self._volume_profile = None
        self._structure_engines: dict[int, Any] = {}
        self._liquidity_engines: dict[int, Any] = {}
        self._ob_engines: dict[int, Any] = {}
        self._fvg_engines: dict[int, Any] = {}
        self._poc_engines: dict[int, Any] = {}
        self._context_engine = None
        self._retest_engine = None
        self._order_flow_engines: dict[int, Any] = {}
        self._poi_engine = None
        self._supply_demand_engine = None
        self._engine_metrics = None
        self._engine_tracker: Optional[EngineCoverageTracker] = None
        self._concept_engines: dict[str, Any] = {}
        self._strategy_calls: dict[str, int] = {}
        self._strategy_signals: dict[str, list[str]] = {}
        self._strategy_errors: dict[str, list[str]] = {}
        self._contradiction_exercised = False

        # Replay state.
        self._collected: list[tuple[int, Any, dict]] = []
        self._base_candles: list[dict] = []
        self._open_times: list[Any] = []
        self._symbol: Optional[str] = None
        self._base_timeframe: int = 60
        self._uploaded_tfs: set[int] = set()
        # Uploaded higher-TF bars are fed into the hot cache only as their
        # close_time is reached, so a strategy can never read a future bar.
        self._uploaded_bars: dict[int, list[dict]] = {}
        self._uploaded_cursor: dict[int, int] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def run(
        self,
        candles_1m: list[dict],
        symbol: str,
        strategies: Optional[list[str]] = None,
        initial_balance: float = 10000.0,
        risk_per_trade: float = 0.01,
        progress_callback: Optional[Callable[[dict], None]] = None,
        higher_tf_candles: Optional[dict[int, list[dict]]] = None,
        base_timeframe: int = 60,
        funnel_only: bool = False,
        commission: float = 0.0,
        slippage: float = 0.0,
        fee_schedule=None,
        captured_spreads: Optional[list[dict]] = None,
        all_engines: Optional[bool] = None,
        max_daily_loss_pct: float | None = None,
        max_trades: int | None = None,
        max_trades_per_day: int | None = None,
        no_reentry_after_loss: bool = False,
        reentry_cooldown_bars: int = 0,
    ) -> BacktestResult:
        """
        Run a backtest over ``candles_1m`` and return a ``BacktestResult``.

        ``candles_1m`` are the BASE candles (the finest timeframe available) —
        normally 1-minute bars, but a real MT4 M15 upload passes 900s bars.
        ``base_timeframe`` is the seconds-per-base-bar (default 60).  Ticks are
        reconstructed from the base OHLC at 0/25/50/75% of the bar and the
        CandleRegistry re-aggregates every timeframe from that base, so M15
        base data yields M15/M30/H1/H4/D1 correctly.

        ``higher_tf_candles`` (optional) maps timeframe-seconds to lists of
        REAL higher-timeframe bars (from :func:`parse_tf_csv`, each carrying
        ``symbol``/``open_time``/OHLC/``volume``/``timeframe``).  These are
        preloaded into the hot cache and override aggregated bars for the
        strategy read path; the CandleRegistry still aggregates every timeframe
        for the per-TF intelligence engines (structure/liquidity/OB/FVG).

        ``progress_callback`` (optional) is invoked roughly every 1% of candles
        with ``{"processed", "total", "percent", "signals_so_far", "symbol"}``
        for streaming/observation UI.  The engine runs inline in the caller's
        thread, so the callback is invoked on the same thread (no locking).

        ``funnel_only`` (optional) replays the candles exactly as normal (so the
        signal engine runs and the SNR funnel counters populate) but SKIPS the
        per-trade bar-by-bar simulation, returning an empty trade set.  This is
        the fast path for tuning the funnel gates: it reports where candidate
        setups die without paying for each simulated trade's forward scan.
        """
        self._uploaded_tfs = set()
        self._base_timeframe = int(base_timeframe)
        if all_engines is not None:
            self._all_engines = bool(all_engines)
        self._engine_tracker = EngineCoverageTracker() if self._all_engines else None
        self._concept_engines = {spec.name: spec.engine_cls() for spec in CONCEPT_SPECS} if self._all_engines else {}
        self._strategy_calls = {}
        self._strategy_signals = {}
        self._strategy_errors = {}
        self._contradiction_exercised = False
        self._max_daily_loss_pct = max_daily_loss_pct
        self._max_trades = max_trades
        self._max_trades_per_day = max_trades_per_day
        self._no_reentry_after_loss = no_reentry_after_loss
        self._reentry_cooldown_bars = max(0, int(reentry_cooldown_bars or 0))
        if self._all_engines and not strategies:
            self._strategy_mode = "all"
        if not candles_1m:
            return BacktestResult(
                symbol=symbol, initial_balance=initial_balance,
                final_balance=initial_balance, total_pnl=0.0,
                overall_win_rate=0.0, per_strategy=[], trades=[],
                best_strategy=None,
            )

        if strategies:
            # ponytail: registry keys are "malysian" / "Moving_averages"; map the
            # common lowercase alias so a user-supplied "moving_averages" isn't
            # silently skipped (matches live evaluate()'s exact-match lookup).
            self._strategy_mode = ",".join(
                "Moving_averages" if s.lower() == "moving_averages" else s
                for s in strategies
            )

        if self._real_pipeline:
            self._build_real_pipeline()
        if self._signal_engine is not None:
            # Backtest replays are offline: never consult live ClickHouse data
            # or a champion model trained on future bars.
            try:
                self._signal_engine._backtest_mode = True
                if self._all_engines:
                    self._signal_engine._strict_levels = True
            except Exception:  # noqa: BLE001 — injected fake engines are read-only
                pass

        self._symbol = symbol
        self._base_candles = candles_1m
        self._open_times = [self._as_utc(c["open_time"]) for c in candles_1m]
        self._collected = []
        self._candle_registry.reset()
        self._hot_cache.reset()

        self._uploaded_bars = {}
        self._uploaded_cursor = {}
        self._uploaded_tfs = set()
        if higher_tf_candles:
            for tf, bars in higher_tf_candles.items():
                tf_int = int(tf)
                self._uploaded_bars[tf_int] = sorted(
                    list(bars),
                    key=lambda b: self._bar_time(b, tf_int) or datetime.min.replace(tzinfo=timezone.utc),
                )
                self._uploaded_cursor[tf_int] = 0
            self._uploaded_tfs = set(self._uploaded_bars.keys())

        # Reconstruct ticks from the base OHLC so CandleRegistry rebuilds the
        # bars (open/high/low/close) and aggregates every timeframe.  A trailing
        # sentinel tick closes the final base bar so no data is dropped.  Tick
        # offsets are proportional to the base timeframe (0/25/50/75%).
        total = len(candles_1m)
        base = self._base_timeframe
        offsets = (0, base // 4, base // 2, base * 3 // 4)
        # Report progress ~once per 1% of candles (at least once for tiny CSVs).
        progress_step = max(1, total // 100)
        last_ts = 0
        for i, c in enumerate(candles_1m):
            t0 = int(c["open_time"].timestamp())
            last_ts = t0
            o, h, l, cl = c["open"], c["high"], c["low"], c["close"]
            for price, offset in ((o, offsets[0]), (h, offsets[1]), (l, offsets[2]), (cl, offsets[3])):
                self._candle_registry.feed_tick(
                    symbol, price, price, (t0 + offset) * 1000
                )
            if progress_callback is not None and (
                (i + 1) % progress_step == 0 or i + 1 == total
            ):
                try:
                    progress_callback({
                        "processed": i + 1,
                        "total": total,
                        "percent": round((i + 1) / total * 100.0, 1),
                        "signals_so_far": len(self._collected),
                        "symbol": symbol,
                    })
                except Exception as exc:  # noqa: BLE001 — progress must never break replay
                    logger.debug("progress callback failed: %s", exc)
        if last_ts:
            self._candle_registry.feed_tick(
                symbol, candles_1m[-1]["close"], candles_1m[-1]["close"],
                (last_ts + base) * 1000,
            )

        return self._simulate(initial_balance, risk_per_trade, funnel_only=funnel_only, commission=commission, slippage=slippage, fee_schedule=fee_schedule, captured_spreads=captured_spreads)

    # ------------------------------------------------------------------
    # Candle-close callback (mirrors ticks_engine._on_candle_close)
    # ------------------------------------------------------------------
    def _bar_time(self, bar: dict, tf: int):
        raw = bar.get("open_time") or bar.get("time")
        if raw is None:
            return None
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        return self._as_utc(raw)

    def _bar_close_time(self, bar: dict, tf: int):
        raw = bar.get("close_time")
        if raw is not None:
            if isinstance(raw, (int, float)):
                return datetime.fromtimestamp(float(raw), tz=timezone.utc)
            return self._as_utc(raw)
        opened = self._bar_time(bar, tf)
        if opened is None:
            return None
        return opened + timedelta(seconds=int(tf))

    def _advance_uploaded_higher_tf(self, candle: dict) -> None:
        """Expose uploaded higher-TF bars only once their close has passed."""
        if not self._uploaded_bars:
            return
        tf = int(candle.get("timeframe") or self._base_timeframe)
        as_of = candle.get("close_time")
        if as_of is not None:
            as_of = self._as_utc(as_of)
        else:
            opened = self._as_utc(candle.get("open_time"))
            as_of = opened + timedelta(seconds=tf) if opened is not None else None
        if as_of is None:
            return
        for htf, bars in self._uploaded_bars.items():
            cur = self._uploaded_cursor.get(htf, 0)
            while cur < len(bars):
                bar = bars[cur]
                closed = self._bar_close_time(bar, htf)
                if closed is None or closed > as_of:
                    break
                if "symbol" not in bar:
                    bar = {**bar, "symbol": candle["symbol"]}
                if "timeframe" not in bar:
                    bar = {**bar, "timeframe": htf}
                self._hot_cache.add(bar)
                cur += 1
            self._uploaded_cursor[htf] = cur

    def _on_candle_close(self, candle: dict) -> None:
        symbol = candle["symbol"]
        tf = int(candle["timeframe"])
        tracker = self._engine_tracker

        self._advance_uploaded_higher_tf(candle)

        if tf in self._uploaded_tfs:
            # Real uploaded bars are authoritative for this timeframe — don't
            # clobber the hot-cache deque with aggregated bars.  Aggregation
            # still feeds the CandleRegistry + per-TF intelligence engines
            # (structure/liquidity/OB/FVG); ONLY the hot-cache read path
            # (signal engine's cache.get) is overridden.
            pass
        else:
            self._hot_cache.add(candle)

        if self._real_pipeline and not self._fast:
            if self._volatility is not None:
                try:
                    spread = 0.0
                    if self._microstructure is not None:
                        m = self._microstructure.get_metrics(symbol)
                        spread = m.spread_pips if m is not None else 0.0
                    self._volatility.update(symbol, candle, spread=spread)
                    if tracker is not None:
                        tracker.record_call("VolatilityEngine", bars=len(self._hot_cache.get(symbol, tf)), events=0)
                except Exception as exc:  # noqa: BLE001 — non-fatal
                    logger.debug("volatility update failed: %s", exc)

            if self._volume_profile is not None:
                try:
                    ot = candle.get("open_time")
                    if ot is not None:
                        # parser.py:325 guarantees timezone-aware UTC datetimes via
                        # datetime.fromtimestamp(bucket_start, tz=timezone.utc).
                        # No wall-clock fallback needed; none may be reintroduced.
                        ts_ms = int(ot.timestamp() * 1000)
                        self._volume_profile.feed_candle(
                            symbol, tf, float(candle["open"]), float(candle["high"]),
                            float(candle["low"]), float(candle["close"]), ts_ms,
                        )
                        if tracker is not None:
                            tracker.record_call("VolumeProfileEngine", bars=len(self._hot_cache.get(symbol, tf)), events=0)
                except Exception as exc:  # noqa: BLE001 — non-fatal
                    logger.debug("volume profile feed failed: %s", exc)

            # Gap-fill candles are synthetic — cache/persist but skip analysis.
            if candle.get("gap_filled"):
                return

            if tf not in self._structure_engines:
                self._structure_engines[tf] = MarketStructureEngine(swing_lookback=3)
                self._liquidity_engines[tf] = LiquidityEngine()
                self._ob_engines[tf] = OrderBlockEngine()
                self._fvg_engines[tf] = FVGEngine()
                self._poc_engines[tf] = POCEngine()

            if tracker is not None and self._all_engines:
                self._exercise_shared_engines(symbol, candle, tf)

            if self._context_engine is not None:
                try:
                    self._context_engine.update(symbol, candle)
                    if tracker is not None:
                        tracker.record_call("MarketContextEngine", bars=len(self._hot_cache.get(symbol, tf)), events=0)
                except Exception as exc:  # noqa: BLE001 — non-fatal
                    logger.debug("context update failed: %s", exc)
                    if tracker is not None:
                        tracker.record_error("MarketContextEngine", exc)

        # Evaluate signals on every candle close (event-driven, like live).
        # Backtest perf: skip the strategy status reports (UI-only, 2x compute).
        # The signal engine itself gates MTF/confluence off 1M/5M closes, so
        # the expensive strategy work is already avoided on low-TF closes.
        try:
            if self._all_engines:
                try:
                    signals = self._signal_engine.evaluate(
                        symbol, self._strategy_mode, closed_tf=tf, skip_status=True, merge_combined=False
                    )
                except TypeError:
                    signals = self._signal_engine.evaluate(
                        symbol, self._strategy_mode, closed_tf=tf, skip_status=True
                    )
                if tracker is not None:
                    tracker.record_call("SignalEngine", bars=len(self._hot_cache.get(symbol, tf)), events=len(signals or []))
            else:
                signals = self._signal_engine.evaluate(
                    symbol, self._strategy_mode, closed_tf=tf, skip_status=True
                )
        except Exception as exc:  # noqa: BLE001 — never break the replay
            logger.debug("signal evaluate failed: %s", exc)
            if tracker is not None:
                tracker.record_error("SignalEngine", exc)
            signals = []

        bars_by_tf = {t: len(self._hot_cache.get(symbol, t)) for t in TIMEFRAMES}
        if self._all_engines and tracker is not None:
            for name in StrategyRegistry.names():
                self._strategy_calls[name] = self._strategy_calls.get(name, 0) + 1
                if name.startswith("ict_"):
                    record_leaf_strategy_engine(tracker, name, bars_by_tf)
        for sig in (signals or []):
            evidence = dict(getattr(sig, "confidence_evidence", None) or {})
            is_no_levels = bool(evidence.get("no_levels"))
            if sig.state == SignalState.CONFIRMED or (self._all_engines and is_no_levels):
                idx = self._index_for_open_time(candle.get("open_time"))
                # Snapshot the levels NOW.  A refreshed signal keeps its
                # signal_id but is handed a new entry/SL/TP (and its evidence
                # dict is mutated in place), and _simulate keeps only the FIRST
                # collect per id — so without a snapshot the trade would be
                # entered on its first bar at the price of its last refresh.
                bar_close = candle.get("close_time") or candle.get("open_time")
                bar_close_iso = (
                    self._as_utc(bar_close).isoformat() if bar_close is not None else None
                )
                strategy_name = str(getattr(sig, "strategy", "") or "")
                version = (evidence.get("strategy") or {}).get("version", "") if isinstance(evidence.get("strategy"), dict) else ""
                params = (evidence.get("strategy") or {}).get("params", {}) if isinstance(evidence.get("strategy"), dict) else {}
                self._collected.append((idx, sig, {
                    "entry": float(sig.entry),
                    "stop_loss": float(sig.stop_loss),
                    "take_profit": float(sig.take_profit),
                    "evidence": evidence,
                    "signal_bar_time": bar_close_iso,
                    "emitted_time": bar_close_iso,
                    "no_levels": is_no_levels,
                    "no_levels_reason": evidence.get("levels_reason", ""),
                    "strategy_version": version,
                    "resolved_params": params,
                    "timeframe": tf,
                }))
                if tracker is not None and strategy_name:
                    self._strategy_signals.setdefault(strategy_name, []).append(sig.signal_id)
                    if strategy_name.startswith("ict_"):
                        record_leaf_strategy_engine(tracker, strategy_name, bars_by_tf, signal_id=sig.signal_id, no_levels=is_no_levels)

        if self._all_engines and tracker is not None:
            self._run_concept_engines(symbol, tf, candle)

    # ------------------------------------------------------------------
    # Trade simulation
    # ------------------------------------------------------------------
    def _simulate(self, initial_balance: float, risk_per_trade: float,
                  funnel_only: bool = False, commission: float = 0.0, slippage: float = 0.0,
                  fee_schedule=None, captured_spreads=None) -> BacktestResult:
        trades: list[dict] = []
        consumed: set[str] = set()
        balance = initial_balance

        self._collected.sort(key=lambda x: x[0])
        if funnel_only:
            return BacktestResult(
                symbol=self._symbol or "",
                initial_balance=initial_balance,
                final_balance=initial_balance,
                total_pnl=0.0,
                overall_win_rate=0.0,
                per_strategy=[],
                trades=[],
                best_strategy=None,
            )
        day_pnl: dict[str, float] = {}
        day_trades: dict[str, int] = {}
        blocked_loss_until_index: dict[str, int] = {}
        blocked_loss_day: dict[str, str] = {}
        total_filled = 0
        for idx, sig, levels in self._collected:
            sid = sig.signal_id
            if sid in consumed:
                continue
            consumed.add(sid)

            strategy_name = str(getattr(sig, "strategy", "") or "")
            bar = self._base_candles[idx] if 0 <= idx < len(self._base_candles) else {}
            day_key = ""
            ot = bar.get("open_time")
            if ot is not None:
                day_key = self._as_utc(ot).date().isoformat()
            blocked_reason = ""
            if self._max_trades is not None and total_filled >= int(self._max_trades):
                blocked_reason = f"max_trades reached ({self._max_trades})"
            elif self._max_trades_per_day is not None and day_key and day_trades.get(day_key, 0) >= int(self._max_trades_per_day):
                blocked_reason = f"max_trades_per_day reached ({self._max_trades_per_day})"
            elif self._max_daily_loss_pct is not None and day_key:
                limit = -abs(float(self._max_daily_loss_pct)) * float(initial_balance)
                if day_pnl.get(day_key, 0.0) <= limit:
                    blocked_reason = f"daily_loss_cap reached ({day_pnl.get(day_key, 0.0):.2f} <= {limit:.2f})"
            elif self._no_reentry_after_loss and strategy_name:
                if day_key and blocked_loss_day.get(strategy_name) == day_key:
                    blocked_reason = "reentry_blocked_after_loss_same_day"
                elif idx < blocked_loss_until_index.get(strategy_name, -1):
                    blocked_reason = f"reentry_cooldown_bars active until index {blocked_loss_until_index[strategy_name]}"

            if blocked_reason:
                trade = {
                    "signal_id": sig.signal_id,
                    "order_id": None,
                    "fill_id": None,
                    "order_type": "LIMIT",
                    "order_status": "BLOCKED_RISK",
                    "strategy": strategy_name,
                    "strategy_id": strategy_name,
                    "strategy_version": (levels or {}).get("strategy_version", ""),
                    "resolved_params": (levels or {}).get("resolved_params", {}),
                    "engine_class": (levels or {}).get("engine_class"),
                    "combined": bool(getattr(sig, "combined", False)),
                    "source_strategies": list(getattr(sig, "source_strategies", None) or ([strategy_name] if strategy_name else [])),
                    "direction": str(getattr(sig, "direction", "") or "").upper(),
                    "entry": float((levels or {}).get("entry", getattr(sig, "entry", 0.0) or 0.0)),
                    "requested_price": float((levels or {}).get("entry", getattr(sig, "entry", 0.0) or 0.0)),
                    "fill_price": None,
                    "filled_units": 0.0,
                    "filled_volume": 0.0,
                    "stop_loss": float((levels or {}).get("stop_loss", getattr(sig, "stop_loss", 0.0) or 0.0)),
                    "initial_stop_loss": float((levels or {}).get("stop_loss", getattr(sig, "stop_loss", 0.0) or 0.0)),
                    "take_profit": float((levels or {}).get("take_profit", getattr(sig, "take_profit", 0.0) or 0.0)),
                    "signal_bar_time": (levels or {}).get("signal_bar_time"),
                    "signal_bar_open_time": self._as_utc(ot).isoformat() if ot is not None else None,
                    "emitted_time": (levels or {}).get("emitted_time") or (levels or {}).get("signal_bar_time"),
                    "entry_time": None,
                    "exit": None,
                    "exit_time": None,
                    "outcome": "blocked_risk",
                    "pnl": 0.0,
                    "gross_pnl": 0.0,
                    "net_pnl": 0.0,
                    "cost_usd": 0.0,
                    "risk_usd": 0.0,
                    "cost_detail": None,
                    "spread_pips": None,
                    "slippage_usd": 0.0,
                    "commission_usd": 0.0,
                    "confidence": getattr(sig, "confidence_score", 0.0),
                    "strength": getattr(sig, "strength", None),
                    "explanation": getattr(sig, "explanation", ""),
                    "evidence": (levels or {}).get("evidence") or getattr(sig, "confidence_evidence", None),
                    "execution_steps": (build_execution_steps(sig) + [f"Blocked by risk rule: {blocked_reason}."]),
                    "reason": blocked_reason,
                }
                trades.append(trade)
                continue

            trade = self._simulate_trade(sig, idx, levels, risk_per_trade, balance, commission=commission, slippage=slippage, fee_schedule=fee_schedule, captured_spreads=captured_spreads)
            trades.append(trade)
            balance += trade["pnl"]
            if trade.get("order_status") == "FILLED":
                total_filled += 1
                if day_key:
                    day_pnl[day_key] = day_pnl.get(day_key, 0.0) + float(trade.get("pnl", 0.0) or 0.0)
                    day_trades[day_key] = day_trades.get(day_key, 0) + 1
                if trade.get("outcome") == "loss" and strategy_name:
                    if self._no_reentry_after_loss and day_key:
                        blocked_loss_day[strategy_name] = day_key
                    if self._reentry_cooldown_bars > 0:
                        blocked_loss_until_index[strategy_name] = max(blocked_loss_until_index.get(strategy_name, -1), idx + self._reentry_cooldown_bars)
            if self._engine_tracker is not None:
                ev = (trade.get("evidence") or {})
                eng = trade.get("engine_class") or (ev.get("engine_class") if isinstance(ev, dict) else None)
                if not eng and str(trade.get("strategy", "")).startswith("ict_"):
                    eng = LEAF_STRATEGY_TO_ENGINE.get(str(trade["strategy"]))
                if eng:
                    self._engine_tracker.record_trade(eng, trade)

        per_strategy = self._compute_metrics(trades)
        overall = self._overall_win_rate(trades)
        best = self._best_strategy(per_strategy)
        final_balance = initial_balance + sum(t["pnl"] for t in trades)
        engine_results = self._engine_tracker.finalize() if self._engine_tracker is not None else []
        strategy_results = self._build_strategy_results(trades)
        robustness = self._robustness_report(trades, self._base_candles)

        return BacktestResult(
            symbol=self._symbol or "",
            initial_balance=initial_balance,
            final_balance=final_balance,
            total_pnl=final_balance - initial_balance,
            overall_win_rate=overall,
            per_strategy=per_strategy,
            trades=trades,
            best_strategy=best,
            engine_results=engine_results,
            strategy_results=strategy_results,
            robustness=robustness,
        )

    def _simulate_trade(self, sig: Any, idx: int, levels: Optional[dict] = None,
                        risk_per_trade: float = 0.01,
                        current_balance: float = 10000.0,
                        commission: float = 0.0,
                        slippage: float = 0.0,
                        fee_schedule=None,
                        captured_spreads=None) -> dict:
        direction = str(sig.direction or "").upper()
        # ``levels`` is the snapshot taken when the signal was collected; fall
        # back to the live signal for direct/unit callers.
        levels = levels or {}
        entry = float(levels.get("entry", sig.entry))
        sl = float(levels.get("stop_loss", sig.stop_loss))
        tp = float(levels.get("take_profit", sig.take_profit))
        initial_sl = sl

        sources = list(getattr(sig, "source_strategies", None) or [])
        if not sources and sig.strategy:
            sources = [sig.strategy]
        combined = bool(getattr(sig, "combined", False)) or len(set(sources)) > 1
        signal_bar_time = levels.get("signal_bar_time")
        if signal_bar_time is None and 0 <= idx < len(self._base_candles):
            ot = self._base_candles[idx].get("open_time")
            signal_bar_time = self._as_utc(ot).isoformat() if ot is not None else None

        evidence = levels.get("evidence") or getattr(sig, "confidence_evidence", None) or {}
        strategy_meta = evidence.get("strategy") if isinstance(evidence, dict) else {}
        if not isinstance(strategy_meta, dict):
            strategy_meta = {}
        no_levels = bool(levels.get("no_levels") or (isinstance(evidence, dict) and evidence.get("no_levels")))
        order_id = None if no_levels else f"BT-{sig.signal_id}"
        fill_id = None if no_levels else f"FILL-{sig.signal_id}"

        def _base_trade(**extra) -> dict:
            row = {
                "signal_id": sig.signal_id,
                "order_id": order_id,
                "fill_id": fill_id,
                "order_type": "LIMIT",
                "order_status": "UNFILLED",
                "strategy": sig.strategy,
                "strategy_id": strategy_meta.get("strategy_id", sig.strategy),
                "strategy_version": levels.get("strategy_version") or strategy_meta.get("version", ""),
                "resolved_params": levels.get("resolved_params") or strategy_meta.get("params", {}),
                "engine_class": levels.get("engine_class") or (evidence.get("engine_class") if isinstance(evidence, dict) else None),
                "combined": combined,
                "source_strategies": sources,
                "direction": direction,
                "entry": entry,
                "requested_price": entry,
                "fill_price": None,
                "filled_units": 0.0,
                "filled_volume": 0.0,
                "stop_loss": sl,
                "initial_stop_loss": initial_sl,
                "take_profit": tp,
                "signal_bar_time": signal_bar_time,
                "signal_bar_open_time": (
                    self._as_utc(self._base_candles[idx]["open_time"]).isoformat()
                    if 0 <= idx < len(self._base_candles)
                    and self._base_candles[idx].get("open_time") is not None
                    else None
                ),
                "emitted_time": levels.get("emitted_time") or signal_bar_time,
                "entry_time": None,
                "exit": None,
                "exit_time": None,
                "outcome": "unfilled",
                "pnl": 0.0,
                "gross_pnl": 0.0,
                "net_pnl": 0.0,
                "cost_usd": 0.0,
                "risk_usd": 0.0,
                "cost_detail": None,
                "spread_pips": None,
                "slippage_usd": 0.0,
                "commission_usd": 0.0,
                "confidence": sig.confidence_score,
                "strength": sig.strength or Signal.classify_strength(sig.confidence_score),
                "explanation": sig.explanation,
                "evidence": evidence,
                "execution_steps": build_execution_steps(sig),
            }
            row.update(extra)
            return row

        if no_levels:
            return _base_trade(
                order_status="NO_LEVELS",
                outcome="no_levels",
                reason=levels.get("no_levels_reason") or (evidence.get("levels_reason") if isinstance(evidence, dict) else "") or "missing explicit entry/stop/target",
                execution_steps=(build_execution_steps(sig) + ["No order placed: explicit entry/stop/target missing (NO_LEVELS)."]),
            )

        # A signal is emitted on the CLOSE of bar ``idx``.  Entry can never
        # happen before the next bar opens, and a limit/zone entry only fills
        # when price actually trades through it (no optimistic fill at a price
        # the market never printed).
        fill_idx = None
        fill_price = None
        filled_at_open = False
        for j in range(idx + 1, len(self._base_candles)):
            c = self._base_candles[j]
            c_open = float(c["open"])
            if direction == "BUY":
                if float(c["low"]) <= entry:
                    filled_at_open = c_open <= entry
                    fill_price = min(entry, c_open) if filled_at_open else entry
                    fill_idx = j
                    break
            else:
                if float(c["high"]) >= entry:
                    filled_at_open = c_open >= entry
                    fill_price = max(entry, c_open) if filled_at_open else entry
                    fill_idx = j
                    break
        if fill_idx is None:
            return _base_trade()

        fill_price = float(fill_price)
        price_risk = abs(entry - sl)
        risk_amount = current_balance * risk_per_trade
        units = risk_amount / price_risk if price_risk > 0 else 0.0

        exit_price: Optional[float] = None
        exit_time: Optional[Any] = None
        outcome = "expired"

        # 1R partial + breakeven (mirrors live Signal.update_trailing_stop):
        # first touch of 1R banks 50% and moves SL to entry.  SL is still
        # checked first inside each bar (conservative SL-first sequencing).
        partial_level = entry + price_risk if direction == "BUY" else entry - price_risk
        partial_hit = False
        partial_exit: Optional[float] = None

        check_from = fill_idx if filled_at_open else fill_idx + 1
        for j in range(check_from, len(self._base_candles)):
            c = self._base_candles[j]
            if direction == "BUY":
                if c["low"] <= sl:
                    exit_price, outcome, exit_time = sl, ("scratch" if partial_hit else "loss"), c["open_time"]
                    break
                if not partial_hit and c["high"] >= partial_level:
                    partial_hit, partial_exit = True, partial_level
                    sl = entry  # BE on the remainder
                if c["high"] >= tp:
                    exit_price, outcome, exit_time = tp, "win", c["open_time"]
                    break
            else:  # SELL
                if c["high"] >= sl:
                    exit_price, outcome, exit_time = sl, ("scratch" if partial_hit else "loss"), c["open_time"]
                    break
                if not partial_hit and c["low"] <= partial_level:
                    partial_hit, partial_exit = True, partial_level
                    sl = entry  # BE on the remainder
                if c["low"] <= tp:
                    exit_price, outcome, exit_time = tp, "win", c["open_time"]
                    break

        if exit_price is None:
            last = self._base_candles[-1]
            exit_price = float(last["close"])
            exit_time = last["open_time"]
            outcome = "expired"

        if partial_hit and partial_exit is not None:
            # 50% banked at 1R, remainder at the final exit.
            if direction == "BUY":
                gross_pnl = 0.5 * (partial_exit - fill_price) * units + 0.5 * (exit_price - fill_price) * units
            else:
                gross_pnl = 0.5 * (fill_price - partial_exit) * units + 0.5 * (fill_price - exit_price) * units
        elif direction == "BUY":
            gross_pnl = (exit_price - fill_price) * units
        else:
            gross_pnl = (fill_price - exit_price) * units

        entry_time = self._base_candles[fill_idx]["open_time"]
        captured = None
        if captured_spreads and entry_time is not None:
            from forex.research.cost_model import captured_spread_pips as _captured_spread_pips
            entry_ts = entry_time.timestamp() if hasattr(entry_time, "timestamp") else float(entry_time)
            # Use the spread observed at entry (causal); never average future spreads.
            captured = _captured_spread_pips(captured_spreads, entry_ts, entry_ts)

        manual_slippage_usd = abs(float(slippage)) * units
        manual_commission_usd = abs(float(commission))
        if fee_schedule is not None:
            from forex.research.cost_model import total_trade_cost_usd
            cost_detail = total_trade_cost_usd(
                self._symbol or "",
                units,
                fee_schedule,
                sides=2,
                captured_spread=(captured or {}).get("spread_pips"),
            )
            cost_detail["manual_slippage_usd"] = round(manual_slippage_usd, 8)
            cost_detail["manual_commission_usd"] = round(manual_commission_usd, 8)
            cost_detail["total_usd"] = round(
                float(cost_detail["total_usd"]) + manual_slippage_usd + manual_commission_usd, 8
            )
            if captured:
                cost_detail["captured_spread"] = captured
        else:
            cost_detail = {
                "spread_usd": 0.0,
                "slippage_usd": round(manual_slippage_usd, 8),
                "commission_usd": round(manual_commission_usd, 8),
                "total_usd": round(manual_slippage_usd + manual_commission_usd, 8),
                "spread_source": "none",
            }
        cost = float(cost_detail["total_usd"])
        pnl = gross_pnl - cost
        pips = (cost_detail.get("pips") or {}) if isinstance(cost_detail, dict) else {}

        return _base_trade(
            order_status="FILLED",
            fill_price=round(fill_price, 8),
            filled_units=round(units, 8),
            filled_volume=round(units, 8),
            stop_loss=sl,
            entry_time=entry_time.isoformat() if entry_time else None,
            exit=exit_price,
            exit_time=exit_time.isoformat() if exit_time else None,
            outcome=outcome,
            pnl=round(pnl, 2),
            gross_pnl=round(gross_pnl, 2),
            net_pnl=round(pnl, 2),
            cost_usd=round(cost, 8),
            risk_usd=round(risk_amount, 8),
            cost_detail=cost_detail,
            spread_pips=pips.get("spread"),
            slippage_usd=cost_detail.get("slippage_usd"),
            commission_usd=cost_detail.get("commission_usd"),
        )

    # ------------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------------
    def _compute_metrics(self, trades: list[dict]) -> list[StrategyBacktestResult]:
        by_strategy: dict[str, list[dict]] = {}
        for t in trades:
            by_strategy.setdefault(t["strategy"], []).append(t)

        results: list[StrategyBacktestResult] = []
        for strategy, strat_trades in by_strategy.items():
            strat_trades = [t for t in strat_trades if t.get("outcome") not in ("unfilled", "no_levels", "blocked_risk")]
            if not strat_trades:
                continue
            total = len(strat_trades)
            wins = [t for t in strat_trades if t["outcome"] == "win"]
            losses = [t for t in strat_trades if t["outcome"] == "loss"]
            expired = [t for t in strat_trades if t["outcome"] == "expired"]

            win_rate = (len(wins) / total * 100.0) if total else 0.0
            wins_pnl = sum(t["pnl"] for t in wins)
            losses_pnl = sum(abs(t["pnl"]) for t in losses)
            total_pnl = sum(t["pnl"] for t in strat_trades)

            if losses_pnl > 0:
                profit_factor = wins_pnl / losses_pnl
            elif wins_pnl > 0:
                profit_factor = float("inf")
            else:
                profit_factor = 0.0

            avg_win = wins_pnl / len(wins) if wins else 0.0
            avg_loss = -losses_pnl / len(losses) if losses else 0.0
            expectancy = total_pnl / total if total else 0.0

            results.append(StrategyBacktestResult(
                strategy=strategy,
                total_trades=total,
                wins=len(wins),
                losses=len(losses),
                expired=len(expired),
                win_rate=win_rate,
                profit_factor=profit_factor,
                total_pnl=total_pnl,
                avg_win=avg_win,
                avg_loss=avg_loss,
                max_drawdown=self._max_drawdown(strat_trades),
                expectancy=expectancy,
            ))
        return results

    @staticmethod
    def _max_drawdown(trades: list[dict]) -> float:
        """Peak-to-trough on the cumulative pnl of this strategy's trades."""
        peak = 0.0
        trough = 0.0
        cum = 0.0
        for t in trades:
            cum += t["pnl"]
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > trough:
                trough = dd
        return trough

    @staticmethod
    def _overall_win_rate(trades: list[dict]) -> float:
        filled = [t for t in trades if t.get("outcome") not in ("unfilled", "no_levels", "blocked_risk")]
        if not filled:
            return 0.0
        wins = sum(1 for t in filled if t["outcome"] == "win")
        return wins / len(filled) * 100.0

    @staticmethod
    def _best_strategy(per_strategy: list[StrategyBacktestResult]) -> Optional[str]:
        if not per_strategy:
            return None
        passing = [s for s in per_strategy if s.passes_70_gate]
        pool = passing if passing else per_strategy
        return max(pool, key=lambda s: s.win_rate).strategy

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _as_utc(dt: Any) -> Any:
        if dt is None:
            return None
        if getattr(dt, "tzinfo", None) is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _robustness_report(self, trades: list[dict], candles_1m: list[dict]) -> dict[str, Any]:
        """Small-sample robustness diagnostics. No tuning/fitting performed."""
        filled = [t for t in trades if t.get("order_status") == "FILLED"]
        def _stats(items):
            n = len(items)
            wins = sum(1 for t in items if t.get("outcome") == "win")
            losses = sum(1 for t in items if t.get("outcome") == "loss")
            pnl = sum(float(t.get("pnl", 0.0) or 0.0) for t in items)
            return {
                "trades": n,
                "wins": wins,
                "losses": losses,
                "win_rate": round((wins / n * 100.0), 2) if n else 0.0,
                "pnl": round(pnl, 2),
            }

        mid = len(candles_1m) // 2
        mid_time = None
        if 0 <= mid < len(candles_1m):
            ot = candles_1m[mid].get("open_time")
            mid_time = ot.isoformat() if hasattr(ot, "isoformat") else str(ot)
        first_half = []
        second_half = []
        for t in filled:
            # use signal bar index/time proxy
            sb = t.get("signal_bar_open_time") or t.get("signal_bar_time")
            if sb and mid_time and str(sb) <= str(mid_time):
                first_half.append(t)
            else:
                second_half.append(t)
        overall = _stats(filled)
        h1 = _stats(first_half)
        h2 = _stats(second_half)
        # overfit/underfit signals (heuristic, not proof)
        signals = []
        if len(candles_1m) < 5000:
            signals.append("LIMITED_SAMPLE: <5000 bars; not statistically robust.")
        if overall["trades"] < 30:
            signals.append("LOW_TRADE_COUNT: <30 filled trades; win-rate/expectancy unstable.")
        if overall["trades"] == 0:
            signals.append("NO_FILLED_TRADES: cannot assess overfit/underfit from outcomes.")
        if h1["trades"] and h2["trades"]:
            delta = abs(h1["win_rate"] - h2["win_rate"])
            if delta >= 30:
                signals.append(f"REGIME_INSTABILITY: split-half win-rate delta {delta:.1f}pp.")
            else:
                signals.append(f"SPLIT_HALF_STABLE: win-rate delta {delta:.1f}pp (small sample).")
        else:
            signals.append("SPLIT_HALF_INCONCLUSIVE: one half has no filled trades.")
        return {
            "bars": len(candles_1m),
            "window_start": candles_1m[0].get("open_time").isoformat() if candles_1m and hasattr(candles_1m[0].get("open_time"), "isoformat") else None,
            "window_end": candles_1m[-1].get("open_time").isoformat() if candles_1m and hasattr(candles_1m[-1].get("open_time"), "isoformat") else None,
            "split_mid_time": mid_time,
            "overall_filled": overall,
            "first_half_filled": h1,
            "second_half_filled": h2,
            "signals": signals,
            "proof_note": "No tuning/fitting performed. Split-half is a within-window diagnostic only; proof beyond this window requires additional out-of-sample windows/files.",
        }

    def _build_strategy_results(self, trades: list[dict]) -> list[dict]:
        rows: list[dict] = []
        by_strategy: dict[str, list[dict]] = {}
        for t in trades:
            by_strategy.setdefault(str(t.get("strategy", "")), []).append(t)
        for name in StrategyRegistry.names():
            calls = self._strategy_calls.get(name, 0)
            strat_trades = by_strategy.get(name, [])
            signals = len(self._strategy_signals.get(name, [])) or len(strat_trades)
            fills = sum(1 for t in strat_trades if t.get("order_status") == "FILLED")
            unfilled = sum(1 for t in strat_trades if t.get("order_status") == "UNFILLED")
            no_levels = sum(1 for t in strat_trades if t.get("order_status") == "NO_LEVELS")
            errors = self._strategy_errors.get(name, [])
            if errors:
                status = "ERROR"
            elif signals > 0:
                status = "SIGNAL"
            elif calls == 0:
                status = "INSUFFICIENT_HISTORY"
            else:
                status = "NO_SETUP"
            version = ""
            params = {}
            if strat_trades:
                version = strat_trades[-1].get("strategy_version", "")
                params = strat_trades[-1].get("resolved_params", {})
            else:
                try:
                    strategy = self._signal_engine._make_strategy(StrategyRegistry.get(name)) if self._signal_engine else StrategyRegistry.get(name)()
                    meta = strategy.metadata()
                    version, params = meta.get("version", ""), meta.get("params", {})
                except Exception:
                    pass
            rows.append({
                "strategy": name,
                "version": version,
                "resolved_params": params,
                "calls": calls,
                "signals": signals,
                "orders": sum(1 for t in strat_trades if t.get("order_id")),
                "fills": fills,
                "unfilled": unfilled,
                "no_levels": no_levels,
                "status": status,
                "signal_ids": [t.get("signal_id") for t in strat_trades],
                "order_ids": [t.get("order_id") for t in strat_trades if t.get("order_id")],
                "fill_ids": [t.get("fill_id") for t in strat_trades if t.get("fill_id")],
                "errors": errors,
            })
        # include unregistered concepts as strategy-like rows
        for spec in CONCEPT_SPECS:
            strat_trades = by_strategy.get(spec.name, [])
            report = self._engine_tracker.get(spec.engine_cls.__name__) if self._engine_tracker else None
            rows.append({
                "strategy": spec.name,
                "version": spec.version,
                "resolved_params": report.params if report else {},
                "calls": report.calls if report else 0,
                "signals": len(strat_trades),
                "orders": sum(1 for t in strat_trades if t.get("order_id")),
                "fills": sum(1 for t in strat_trades if t.get("order_status") == "FILLED"),
                "unfilled": sum(1 for t in strat_trades if t.get("order_status") == "UNFILLED"),
                "no_levels": sum(1 for t in strat_trades if t.get("order_status") == "NO_LEVELS"),
                "status": report.status if report and report.status else ("SIGNAL" if strat_trades else "NO_SETUP"),
                "signal_ids": [t.get("signal_id") for t in strat_trades],
                "order_ids": [t.get("order_id") for t in strat_trades if t.get("order_id")],
                "fill_ids": [t.get("fill_id") for t in strat_trades if t.get("fill_id")],
                "errors": report.errors if report else [],
            })
        return rows

    def _index_for_open_time(self, open_time: Any) -> int:
        """Map a closed candle's open_time to the nearest preceding base-candle index."""
        if open_time is None or not self._open_times:
            return 0
        open_time = self._as_utc(open_time)
        pos = bisect.bisect_right(self._open_times, open_time)
        return max(0, pos - 1)

    def _exercise_shared_engines(self, symbol: str, candle: dict, tf: int) -> None:
        tracker = self._engine_tracker
        if tracker is None:
            return
        bars = self._hot_cache.get(symbol, tf)
        bar_n = len(bars)
        ot = candle.get("open_time")
        ts_ms = int(self._as_utc(ot).timestamp() * 1000) if ot is not None else 0
        price = float(candle.get("close", 0.0) or 0.0)
        # Microstructure / Session / Spread
        for name, fn in (
            ("MicrostructureEngine", lambda: self._microstructure.feed(symbol, price, price, 0.0, ts_ms) if self._microstructure else None),
            ("SessionEngine", lambda: self._session.update(symbol, price, self._as_utc(ot) or datetime.now(timezone.utc)) if self._session and ot is not None else None),
            ("SpreadEngine", lambda: self._spread_engine.update(symbol, 0.0) if self._spread_engine else None),
        ):
            try:
                fn()
                tracker.record_call(name, bars=bar_n, events=0)
            except Exception as exc:  # noqa: BLE001
                tracker.record_error(name, exc)
        # Per-TF structure/liquidity/OB/FVG/POC are created lazily on close.
        for name, engine_map in (
            ("MarketStructureEngine", self._structure_engines),
            ("LiquidityEngine", self._liquidity_engines),
            ("OrderBlockEngine", self._ob_engines),
            ("FVGEngine", self._fvg_engines),
            ("POCEngine", self._poc_engines),
        ):
            eng = engine_map.get(tf)
            if eng is None:
                continue
            try:
                events = []
                if name == "MarketStructureEngine":
                    events = eng.analyze(bars, tf)
                elif name == "LiquidityEngine":
                    events = eng.analyze(bars)
                elif name == "OrderBlockEngine":
                    events = eng.analyze(bars)
                elif name == "FVGEngine":
                    events = eng.analyze(bars, tf)
                elif name == "POCEngine":
                    res = eng.compute_from_candles(bars, tf)
                    events = [res] if res is not None else []
                tracker.record_call(name, bars=bar_n, events=len(events or []))
                tracker.record_call(name, bars=bar_n, events=0)
            except Exception as exc:  # noqa: BLE001
                tracker.record_error(name, exc)
        # Order flow
        of = self._order_flow_engines.get(tf)
        if of is not None:
            try:
                ev = of.update(symbol, candle, tf)
                tracker.record_call("OrderFlowEngine", bars=bar_n, events=1 if ev else 0)
            except Exception as exc:  # noqa: BLE001
                tracker.record_error("OrderFlowEngine", exc)
        # Supply/Demand
        if self._supply_demand_engine is not None:
            try:
                ev = self._supply_demand_engine.analyze(bars, tf, symbol=symbol)
                tracker.record_call("SupplyDemandEngine", bars=bar_n, events=len(ev or []))
            except Exception as exc:  # noqa: BLE001
                tracker.record_error("SupplyDemandEngine", exc)
        # POI with zones from OB/FVG
        if self._poi_engine is not None:
            try:
                zones = []
                ob_eng = self._ob_engines.get(tf)
                fvg_eng = self._fvg_engines.get(tf)
                if ob_eng is not None:
                    for ob in ob_eng.get_active(limit=10):
                        zones.append({"low": float(getattr(ob, "low", 0.0) or 0.0), "high": float(getattr(ob, "high", 0.0) or 0.0), "kind": "ORDER_BLOCK", "direction": str(getattr(getattr(ob, "direction", ""), "value", getattr(ob, "direction", "")))})
                if fvg_eng is not None:
                    for fvg in fvg_eng.get_active(symbol, tf)[:10]:
                        zones.append({"lower_boundary": float(getattr(fvg, "lower_boundary", 0.0) or 0.0), "upper_boundary": float(getattr(fvg, "upper_boundary", 0.0) or 0.0), "kind": "FVG", "direction": str(getattr(getattr(fvg, "direction", ""), "value", getattr(fvg, "direction", "")))})
                ev = self._poi_engine.analyze(bars, tf, symbol=symbol, zones=zones, context={})
                tracker.record_call("PoiEngine", bars=bar_n, events=len(ev or []))
            except Exception as exc:  # noqa: BLE001
                tracker.record_error("PoiEngine", exc)
        # Retest
        if self._retest_engine is not None:
            try:
                _ = self._retest_engine.get_recent(symbol, tf)
                tracker.record_call("RetestEngine", bars=bar_n, events=0)
            except Exception as exc:  # noqa: BLE001
                tracker.record_error("RetestEngine", exc)
        # Contradiction + metrics exercise once per close
        try:
            from forex.analysis.contradiction import ContradictionEngine
            rep = ContradictionEngine().analyze(symbol, "BUY", {"trend": 0.5}, {"spread_regime": "NORMAL"}, base_confidence=50.0)
            tracker.record_call("ContradictionEngine", bars=bar_n, events=1 if rep else 0)
        except Exception as exc:  # noqa: BLE001
            tracker.record_error("ContradictionEngine", exc)
        if self._engine_metrics is not None:
            try:
                self._engine_metrics.increment("backtest.candle_close")
                self._engine_metrics.snapshot()
                tracker.record_call("EngineMetrics", bars=bar_n, events=0)
            except Exception as exc:  # noqa: BLE001
                tracker.record_error("EngineMetrics", exc)

    def _run_concept_engines(self, symbol: str, tf: int, candle: dict) -> None:
        tracker = self._engine_tracker
        if tracker is None:
            return
        for spec in CONCEPT_SPECS:
            if spec.timeframe != tf:
                continue
            engine = self._concept_engines.get(spec.name)
            if engine is None:
                continue
            bars = self._hot_cache.get(symbol, tf)
            zones = None
            if spec.name == "flip_zone":
                zones = self._collect_flip_zones(symbol, tf)
            if spec.name == "pd_array":
                zones = self._collect_pd_zones(symbol, tf)
            setups = run_concept_spec(spec, engine, bars, tf, symbol, tracker, zones=zones)
            for setup in setups:
                idx = self._index_for_open_time(candle.get("open_time"))
                bar_close = candle.get("close_time") or candle.get("open_time")
                bar_close_iso = self._as_utc(bar_close).isoformat() if bar_close is not None else None
                direction = str(setup["direction"]).upper()
                entry = float(setup.get("entry", 0.0) or 0.0)
                stop = float(setup.get("stop", 0.0) or 0.0)
                target = float(setup.get("target", 0.0) or 0.0)
                no_levels = not (entry > 0 and stop > 0 and target > 0)
                reason = setup.get("no_levels_reason") or "missing explicit entry/stop/target"
                sid = f"{symbol}-{spec.name}-{tf}-{int(self._as_utc(candle.get('open_time')).timestamp()) if candle.get('open_time') else 0}"
                evidence = {
                    "source": "concept_engine",
                    "concept": spec.name,
                    "engine_class": spec.engine_cls.__name__,
                    "event": setup.get("event"),
                    "payload": setup.get("payload"),
                    "strategy": {"strategy_id": spec.name, "version": spec.version, "params": setup.get("params", {})},
                    "no_levels": no_levels,
                    "levels_source": "EXPLICIT" if not no_levels else "NO_LEVELS",
                    "levels_reason": "" if not no_levels else reason,
                }
                sig = Signal(
                    signal_id=sid,
                    symbol=symbol,
                    direction=direction,
                    entry=entry if not no_levels else 0.0,
                    stop_loss=stop if not no_levels else 0.0,
                    take_profit=target if not no_levels else 0.0,
                    entry_zone_low=entry if not no_levels else 0.0,
                    entry_zone_high=entry if not no_levels else 0.0,
                    confidence_score=50.0,
                    confidence_evidence=evidence,
                    explanation=f"{spec.name} {setup.get('event')} {direction}",
                    strategy=spec.name,
                    timeframe=str(tf),
                    state=SignalState.CONFIRMED,
                )
                self._collected.append((idx, sig, {
                    "entry": sig.entry,
                    "stop_loss": sig.stop_loss,
                    "take_profit": sig.take_profit,
                    "evidence": evidence,
                    "signal_bar_time": bar_close_iso,
                    "emitted_time": bar_close_iso,
                    "no_levels": no_levels,
                    "no_levels_reason": "" if not no_levels else reason,
                    "strategy_version": spec.version,
                    "resolved_params": setup.get("params", {}),
                    "timeframe": tf,
                    "engine_class": spec.engine_cls.__name__,
                }))
                tracker.record_setup(spec.engine_cls.__name__, sid, no_levels=no_levels)

    def _collect_flip_zones(self, symbol: str, tf: int) -> list[dict]:
        zones = []
        for ob in (self._ob_engines.get(tf).get_active(limit=10) if self._ob_engines.get(tf) else []):
            zones.append({"low": float(getattr(ob, "low", 0.0) or 0.0), "high": float(getattr(ob, "high", 0.0) or 0.0), "kind": "ORDER_BLOCK", "direction": str(getattr(getattr(ob, "direction", ""), "value", getattr(ob, "direction", "")))})
        for fvg in (self._fvg_engines.get(tf).get_active(symbol, tf)[:10] if self._fvg_engines.get(tf) else []):
            zones.append({"lower_boundary": float(getattr(fvg, "lower_boundary", 0.0) or 0.0), "upper_boundary": float(getattr(fvg, "upper_boundary", 0.0) or 0.0), "kind": "FVG", "direction": str(getattr(getattr(fvg, "direction", ""), "value", getattr(fvg, "direction", "")))})
        return zones

    def _collect_pd_zones(self, symbol: str, tf: int) -> list[dict]:
        zones = []
        for ob in (self._ob_engines.get(tf).get_active(limit=10) if self._ob_engines.get(tf) else []):
            zones.append({"low": float(getattr(ob, "low", 0.0) or 0.0), "high": float(getattr(ob, "high", 0.0) or 0.0), "kind": "ORDER_BLOCK"})
        for fvg in (self._fvg_engines.get(tf).get_active(symbol, tf)[:10] if self._fvg_engines.get(tf) else []):
            zones.append({"low": float(getattr(fvg, "lower_boundary", 0.0) or 0.0), "high": float(getattr(fvg, "upper_boundary", 0.0) or 0.0), "kind": "FVG"})
        return zones

    def _build_real_pipeline(self) -> None:
        """Construct the full analysis pipeline (mirrors ticks_engine)."""
        self._microstructure = MicrostructureEngine()
        self._spread_engine = SpreadEngine()
        self._volatility = VolatilityEngine()
        self._session = SessionEngine()
        self._volume_profile = VolumeProfileEngine()
        self._structure_engines = {}
        self._liquidity_engines = {}
        self._ob_engines = {}
        self._fvg_engines = {}
        self._poc_engines = {}
        self._order_flow_engines = {tf: OrderFlowEngine() for tf in TIMEFRAMES} if self._all_engines else {}
        self._poi_engine = PoiEngine() if self._all_engines else None
        self._supply_demand_engine = SupplyDemandEngine() if self._all_engines else None
        self._engine_metrics = EngineMetrics() if self._all_engines else None
        self._context_engine = MarketContextEngine(
            structure_engines=self._structure_engines,
            liquidity_engines=self._liquidity_engines,
            ob_engines=self._ob_engines,
            fvg_engines=self._fvg_engines,
            poc_engines=self._poc_engines,
            microstructure_engine=self._microstructure,
            order_flow_engines=self._order_flow_engines,
            volatility_engine=self._volatility,
            session_engine=self._session,
            spread_engine=self._spread_engine,
            volume_profile_engine=self._volume_profile,
            cache=self._hot_cache,
        )
        self._retest_engine = RetestEngine(self._hot_cache)
        primary_order_flow = self._order_flow_engines.get(300) or self._order_flow_engines.get(900)
        self._signal_engine = SignalEngine(
            lifecycle=SignalLifecycleManager(max_active=100_000),
            cache=self._hot_cache,
            structure_engines=self._structure_engines,
            liquidity_engines=self._liquidity_engines,
            ob_engines=self._ob_engines,
            fvg_engines=self._fvg_engines,
            poc_engines=self._poc_engines,
            microstructure_engine=self._microstructure,
            order_flow_engine=primary_order_flow,
            volatility_engine=self._volatility,
            session_engine=self._session,
            spread_engine=self._spread_engine,
            volume_profile_engine=self._volume_profile,
            context_engine=self._context_engine,
            retest_engine=self._retest_engine,
            min_confidence=30,
            min_rr=1.5,
        )
        if self._all_engines and self._engine_tracker is not None:
            for name in ("SignalEngine", "MarketContextEngine", "ContradictionEngine", "EngineMetrics"):
                self._engine_tracker.record_call(name, bars=0, version="runtime")
            self._engine_tracker.get("EngineMetrics").params = {"source": "backtest all-engines"}
            if self._engine_metrics is not None:
                self._engine_metrics.increment("backtest.all_engines.start")
