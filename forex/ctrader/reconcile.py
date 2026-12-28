from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from ctrader_open_api.protobuf import Protobuf
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAApplicationAuthReq,
    ProtoOAAccountAuthReq,
    ProtoOAReconcileReq,
    ProtoOADealListReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAPayloadType

from forex.ctrader.client import build_client, get_credentials, limited_send

logger = logging.getLogger("forex.ctrader.reconcile")


def _deal_dict(deal) -> dict:
    close = getattr(deal, "closePositionDetail", None)
    gross_profit = None
    if close is not None:
        try:
            gross_profit = float(getattr(close, "grossProfit", 0.0) or 0.0) / 100.0
        except (TypeError, ValueError):
            gross_profit = None
    return {
        "deal_id": int(getattr(deal, "dealId", 0) or 0),
        "order_id": int(getattr(deal, "orderId", 0) or 0),
        "position_id": int(getattr(deal, "positionId", 0) or 0),
        "symbol_id": int(getattr(deal, "symbolId", 0) or 0),
        "volume": int(getattr(deal, "volume", 0) or 0),
        "filled_volume": int(getattr(deal, "filledVolume", 0) or 0),
        "side": "BUY" if int(getattr(deal, "tradeSide", 0) or 0) == 1 else "SELL",
        "execution_price": float(getattr(deal, "executionPrice", 0.0) or 0.0),
        "execution_timestamp": int(getattr(deal, "executionTimestamp", 0) or 0),
        "create_timestamp": int(getattr(deal, "createTimestamp", 0) or 0),
        "commission": round(float(getattr(deal, "commission", 0) or 0) / 100.0, 8),
        "gross_profit": gross_profit,
        "is_close": close is not None,
        "status": str(getattr(deal, "dealStatus", "")),
    }


def _position_dict(pos) -> dict:
    td = getattr(pos, "tradeData", None)
    return {
        "position_id": int(getattr(pos, "positionId", 0) or 0),
        "symbol_id": int(getattr(td, "symbolId", 0) or 0) if td else None,
        "volume": int(getattr(td, "volume", 0) or 0) if td else 0,
        "side": "BUY" if int(getattr(td, "tradeSide", 0) or 0) == 1 else "SELL",
        "price": float(getattr(pos, "price", 0.0) or 0.0),
        "status": "OPEN",
    }


def _run_session(
    include_positions: bool,
    from_timestamp_ms: Optional[int],
    to_timestamp_ms: Optional[int],
    timeout: float = 20.0,
    max_rows: int = 500,
    max_pages: int = 500,
) -> dict:
    done = threading.Event()
    result = {
        "status": "error",
        "positions": [],
        "deals": [],
        "message": "",
        "pages": 0,
        "truncated": False,
    }
    if from_timestamp_ms is not None and to_timestamp_ms is None:
        to_timestamp_ms = int(time.time() * 1000)

    def worker() -> None:
        from twisted.internet import reactor

        state = {"seen": set(), "deals": [], "pages": 0, "from": from_timestamp_ms, "to": to_timestamp_ms}

        def finish(client=None):
            if client is not None:
                try:
                    client.stopService()
                except Exception:
                    pass
            try:
                if reactor.running:
                    reactor.stop()
            except Exception:
                pass
            done.set()

        def fail(client, message: str):
            result["message"] = message
            finish(client)

        try:
            creds = get_credentials()
            client = build_client()

            def send(c, request):
                try:
                    deferred = limited_send(c, request)
                    if deferred is not None and hasattr(deferred, "addErrback"):
                        deferred.addErrback(lambda failure: fail(c, str(failure.getErrorMessage())))
                except Exception as exc:  # noqa: BLE001
                    fail(c, str(exc))

            def send_deals(c):
                req = ProtoOADealListReq(
                    ctidTraderAccountId=int(creds["account_id"]),
                    fromTimestamp=int(state["from"]),
                    toTimestamp=int(state["to"]),
                )
                if max_rows:
                    req.maxRows = int(max_rows)
                send(c, req)

            def start_deals(c):
                if state["from"] is not None and state["to"] is not None:
                    reactor.callLater(0.25, lambda: send_deals(c))
                else:
                    result.update({"status": "success", "message": "ok", "positions": result["positions"]})
                    finish(c)

            def on_connected(c):
                send(c, ProtoOAApplicationAuthReq(clientId=creds["client_id"], clientSecret=creds["client_secret"]))

            def on_disconnected(c, reason):
                if not done.is_set():
                    result["message"] = result["message"] or "disconnected"
                    finish(c)

            def on_message(c, message):
                try:
                    p = message.payloadType
                    if p == ProtoOAPayloadType.PROTO_OA_APPLICATION_AUTH_RES:
                        send(c, ProtoOAAccountAuthReq(ctidTraderAccountId=int(creds["account_id"]), accessToken=creds["access_token"]))
                        return
                    if p == ProtoOAPayloadType.PROTO_OA_ACCOUNT_AUTH_RES:
                        if include_positions:
                            send(c, ProtoOAReconcileReq(ctidTraderAccountId=int(creds["account_id"])))
                        else:
                            start_deals(c)
                        return
                    if p == ProtoOAPayloadType.PROTO_OA_RECONCILE_RES:
                        payload = Protobuf.extract(message)
                        result["positions"] = [
                            _position_dict(pos) for pos in (getattr(payload, "position", []) or [])
                        ]
                        start_deals(c)
                        return
                    if p == ProtoOAPayloadType.PROTO_OA_DEAL_LIST_RES:
                        payload = Protobuf.extract(message)
                        page = [_deal_dict(d) for d in (getattr(payload, "deal", []) or [])]
                        state["pages"] += 1
                        new_deals = 0
                        last_ts = int(state["from"] or 0)
                        for deal in page:
                            deal_id = deal["deal_id"]
                            ts = max(deal["execution_timestamp"], deal["create_timestamp"], last_ts)
                            last_ts = max(last_ts, ts)
                            if deal_id and deal_id not in state["seen"]:
                                state["seen"].add(deal_id)
                                state["deals"].append(deal)
                                new_deals += 1
                        has_more = bool(getattr(payload, "hasMore", False))
                        if has_more and page and state["pages"] < max_pages:
                            if last_ts > int(state["from"] or 0):
                                next_from = last_ts
                            else:
                                next_from = int(state["from"] or 0) + 1
                            if state["to"] is not None and next_from > int(state["to"]):
                                result["truncated"] = True
                            else:
                                state["from"] = next_from
                                reactor.callLater(0.25, lambda: send_deals(c))
                                return
                        elif has_more:
                            result["truncated"] = True
                        result.update({
                            "status": "success",
                            "message": "ok",
                            "deals": state["deals"],
                            "pages": state["pages"],
                        })
                        finish(c)
                        return
                    if p == ProtoOAPayloadType.PROTO_OA_ERROR_RES:
                        err = Protobuf.extract(message)
                        fail(c, f"{getattr(err, 'errorCode', 'error')} {getattr(err, 'description', '')}".strip())
                        return
                except Exception as exc:  # noqa: BLE001
                    fail(c, str(exc))

            client.setConnectedCallback(on_connected)
            client.setDisconnectedCallback(on_disconnected)
            client.setMessageReceivedCallback(on_message)
            client.startService()
            reactor.callLater(timeout, lambda: None if done.is_set() else fail(client, result["message"] or "timeout"))
            reactor.run(installSignalHandlers=0)
        except Exception as exc:  # noqa: BLE001
            result["message"] = str(exc)
            done.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    done.wait(timeout + 5)
    if not done.is_set():
        result["message"] = result["message"] or "timeout"
    return result


def reconcile_positions(timeout: float = 20.0) -> dict:
    res = _run_session(True, None, None, timeout=timeout, max_rows=0, max_pages=1)
    return {"status": res["status"], "positions": res.get("positions") or [], "message": res["message"]}


def fetch_deals(
    from_timestamp_ms: int,
    to_timestamp_ms: int,
    timeout: float = 20.0,
    max_rows: int = 500,
    max_pages: int = 500,
) -> dict:
    res = _run_session(False, from_timestamp_ms, to_timestamp_ms, timeout=timeout, max_rows=max_rows, max_pages=max_pages)
    return {
        "status": res["status"],
        "deals": res.get("deals") or [],
        "message": res["message"],
        "pages": res.get("pages", 0),
        "truncated": res.get("truncated", False),
    }


def reconcile_account(
    from_timestamp_ms: int = None,
    to_timestamp_ms: int = None,
    timeout: float = 25.0,
    max_rows: int = 500,
    max_pages: int = 500,
) -> dict:
    res = _run_session(True, from_timestamp_ms, to_timestamp_ms, timeout=timeout, max_rows=max_rows, max_pages=max_pages)
    return {
        "status": res["status"],
        "positions": res.get("positions") or [],
        "deals": res.get("deals") or [],
        "message": res["message"],
        "pages": res.get("pages", 0),
        "truncated": res.get("truncated", False),
    }
