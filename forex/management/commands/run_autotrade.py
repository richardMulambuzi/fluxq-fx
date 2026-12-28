from __future__ import annotations

import time

from django.core.management.base import BaseCommand

from forex.trading.autotrade import AutoTradeConfig, run_once


class Command(BaseCommand):
    help = "Evaluate latest FluxQ signals with guarded auto-trade rules (dry-run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")
        parser.add_argument("--limit", type=int, default=20)

    def handle(self, *args, **options):
        cfg = AutoTradeConfig.from_env()
        self.stdout.write(
            f"autotrade enabled={cfg.enabled} dry_run={cfg.dry_run} allowlist={sorted(cfg.symbol_allowlist) or ['<none>']} "
            f"max_open_positions={cfg.max_open_positions} max_daily_loss_usd={cfg.max_daily_loss_usd} volume_units={cfg.volume_units}"
        )
        while True:
            results = run_once(limit=options["limit"], config=cfg)
            counts = {}
            for r in results:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            self.stdout.write(f"evaluated={len(results)} counts={counts}")
            if not options["loop"]:
                break
            time.sleep(cfg.poll_seconds)
