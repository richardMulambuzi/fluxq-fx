from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from forex.analysis.cache import HotCache
from forex.analysis.signal_engine import SignalEngine
from forex.analysis.signal_lifecycle import Signal, SignalState
from forex.backtest.engine import BacktestEngine
from forex.research.cost_model import FeeSchedule

T0 = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)


def _bar(i, o, h, l, c, symbol="EURUSD"):
    return {
        "symbol": symbol,
        "timeframe": 60,
        "open_time": T0 + timedelta(minutes=i),
        "close_time": T0 + timedelta(minutes=i + 1),
        "open": o, "high": h, "low": l, "close": c,
    }


def _sig(**kw):
    base = dict(
        signal_id="sig_bt_1", symbol="EURUSD", direction="BUY",
        state=SignalState.CONFIRMED, entry=1.1000, stop_loss=1.0990,
        take_profit=1.1030, confidence_score=70.0, explanation="test",
        strategy="order_block", timeframe="900",
    )
    base.update(kw)
    return Signal(**base)


class _ProbeEngine:
    def __init__(self, engine_ref, hot_tf=None):
        self.engine_ref = engine_ref
        self.hot_tf = hot_tf
        self.seen = []

    def evaluate(self, symbol, mode, closed_tf=None, skip_status=False):
        if self.hot_tf:
            bars = self.engine_ref._hot_cache.get(symbol, self.hot_tf)
            self.seen.append([b.get("high") for b in bars])
        return []


class BacktestLookaheadTests(SimpleTestCase):
    def test_entry_cannot_fill_without_price_touch(self):
        candles = [
            _bar(0, 1.1000, 1.1010, 1.0995, 1.1000),
            _bar(1, 1.1050, 1.1060, 1.1040, 1.1050),
            _bar(2, 1.1050, 1.1060, 1.1045, 1.1055),
        ]
        engine = BacktestEngine()
        engine._symbol = "EURUSD"
        engine._base_candles = candles
        trade = engine._simulate_trade(_sig(), idx=0, risk_per_trade=0.01,
                                       current_balance=10000.0)
        self.assertEqual(trade["outcome"], "unfilled")
        self.assertEqual(trade["order_status"], "UNFILLED")
        self.assertIsNone(trade["fill_price"])
        self.assertIsNone(trade["entry_time"])
        self.assertEqual(trade["pnl"], 0.0)

    def test_entry_time_is_fill_bar_never_signal_bar(self):
        candles = [
            _bar(0, 1.1000, 1.1010, 1.0995, 1.1000),
            _bar(1, 1.0990, 1.0995, 1.0975, 1.0985),  # touches 1.0980 limit intrabar
            _bar(2, 1.0985, 1.1030, 1.0980, 1.1020),
        ]
        engine = BacktestEngine()
        engine._symbol = "EURUSD"
        engine._base_candles = candles
        trade = engine._simulate_trade(
            _sig(entry=1.0980, stop_loss=1.0970, take_profit=1.1030),
            idx=0, risk_per_trade=0.01, current_balance=10000.0,
        )
        self.assertEqual(trade["order_status"], "FILLED")
        self.assertEqual(trade["fill_price"], 1.0980)
        self.assertEqual(trade["entry_time"], candles[1]["open_time"].isoformat())
        self.assertGreater(trade["entry_time"], candles[0]["open_time"].isoformat())
        self.assertEqual(trade["signal_id"], "sig_bt_1")
        self.assertTrue(trade["order_id"])
        self.assertTrue(trade["fill_id"])

    def test_higher_tf_uploaded_bars_are_revealed_causally(self):
        candles = [_bar(i, 100.0 + i * 0.01, 100.0 + i * 0.01,
                        100.0 + i * 0.01, 100.0 + i * 0.01, "AUDJPY")
                   for i in range(121)]
        h1 = [
            {"symbol": "AUDJPY", "timeframe": 3600,
             "open_time": T0, "open": 100.0, "high": 999.0, "low": 100.0,
             "close": 100.0, "volume": 1},
            {"symbol": "AUDJPY", "timeframe": 3600,
             "open_time": T0 + timedelta(hours=1), "open": 100.0,
             "high": 888.0, "low": 100.0, "close": 100.0, "volume": 1},
        ]
        engine = BacktestEngine()
        probe = _ProbeEngine(engine, hot_tf=3600)
        engine._signal_engine = probe
        engine._real_pipeline = False
        engine.run(candles, "AUDJPY", higher_tf_candles={3600: h1})
        # First evaluate happens at the first closed 1m bar: no H1 bar closed yet.
        self.assertEqual(probe.seen[0], [])
        # 999 is revealed once 01:00 closes; 888 only once 02:00 closes.
        first_999 = next(i for i, s in enumerate(probe.seen) if 999.0 in s)
        first_888 = next(i for i, s in enumerate(probe.seen) if 888.0 in s)
        self.assertGreaterEqual(first_999, 59)
        self.assertGreater(first_888, first_999)
        self.assertEqual(probe.seen[-1], [999.0, 888.0])

    def test_backtest_mode_skips_meta_gate_and_clickhouse_ict_features(self):
        eng = SignalEngine(cache=HotCache())
        eng._backtest_mode = True
        with mock.patch("forex.clickhouse.connection.get_clickhouse_client",
                        side_effect=AssertionError("backtest must not hit ClickHouse")):
            self.assertEqual(eng._ict_features_for("EURUSD", 900), {})
        with mock.patch("forex.research.meta_label.evaluate_live_meta_gate",
                        side_effect=AssertionError("meta gate must be skipped in replay")):
            sentinel = object()
            self.assertEqual(eng._apply_meta_gate([sentinel], "EURUSD", 900), [sentinel])

    def test_backtest_pipeline_lifecycle_cap_does_not_drop_signals(self):
        engine = BacktestEngine()
        engine._build_real_pipeline()
        self.assertGreaterEqual(engine._signal_engine._lifecycle._max_active, 1000)


class BacktestCostTests(SimpleTestCase):
    def test_costs_include_spread_slippage_commission_and_use_entry_spread(self):
        candles = [
            _bar(0, 1.1000, 1.1005, 1.0995, 1.1000),
            _bar(1, 1.1000, 1.1030, 1.0998, 1.1020),
        ]
        entry_ts = candles[1]["open_time"].timestamp()
        spreads = [
            {"timestamp": entry_ts, "spread_pips": 2.0, "samples": 1},
            {"timestamp": entry_ts + 300, "spread_pips": 9.0, "samples": 1},
        ]
        schedule = FeeSchedule(
            spread_pips=1.0, commission_per_side_usd=0.0,
            commission_per_lot_usd=10.0, slippage_pips=0.5, lot_units=100000.0,
        )
        engine = BacktestEngine()
        engine._symbol = "EURUSD"
        engine._base_candles = candles
        trade = engine._simulate_trade(
            _sig(), idx=0, risk_per_trade=0.01, current_balance=10000.0,
            fee_schedule=schedule, captured_spreads=spreads,
        )
        self.assertEqual(trade["order_status"], "FILLED")
        detail = trade["cost_detail"]
        self.assertEqual(detail["spread_source"], "captured_ticks")
        self.assertEqual(detail["captured_spread"]["spread_pips"], 2.0)
        self.assertAlmostEqual(detail["spread_usd"], 20.0)
        self.assertAlmostEqual(detail["slippage_usd"], 10.0)
        self.assertAlmostEqual(detail["commission_usd"], 20.0)
        self.assertAlmostEqual(detail["total_usd"], 50.0)
        self.assertAlmostEqual(trade["cost_usd"], 50.0)
        self.assertAlmostEqual(trade["gross_pnl"], trade["pnl"] + trade["cost_usd"], places=2)
        self.assertEqual(trade["spread_pips"], 2.0)

    def test_flat_commission_and_slippage_recorded_without_schedule(self):
        candles = [
            _bar(0, 1.1000, 1.1005, 1.0995, 1.1000),
            _bar(1, 1.1000, 1.1030, 1.0998, 1.1020),
        ]
        engine = BacktestEngine()
        engine._symbol = "EURUSD"
        engine._base_candles = candles
        trade = engine._simulate_trade(
            _sig(), idx=0, risk_per_trade=0.01, current_balance=10000.0,
            commission=5.0, slippage=0.001,
        )
        detail = trade["cost_detail"]
        self.assertAlmostEqual(detail["commission_usd"], 5.0)
        self.assertAlmostEqual(detail["slippage_usd"], 100.0)  # 0.001 * 100000 units
        self.assertAlmostEqual(trade["cost_usd"], 105.0)
        self.assertAlmostEqual(trade["gross_pnl"] - trade["cost_usd"], trade["pnl"], places=2)


class AutoTradeFillMatchingTests(TestCase):
    def setUp(self):
        from forex.trading.autotrade import AutoTradeConfig
        self.cfg = AutoTradeConfig(
            enabled=True, dry_run=False, poll_seconds=30,
            symbol_allowlist={"XAUUSD"}, max_open_positions=5,
            max_daily_loss_usd=1000.0, max_spread_pips=10.0, volume_units=0.10,
            default_sl_pips=20.0, default_tp_pips=20.0, quant_gate=False,
            min_quant_confidence=0.55, kill_switch=False, max_consecutive_losses=3,
        )
        self.signal = {
            "signal_id": "sig-live-1", "symbol": "XAUUSD", "side": "BUY",
            "strategy": "order_block", "price": 2600.0, "spread_pips": 0.5,
            "signal_bar_time": "2026-12-21T00:00:00+00:00",
            "emitted_time": "2026-12-21T00:00:01+00:00",
        }

    def test_live_fill_links_signal_order_and_fill(self):
        from forex.trading import autotrade
        from forex.models import AutoTradeDecision, TradeFill
        execution = {
            "status": "success", "position_id": 555, "order_id": 900,
            "deal_id": 901, "fill_price": 2600.5, "filled_volume": 10,
            "commission": -1.25, "execution_timestamp": 1700000000000,
        }
        with mock.patch.object(autotrade, "_execute_live", return_value=execution):
            res = autotrade.process_signal(self.signal, self.cfg)
        self.assertEqual(res["status"], "EXECUTED")
        decision = AutoTradeDecision.objects.get(pk=res["id"])
        self.assertEqual(decision.signal_id, "sig-live-1")
        fill = TradeFill.objects.get(decision=decision)
        self.assertEqual(fill.fill_price, 2600.5)
        self.assertEqual(fill.filled_volume, 10.0)
        self.assertEqual(fill.fee, -1.25)
        self.assertEqual(fill.broker_order_id, "900")
        self.assertAlmostEqual(fill.slippage, 0.5)
        self.assertEqual(fill.payload["signal_id"], "sig-live-1")
        self.assertEqual(fill.payload["order_id"], "900")
        # Duplicate signal id is rejected.
        res2 = autotrade.process_signal(self.signal, self.cfg)
        self.assertEqual(res2["status"], "SKIPPED")
        self.assertEqual(res2["reason"], "duplicate_signal")

    def test_dry_run_records_reconciled_fill_without_execution(self):
        from forex.trading import autotrade
        from forex.models import TradeFill
        self.cfg.dry_run = True
        res = autotrade.process_signal(self.signal, self.cfg)
        self.assertEqual(res["status"], "DRY_RUN")
        fill = TradeFill.objects.get(decision_id=res["id"])
        self.assertEqual(fill.status, TradeFill.STATUS_RECONCILED)
        self.assertEqual(fill.fill_price, 2600.0)
        self.assertTrue(fill.payload["dry_run"])


class ReconcileAndJournalTests(TestCase):
    def _make_decision_and_fill(self):
        from forex.models import AutoTradeDecision, TradeFill
        decision = AutoTradeDecision.objects.create(
            symbol="XAUUSD", side="BUY", strategy="order_block",
            signal_id="sig-rec-1", status=AutoTradeDecision.STATUS_EXECUTED,
            reason="order_sent", volume=0.10, price=2600.0,
            payload={"entry": 2600.0, "stop_loss": 2590.0, "take_profit": 2615.0,
                     "execution": {"status": "success", "price": 2600.0, "position_id": 555}},
        )
        fill = TradeFill.objects.create(
            decision=decision, symbol="XAUUSD", side="BUY",
            status=TradeFill.STATUS_PENDING, requested_volume=0.10,
            filled_volume=0.10, requested_price=2600.0, fill_price=2600.0,
            broker_order_id="555",
            payload={"execution": {"status": "success", "price": 2600.0, "position_id": 555}},
        )
        return decision, fill

    def test_reconcile_matches_opening_deal_not_closing_deal(self):
        from forex.models import TradeFill
        decision, fill = self._make_decision_and_fill()
        ts = 1766275200000
        broker = {
            "status": "success",
            "positions": [],
            "deals": [
                {"deal_id": 1, "order_id": 9, "position_id": 555, "volume": 10,
                 "filled_volume": 10, "side": "BUY", "execution_price": 2600.5,
                 "commission": -1.5, "gross_profit": None, "is_close": False,
                 "execution_timestamp": ts, "create_timestamp": ts},
                {"deal_id": 2, "order_id": 10, "position_id": 555, "volume": 10,
                 "filled_volume": 10, "side": "SELL", "execution_price": 2612.0,
                 "commission": -1.5, "gross_profit": 115.0, "is_close": True,
                 "execution_timestamp": ts + 3600000, "create_timestamp": ts + 3600000},
            ],
            "pages": 1, "truncated": False, "message": "ok",
        }
        with mock.patch("forex.ctrader.reconcile.reconcile_account", return_value=broker):
            call_command("reconcile_fills", broker="ctrader", deals_days=1, verbosity=0)
        fill.refresh_from_db()
        decision.refresh_from_db()
        self.assertEqual(fill.status, TradeFill.STATUS_RECONCILED)
        self.assertEqual(fill.fill_price, 2600.5)
        self.assertEqual(fill.fee, -1.5)
        self.assertEqual(fill.payload["opening_deal"]["deal_id"], 1)
        self.assertEqual(fill.payload["closing_deals"][0]["deal_id"], 2)
        self.assertAlmostEqual(decision.payload["gross_pnl"], 115.0)
        self.assertAlmostEqual(decision.payload["commission"], -3.0)
        self.assertAlmostEqual(decision.payload["pnl"], 112.0)
        self.assertEqual(decision.payload["exit_price"], 2612.0)
        self.assertEqual(decision.payload["outcome"], "win")

    def test_journal_api_exposes_matched_signal_order_fill(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from forex.models import BacktestResult
        self._make_decision_and_fill()
        BacktestResult.objects.create(
            symbol="EURUSD", initial_balance=10000, final_balance=10100,
            total_pnl=100, overall_win_rate=100, best_strategy="order_block",
            per_strategy=[], trades=[{
                "signal_id": "sig-bt-1", "order_id": "BT-sig-bt-1",
                "fill_id": "FILL-sig-bt-1", "order_status": "FILLED",
                "strategy": "order_block", "direction": "BUY", "entry": 1.1,
                "requested_price": 1.1, "fill_price": 1.1, "filled_volume": 1000,
                "exit": 1.11, "exit_time": "2026-12-21T01:00:00+00:00",
                "entry_time": "2026-12-21T00:05:00+00:00", "outcome": "win",
                "pnl": 10.0, "gross_pnl": 12.0, "cost_usd": 2.0,
                "stop_loss": 1.095, "take_profit": 1.11,
            }],
        )
        user = get_user_model().objects.create_user(username="juser", password="x")
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.get("/api/backtest/journal/?limit=50")
        self.assertEqual(resp.status_code, 200)
        rows = resp.json()["trades"]
        live = [r for r in rows if r["source"] == "live"]
        self.assertTrue(live)
        self.assertEqual(live[0]["signal_id"], "sig-rec-1")
        self.assertEqual(live[0]["order_id"], "555")
        self.assertEqual(live[0]["fill_price"], 2600.0)
        self.assertTrue(live[0]["matched"])
        bt = [r for r in rows if r["source"] == "backtest"]
        self.assertTrue(bt[0]["matched"])
        self.assertEqual(bt[0]["fill_price"], 1.1)

    def test_execution_event_details_extracted(self):
        from forex.ctrader.execution_engine import _extract_execution_details
        event = SimpleNamespace(
            position=SimpleNamespace(positionId=7, tradeData=SimpleNamespace(volume=100)),
            deal=SimpleNamespace(
                dealId=11, orderId=22, executionPrice=1.2345, filledVolume=100,
                commission=-150, executionTimestamp=1700000000000,
            ),
            order=SimpleNamespace(orderId=22),
        )
        d = _extract_execution_details(event)
        self.assertEqual(d["position_id"], 7)
        self.assertEqual(d["deal_id"], 11)
        self.assertEqual(d["order_id"], 22)
        self.assertEqual(d["fill_price"], 1.2345)
        self.assertEqual(d["filled_volume"], 100)
        self.assertEqual(d["commission"], -1.5)
        self.assertEqual(d["execution_timestamp"], 1700000000000)


class LatestFeatureRowTests(SimpleTestCase):
    def test_latest_feature_row_uses_newest_closed_bar(self):
        from forex.research.meta_label import latest_feature_row
        candles = []
        price = 100.0
        for i in range(40):
            price *= 1.001
            candles.append(_bar(i, price * 0.999, price * 1.002, price * 0.998, price))
        row = latest_feature_row(candles)
        self.assertIsNotNone(row)
        expected = candles[-1]["close"] / candles[-2]["close"] - 1.0
        self.assertAlmostEqual(row["ret_1"], expected, places=6)


class MetaLabelReportTests(SimpleTestCase):
    def test_meta_label_report_uses_real_signal_trades_and_costs(self):
        import pandas as pd
        from django.core.management import call_command
        from forex.management.commands.run_quant_promotion_check import Command

        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        raw = []
        candles = []
        price = 100.0
        for i in range(700):
            t = t0 + timedelta(minutes=5 * i)
            price += 0.02 * ((i % 7) - 3)
            o, h, l, c = price - 0.01, price + 0.05, price - 0.05, price
            raw.append({"time": int(t.timestamp()), "open": o, "high": h, "low": l, "close": c, "volume": 100 + i})
            candles.append({"open_time": t, "open": o, "high": h, "low": l, "close": c})

        trades = []
        for k in range(220):
            sig = candles[40 + k]
            exit_bar = candles[min(45 + k, len(candles) - 1)]
            pnl = 50.0 if k % 2 == 0 else -60.0
            trades.append({
                "order_status": "FILLED", "outcome": "win" if pnl > 0 else "loss",
                "signal_bar_open_time": sig["open_time"].isoformat(),
                "signal_bar_time": (sig["open_time"] + timedelta(minutes=5)).isoformat(),
                "exit_time": exit_bar["open_time"].isoformat(),
                "requested_price": 100.0, "entry": 100.0,
                "initial_stop_loss": 99.0, "stop_loss": 99.0, "take_profit": 102.0,
                "risk_usd": 100.0, "cost_usd": 5.0, "pnl": pnl,
                "strategy": "order_block",
            })
        result = SimpleNamespace(trades=trades)
        fake_engine = mock.MagicMock()
        fake_engine.run.return_value = result
        with mock.patch("forex.backtest.engine.BacktestEngine", return_value=fake_engine), \
                mock.patch("forex.backtest.views._captured_spreads_for", return_value=[]):
            report = Command()._meta_label_report(raw, {"symbol": "EURUSD", "timeframe": "300"})

        self.assertEqual(report["status"], "ok", report)
        self.assertEqual(report["rows"], 220)
        self.assertEqual(report["feature_cols"], ["ret_1", "mom_5", "mom_20", "vol_10", "vol_30", "atr_14", "range", "vol_change"])
        self.assertTrue(report["folds"])
        self.assertGreater(report["aggregate"]["sample_size"], 0)
        self.assertIsNotNone(report["model"])
        self.assertTrue(report["model"]["coef"])
        # Cost per trade is 5 on 100 risk = 0.05R; realised R is +0.5 / -0.6.
        self.assertAlmostEqual(report["aggregate"]["gated_trades"] / max(1, report["aggregate"]["sample_size"]), report["aggregate"]["trade_coverage_ratio"])
        self.assertEqual(report["cost_source"], "fee_schedule")

    def test_purged_eval_uses_realised_r_column_for_gating_stats(self):
        import pandas as pd
        from forex.research.meta_label import purged_walk_forward_eval

        rows = []
        for i in range(400):
            rows.append({
                "f1": float(i % 5), "f2": float((i * 3) % 7),
                "y_meta": 1.0 if i % 2 == 0 else 0.0,
                "win_r": 10.0, "loss_r": 1.0, "cost_r": 0.0,
                "realized_r": 0.5,
                "exit_bar_idx": i + 1,
            })
        metrics, oof = purged_walk_forward_eval(
            pd.DataFrame(rows), feature_cols=["f1", "f2"],
            realized_r_col="realized_r", n_splits=2,
            train_min_rows=200, embargo_bars=2, prob_threshold=0.0, min_edge_r=-1e9,
        )
        self.assertTrue(metrics)
        self.assertTrue((oof["realized_r"] == 0.5).all())
        self.assertTrue(all(m.net_expectancy_r == 0.5 for m in metrics))


class ConceptStrategyDispatchTests(SimpleTestCase):
    def test_concept_strategies_skip_ict_record_adapter(self):
        from forex.analysis.signal_engine import SignalEngine
        parent = SignalEngine(cache=HotCache())
        fake = mock.MagicMock()
        fake._primed_for = "XAUUSD"
        fake._evaluate_ict_strategy.side_effect = AssertionError("concept must not use ict adapter")
        parent._evaluate_report_strategy = lambda symbol, mode: [f"report:{mode}"]

        out = parent._evaluate_mode_signals(fake, "supply_demand", "XAUUSD")
        self.assertEqual(out, ["report:supply_demand"])
        fake._evaluate_ict_strategy.assert_not_called()

        fake._evaluate_ict_strategy.reset_mock()
        fake._evaluate_ict_strategy.side_effect = None
        fake._evaluate_ict_strategy.return_value = ["ict"]
        out2 = parent._evaluate_mode_signals(fake, "ict_ote", "XAUUSD")
        self.assertEqual(out2, ["ict"])
        fake._evaluate_ict_strategy.assert_called_once_with("XAUUSD", "ict_ote")


class PromotionDataQualityTests(SimpleTestCase):
    def test_run_once_accepts_provider_epoch_time_rows(self):
        from forex.management.commands import run_quant_promotion_check as mod
        import pandas as pd

        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        raw = []
        price = 100.0
        for i in range(260):
            price *= 1.0 + (0.001 if i % 3 == 0 else (-0.0007 if i % 3 == 1 else 0.0002))
            raw.append({
                "time": int((t0 + timedelta(minutes=5 * i)).timestamp()),
                "open": price * 0.999, "high": price * 1.002,
                "low": price * 0.998, "close": price, "volume": 50 + (i % 7),
            })
        opts = {
            "symbol": "EURUSD", "timeframe": "300", "limit": 260,
            "train_size": 100, "test_size": 50, "embargo": 2,
            "model_type": "ridge", "out": "", "no_save": True,
            "loop": False, "interval_seconds": 3600,
        }
        with mock.patch.object(mod, "_candles", return_value=raw), \
                mock.patch.object(mod.Command, "_meta_label_report", return_value={"status": "not_run"}):
            payload = mod.Command()._run_once(opts)
        self.assertFalse(payload["data_quality"]["suspect_artifact"], payload["data_quality"].get("qa"))
        self.assertNotIn("suspect_data_artifact", (payload.get("decision") or {}).get("reasons") or [])
        self.assertGreater((payload.get("overall") or {}).get("n", 0), 0)


class GapFilledResearchFilterTests(SimpleTestCase):
    def test_quant_candles_exclude_gap_filled_bars(self):
        from types import SimpleNamespace
        from forex.clickhouse.schema import get_candles_from_ch

        client = mock.MagicMock()
        client.query.return_value = SimpleNamespace(result_set=[])
        get_candles_from_ch(client, "XAUUSD", 60, 100, skip_gap_filled=True)
        self.assertIn("gap_filled = 0", client.query.call_args[0][0])
        get_candles_from_ch(client, "XAUUSD", 300, 100, skip_gap_filled=True)
        self.assertIn("gap_filled = 0", client.query.call_args[0][0])
        get_candles_from_ch(client, "XAUUSD", 300, 100)
        self.assertNotIn("gap_filled = 0", client.query.call_args[0][0])
