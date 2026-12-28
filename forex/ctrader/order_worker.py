from __future__ import annotations

import json
import logging
import sys

from forex.ctrader.execution_engine import TradeExecutor


def main() -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    try:
        if len(sys.argv) == 2 and sys.argv[1].startswith("{"):
            payload = json.loads(sys.argv[1])
            result = TradeExecutor(timeout=float(payload.get("timeout", 15))).execute_order(
                payload.get("symbol"), payload.get("side"), payload.get("volume"),
                current_spread_pips=float(payload.get("current_spread_pips") or 0.0),
                order_type=str(payload.get("order_type") or "MARKET"),
                limit_price=payload.get("limit_price"),
                stop_price=payload.get("stop_price"),
                stop_loss=payload.get("stop_loss"),
                take_profit=payload.get("take_profit"),
            )
        else:
            symbol, side, volume, timeout = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
            spread = float(sys.argv[5]) if len(sys.argv) > 5 else 0.0
            result = TradeExecutor(timeout=timeout).execute_order(symbol, side, volume, current_spread_pips=spread)
    except Exception as exc:  # noqa: BLE001
        result = {"status": "error", "message": f"Execution worker failed: {type(exc).__name__}"}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
