"""
backtest — run the backtest engine on a local CSV file (no server, no cTrader).

Usage:
    python manage.py backtest --csv historical-data/AUDJPY/AUDJPYm15.csv \
        --symbol AUDJPY --timeframe 900 --bars 5000

Options:
    --csv PATH        CSV file (required)
    --symbol SYM      Symbol (required)
    --timeframe SEC   Seconds per base bar (default 60)
    --bars N          Limit to first N bars (default: all)
    --strategies A,B  Comma-separated strategy keys (default: all registered)
    --balance N       Initial balance (default 10000)
    --risk N          Risk per trade fraction (default 0.01)
    --funnel-only     Replay signals but skip trade simulation (fast gate tuning)
"""
from __future__ import annotations

import io

from django.core.management.base import BaseCommand, CommandError

from forex.backtest.engine import BacktestEngine
from forex.backtest.parser import parse_tf_csv
from forex.analysis.signal_engine import reset_funnel, log_funnel


class Command(BaseCommand):
    help = "Run a backtest on a local CSV file."

    def add_arguments(self, parser):
        parser.add_argument("--csv", required=True)
        parser.add_argument("--symbol", required=True)
        parser.add_argument("--timeframe", type=int, default=60)
        parser.add_argument("--bars", type=int, default=0)
        parser.add_argument("--strategies", default="")
        parser.add_argument("--balance", type=float, default=10000.0)
        parser.add_argument("--risk", type=float, default=0.01)
        parser.add_argument(
            "--funnel-only", action="store_true",
            help="Replay signals and print the funnel, but skip trade simulation.",
        )
        parser.add_argument(
            "--fast", action="store_true",
            help="Skip per-candle intelligence engines (~40%% faster; SNR-only).",
        )
        parser.add_argument(
            "--all-engines", action="store_true",
            help="Replay all 48 engine classes + 23 strategies + 30 concept engines with causal no-level/no-fill reporting.",
        )
        parser.add_argument(
            "--report", default="",
            help="Optional JSON report output path.",
        )

    def handle(self, *args, **options):
        try:
            with open(options["csv"], encoding="utf-8") as fh:
                text = "\n".join(fh.readlines()[: options["bars"] or None])
        except OSError as exc:
            raise CommandError(f"cannot read CSV: {exc}") from exc

        candles = parse_tf_csv(
            io.StringIO(text), symbol=options["symbol"], timeframe=options["timeframe"]
        )
        if not candles:
            raise CommandError("no valid rows parsed from CSV")

        strategies = (
            [s.strip() for s in options["strategies"].split(",") if s.strip()]
            or None
        )
        reset_funnel()
        funnel_only = options.get("funnel_only", False)
        result = BacktestEngine(fast=options.get("fast", False), all_engines=options.get("all_engines", False)).run(
            candles,
            options["symbol"],
            strategies=strategies,
            initial_balance=options["balance"],
            risk_per_trade=options["risk"],
            base_timeframe=options["timeframe"],
            funnel_only=funnel_only,
            all_engines=options.get("all_engines", False),
        )

        if funnel_only:
            self.stdout.write(
                f"[backtest] {options['symbol']} {options['timeframe']}s "
                f"x{len(candles)} bars: funnel-only (trade simulation skipped)"
            )
            return

        if options.get("report"):
            import json
            from pathlib import Path
            Path(options["report"]).write_text(json.dumps(result.to_dict(), indent=2, default=str))
            self.stdout.write(f"[backtest] report -> {options['report']}")

        self.stdout.write(
            f"[backtest] {options['symbol']} {options['timeframe']}s "
            f"x{len(candles)} bars: trades={len(result.trades)} "
            f"best={result.best_strategy} pnl={result.total_pnl:.2f} "
            f"win_rate={result.overall_win_rate:.1f}%"
        )
        for s in result.per_strategy:
            self.stdout.write(
                f"  {s.strategy:<20} trades={s.total_trades:<4} "
                f"win_rate={s.win_rate:.1f}%  pnl={s.total_pnl:.2f}  "
                f"gate70={'PASS' if s.passes_70_gate else 'fail'}"
            )
        if options.get("all_engines"):
            statuses = {}
            for row in result.engine_results:
                statuses[row.get("status")] = statuses.get(row.get("status"), 0) + 1
            self.stdout.write(f"[all-engines] engines={len(result.engine_results)} statuses={statuses}")
            for row in result.engine_results:
                self.stdout.write(
                    f"  {row['engine_class']:<28} {row['status']:<20} signals={row['signals']:<3} fills={row['fills']:<3} no_levels={row['no_levels']:<3} reason={row.get('reason','')}"
                )