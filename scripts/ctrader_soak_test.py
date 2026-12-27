import argparse
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for line in (ROOT / ".env").read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    os.environ.setdefault(k, v.strip().strip('"').strip("'"))

from twisted.internet import reactor
from ctrader_open_api import Protobuf
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAPayloadType
from forex.pepperstone.client import PepperstoneSession, get_credentials, price_scale


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=15)
    parser.add_argument("--symbols", default="EURUSD,XAUUSD")
    args = parser.parse_args()
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    creds = get_credentials()
    counts = {"spots": 0, "errors": 0}
    started = {}

    def on_ready(symbols_map):
        ids = [sid for sid, _digits in symbols_map.values()]
        print(f"ready symbols={len(symbols_map)} ids={len(ids)}")
        session.subscribe_spots(ids)
        started["t"] = time.time()

    def on_message(client, message):
        if message.payloadType == ProtoOAPayloadType.PROTO_OA_SPOT_EVENT:
            counts["spots"] += 1
            payload = Protobuf.extract(message)
            if counts["spots"] <= 3:
                name_digits = session.symbols_by_id.get(payload.symbolId)
                if name_digits:
                    name, digits = name_digits
                    bid = payload.bid / price_scale(name, digits, payload.bid) if payload.HasField("bid") else None
                    ask = payload.ask / price_scale(name, digits, payload.ask) if payload.HasField("ask") else None
                    print(f"tick symbol={name} bid={bid} ask={ask}")
        elif message.payloadType == ProtoOAPayloadType.PROTO_OA_ERROR_RES:
            counts["errors"] += 1

    def on_error(message):
        counts["errors"] += 1
        print(f"error={message}")

    def tick():
        if "t" not in started:
            reactor.callLater(1, tick)
            return
        if time.time() - started["t"] >= args.seconds:
            print(f"done spots={counts['spots']} errors={counts['errors']}")
            try:
                session.stop()
            finally:
                if reactor.running:
                    reactor.stop()
            return
        reactor.callLater(1, tick)

    session = PepperstoneSession(creds, symbols=symbols, on_ready=on_ready, on_message=on_message, on_error=on_error)
    session.start()
    reactor.callLater(1, tick)
    reactor.callLater(args.seconds + 30, lambda: (print("timeout"), session.stop(), reactor.running and reactor.stop()))
    reactor.run()


if __name__ == "__main__":
    main()
