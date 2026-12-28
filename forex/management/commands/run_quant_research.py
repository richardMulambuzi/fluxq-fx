from django.core.management.base import BaseCommand

from forex.clickhouse.connection import get_clickhouse_client
from forex.clickhouse.schema import get_candles_from_ch
from forex.common import normalize_symbol
from forex.research.quant import build_features, latest_signal_score, walk_forward


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--symbol", default="EURUSD")
        parser.add_argument("--timeframe", type=int, default=300)
        parser.add_argument("--limit", type=int, default=2000)
        parser.add_argument("--train-size", type=int, default=300)
        parser.add_argument("--test-size", type=int, default=50)

    def handle(self, *args, **options):
        symbol = normalize_symbol(options["symbol"])
        tf = options["timeframe"]
        limit = options["limit"]
        client = get_clickhouse_client()
        if not client:
            self.stdout.write("clickhouse unavailable")
            return
        raw = get_candles_from_ch(client, symbol, tf, limit)
        candles = [{"time": int(c["open_time"].timestamp()), "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"], "volume": c.get("volume_ticks", 0)} for c in raw]
        df = build_features(candles)
        score = latest_signal_score(df)
        report = walk_forward(df, train_size=options["train_size"], test_size=options["test_size"])
        self.stdout.write(f"symbol={symbol} tf={tf} candles={len(candles)} rows={len(df)}")
        self.stdout.write(f"score={score}")
        self.stdout.write(f"walkforward_overall={report.get('overall')}")
