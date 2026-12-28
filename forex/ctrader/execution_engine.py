"""
cTrader / cTrader order execution — non-blocking.

``TradeExecutor.execute_order`` runs a cTrader client inside a NEW background
thread with its own Twisted reactor instance, so Django request threads are
never blocked and the reactor is never run in the request thread.

Pattern (verified against Twisted 24.3.0 internals):

* The reactor is imported and run inside the worker thread
  (``reactor.run(installSignalHandlers=False)``); ``startRunning`` registers
  the worker thread as the IO thread, and ``callLater`` performs no thread-ID
  check in this Twisted version, so the pattern is safe.
* ``reactor.stop()`` is called from reactor callbacks once the execution event
  arrives, an error occurs, or the timeout fires.
* The calling thread waits on a ``threading.Event`` (memory barrier) for at
  most ``timeout + grace`` seconds and never blocks longer than that.

IMPORTANT — one-shot reactor: Twisted's global reactor can only be run once
per process (``ReactorNotRestartable`` afterwards). After the first order in
a process, later ``execute_order`` calls run in a fresh worker subprocess
(``forex.ctrader.order_worker``) so a long-running server process can
continue executing without reactor restarts.

Volume convention: cTrader volumes are integers in 0.01-lot units
(1 == 0.01 lots). ``execute_order`` accepts int-like values only.
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

from ctrader_open_api.protobuf import Protobuf
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAExecutionEvent,
    ProtoOANewOrderReq,
    ProtoOAOrderErrorEvent,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAExecutionType,
    ProtoOAOrderType,
    ProtoOAPayloadType,
    ProtoOATradeSide,
)

from forex.ctrader.client import CtraderSession, get_credentials

logger = logging.getLogger("forex.ctrader.execution")

DEFAULT_EXECUTION_TIMEOUT_SECONDS = 10.0
_REACTOR_SHUTDOWN_GRACE_SECONDS = 5.0

_ONE_SHOT_REACTOR_MESSAGE = (
    "The Twisted reactor is a one-shot resource per process: a previous "
    "execute_order() call already ran and stopped it. Restart the worker "
    "process (or run each order in a subprocess) before executing again."
)


def _extract_execution_details(event: object) -> dict:
    """Pull fill price/volume/ids/commission from a ProtoOAExecutionEvent."""
    details: dict = {}
    position = getattr(event, "position", None)
    if position is not None:
        pid = int(getattr(position, "positionId", 0) or 0)
        if pid:
            details["position_id"] = pid
        td = getattr(position, "tradeData", None)
        if td is not None:
            vol = int(getattr(td, "volume", 0) or 0)
            if vol:
                details.setdefault("volume", vol)
    deal = getattr(event, "deal", None)
    if deal is not None:
        did = int(getattr(deal, "dealId", 0) or 0)
        if did:
            details["deal_id"] = did
        oid = int(getattr(deal, "orderId", 0) or 0)
        if oid:
            details["order_id"] = oid
        price = float(getattr(deal, "executionPrice", 0.0) or 0.0)
        if price > 0:
            details["fill_price"] = price
            details["price"] = price
        fv = int(
            getattr(deal, "filledVolume", 0)
            or getattr(deal, "volume", 0)
            or 0
        )
        if fv:
            details["filled_volume"] = fv
            details.setdefault("volume", fv)
        comm = getattr(deal, "commission", None)
        if comm is not None:
            try:
                details["commission"] = round(float(comm) / 100.0, 8)
            except (TypeError, ValueError):
                pass
        ts = int(getattr(deal, "executionTimestamp", 0) or 0)
        if ts:
            details["execution_timestamp"] = ts
    order = getattr(event, "order", None)
    if order is not None:
        oid = int(getattr(order, "orderId", 0) or 0)
        if oid:
            details.setdefault("order_id", oid)
    return details


class TradeExecutor:
    """
    Executes cTrader orders (MARKET/LIMIT/STOP/STOP_LIMIT) without
    blocking the calling (Django) thread.
    """

    _reactor_consumed_flag = False
    _guard_lock = threading.Lock()

    def __init__(self, timeout: float = DEFAULT_EXECUTION_TIMEOUT_SECONDS) -> None:
        self.timeout = max(1.0, float(timeout))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def execute_order(self, symbol: str, side: str, volume, current_spread_pips: float = 0.0,
                     account_state=None, risk_amount: float | None = None,
                     order_type: str = "MARKET", limit_price: float | None = None,
                     stop_price: float | None = None, stop_loss: float | None = None,
                     take_profit: float | None = None) -> dict:
        """
        Send an order and wait for the execution event.
        Supports MARKET/LIMIT/STOP/STOP_LIMIT with optional absolute SL/TP.
        """
        order_type = (order_type or "MARKET").strip().upper()
        if order_type not in {"MARKET", "LIMIT", "STOP", "STOP_LIMIT"}:
            return {"status": "error", "message": f"unsupported order_type {order_type!r}"}
        if order_type == "LIMIT" and limit_price is None:
            return {"status": "error", "message": "limit_price required for LIMIT order"}
        if order_type in {"STOP", "STOP_LIMIT"} and stop_price is None:
            return {"status": "error", "message": "stop_price required for STOP/STOP_LIMIT order"}
        if order_type == "STOP_LIMIT" and limit_price is None:
            return {"status": "error", "message": "limit_price required for STOP_LIMIT order"}
        symbol = (symbol or "").strip().upper()
        side = (side or "").strip().upper()

        if side not in ("BUY", "SELL"):
            return {
                "status": "error",
                "message": f"side must be 'BUY' or 'SELL', got {side!r}",
            }
        try:
            volume_value = float(volume)
        except (TypeError, ValueError):
            return {
                "status": "error",
                "message": f"volume must be numeric, got {volume!r}",
            }
        if not volume_value.is_integer() or volume_value <= 0:
            return {
                "status": "error",
                "message": (
                    f"volume must be a positive integer in 0.01-lot units "
                    f"(1 == 0.01 lots), got {volume!r}"
                ),
            }
        volume_int = int(volume_value)

        # Live risk gate (spread + daily drawdown). Best-effort; fails open only
        # inside RiskManager's PnL lookup as documented.
        try:
            from forex.trading.risk_manager import RiskManager
            allowed, reason = RiskManager().is_trading_allowed(float(current_spread_pips or 0.0))
        except Exception as exc:  # noqa: BLE001
            allowed, reason = False, f"risk check failed: {exc}"
        if not allowed:
            return {"status": "error", "message": reason, "risk_blocked": True}

        # Optional sim/account-state risk gate (position/exposure/daily/drawdown).
        if account_state is not None and risk_amount is not None:
            try:
                from forex.sim.risk import RiskService
                decision = RiskService().pre_trade_check(account_state, symbol=symbol, risk_amount=float(risk_amount))
                if not decision.allowed:
                    return {"status": "error", "message": decision.reason, "risk_blocked": True, "risk_code": decision.code}
            except Exception as exc:  # noqa: BLE001
                return {"status": "error", "message": f"risk check failed: {exc}", "risk_blocked": True}

        done = threading.Event()
        result: dict = {}

        def _worker() -> None:
            from twisted.internet import reactor

            if TradeExecutor._claim_reactor():
                result.update(self._execute_in_subprocess(symbol, side, volume_int, current_spread_pips,
                               order_type, limit_price, stop_price, stop_loss, take_profit))
                done.set()
                return
            try:
                self._run_in_reactor(
                    reactor, symbol, side, volume_int, done, result,
                    order_type, limit_price, stop_price, stop_loss, take_profit,
                )
            except Exception as exc:  # noqa: BLE001 — surface any worker failure
                logger.exception("Execution worker failed: %s", exc)
                result.update(
                    {"status": "error", "message": "Execution failed"}
                )
                done.set()
                try:
                    reactor.stop()
                except Exception:  # noqa: BLE001 — best-effort stop
                    pass

        thread = threading.Thread(
            target=_worker, name="ctrader-executor", daemon=True
        )
        thread.start()

        done.wait(self.timeout + _REACTOR_SHUTDOWN_GRACE_SECONDS)
        if not done.is_set():
            return {
                "status": "error",
                "message": (
                    f"Execution timed out after {self.timeout:.1f}s "
                    f"(no result from the worker thread)"
                ),
            }
        return result

    def _execute_in_subprocess(self, symbol: str, side: str, volume: int, current_spread_pips: float = 0.0,
                               order_type: str = "MARKET", limit_price=None, stop_price=None,
                               stop_loss=None, take_profit=None) -> dict:
        import json
        import subprocess
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        timeout = self.timeout + _REACTOR_SHUTDOWN_GRACE_SECONDS + 5.0
        payload = {
            "symbol": symbol, "side": side, "volume": volume, "timeout": self.timeout,
            "current_spread_pips": current_spread_pips, "order_type": order_type,
            "limit_price": limit_price, "stop_price": stop_price,
            "stop_loss": stop_loss, "take_profit": take_profit,
        }
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "forex.ctrader.order_worker",
                    json.dumps(payload),
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"status": "error", "message": "Execution subprocess timed out"}
        except Exception:  # noqa: BLE001
            logger.exception("Could not start execution subprocess")
            return {"status": "error", "message": "Execution subprocess failed"}
        for line in reversed((proc.stdout or "").splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        logger.error("Execution subprocess returned no result (rc=%s)", proc.returncode)
        return {"status": "error", "message": "Execution subprocess returned no result"}

    # ------------------------------------------------------------------
    # Reactor one-shot guard
    # ------------------------------------------------------------------
    @classmethod
    def _claim_reactor(cls) -> bool:
        """Atomically claim the process-wide reactor; True if already used."""
        with cls._guard_lock:
            if cls._reactor_consumed_flag:
                return True
            cls._reactor_consumed_flag = True
            return False

    # ------------------------------------------------------------------
    # Worker (runs inside the background thread, owns the reactor)
    # ------------------------------------------------------------------
    def _run_in_reactor(
        self,
        reactor: object,
        symbol: str,
        side: str,
        volume: int,
        done: threading.Event,
        result: dict,
        order_type: str = "MARKET",
        limit_price: float | None = None,
        stop_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> None:
        credentials = get_credentials()
        account_id = credentials["account_id"]

        session: Optional[CtraderSession] = None
        timeout_call = None

        def _finish() -> None:
            """Stop everything; must be called from the reactor thread."""
            if timeout_call is not None and timeout_call.active():
                timeout_call.cancel()
            if session is not None:
                try:
                    session.stop()
                except Exception:  # noqa: BLE001 — best-effort stop
                    pass
            try:
                reactor.stop()
            except Exception:  # noqa: BLE001 — best-effort stop
                pass

        def _set_error(message: str) -> None:
            result.update({"status": "error", "message": message})
            done.set()
            _finish()

        def _on_timeout() -> None:
            if not done.is_set():
                logger.error(
                    "Execution timed out after %.1fs", self.timeout
                )
                _set_error(
                    f"Timed out waiting for the execution event after "
                    f"{self.timeout:.1f}s"
                )

        def _on_ready(symbols_map: dict) -> None:
            info = symbols_map.get(symbol)
            if info is None:
                _set_error(
                    f"Symbol {symbol!r} not found in the cTrader account "
                    f"symbol list"
                )
                return
            symbol_id, digits = info
            type_map = {
                "MARKET": ProtoOAOrderType.MARKET,
                "LIMIT": ProtoOAOrderType.LIMIT,
                "STOP": ProtoOAOrderType.STOP,
                "STOP_LIMIT": ProtoOAOrderType.STOP_LIMIT,
            }
            ot = (order_type or "MARKET").strip().upper()
            req_kwargs = dict(
                ctidTraderAccountId=account_id,
                symbolId=symbol_id,
                orderType=type_map[ot],
                tradeSide=(ProtoOATradeSide.BUY if side == "BUY" else ProtoOATradeSide.SELL),
                volume=volume,
                label="fluxq-auto-fx",
                comment=f"{ot} order via fluxq_fx TradeExecutor",
            )
            # absolute prices (double). SL/TP carried at position/order level by cTrader.
            if ot == "LIMIT":
                req_kwargs["limitPrice"] = float(limit_price)
            if ot in {"STOP", "STOP_LIMIT"}:
                req_kwargs["stopPrice"] = float(stop_price)
            if ot == "STOP_LIMIT":
                req_kwargs["limitPrice"] = float(limit_price)
            if stop_loss is not None:
                req_kwargs["stopLoss"] = float(stop_loss)
            if take_profit is not None:
                req_kwargs["takeProfit"] = float(take_profit)
            order = ProtoOANewOrderReq(**req_kwargs)
            send_deferred = session.send(order)
            send_deferred.addErrback(
                lambda failure: logger.error(
                    "NewOrderReq send failed: %s",
                    failure.getErrorMessage(),
                )
            )
            logger.info(
                "Sent ProtoOANewOrderReq: symbol=%s side=%s volume=%s type=%s "
                "(symbolId=%s digits=%s sl=%s tp=%s)",
                symbol, side, volume, ot, symbol_id, digits, stop_loss, take_profit,
            )

        def _on_message(client: object, message: object) -> None:
            payload_type = message.payloadType
            if payload_type == ProtoOAPayloadType.PROTO_OA_EXECUTION_EVENT:
                try:
                    event: ProtoOAExecutionEvent = Protobuf.extract(message)
                except Exception as exc:  # noqa: BLE001 — ignore malformed
                    logger.warning("Could not parse execution event: %s", exc)
                    return
                execution_type = event.executionType
                if execution_type == ProtoOAExecutionType.ORDER_FILLED:
                    position_id = event.position.positionId if event.position is not None else 0
                    details = _extract_execution_details(event)
                    logger.info(
                        "Execution event received: type=%s positionId=%s dealId=%s fill=%s",
                        execution_type, position_id, details.get("deal_id"), details.get("fill_price"),
                    )
                    result.update({"status": "success", "position_id": position_id, "execution_type": execution_type, "order_status": "FILLED"})
                    result.update(details)
                    result["position_id"] = position_id
                    done.set()
                    _finish()
                elif execution_type == ProtoOAExecutionType.ORDER_ACCEPTED:
                    # Market orders usually fill; pending orders may be accepted with orderId but no position.
                    details = _extract_execution_details(event)
                    position_id = details.get("position_id", 0)
                    order_id = details.get("order_id")
                    if position_id or order_id or (event.position is not None and event.position.positionId):
                        if event.position is not None and event.position.positionId:
                            position_id = event.position.positionId
                            details["position_id"] = position_id
                        logger.info("Order accepted: type=%s positionId=%s orderId=%s", execution_type, position_id, order_id)
                        result.update({"status": "success", "position_id": position_id, "execution_type": execution_type, "order_status": "ACCEPTED"})
                        result.update(details)
                        done.set()
                        _finish()
                    else:
                        logger.debug("Accepted event without ids yet — ignoring")
                elif execution_type == ProtoOAExecutionType.ORDER_REJECTED:
                    _set_error(f"Order rejected: {event.errorCode}")
                else:
                    logger.debug(
                        "Execution event without position (type=%s) — ignoring",
                        execution_type,
                    )
            elif payload_type == ProtoOAPayloadType.PROTO_OA_ORDER_ERROR_EVENT:
                try:
                    error_event: ProtoOAOrderErrorEvent = Protobuf.extract(message)
                except Exception as exc:  # noqa: BLE001 — ignore malformed
                    logger.warning("Could not parse order error event: %s", exc)
                    return
                _set_error(
                    f"Order error: {error_event.errorCode} "
                    f"{error_event.description or ''}".strip()
                )

        def _on_error(message: str) -> None:
            _set_error(message)

        def _on_disconnected(client: object, reason: object) -> None:
            if done.is_set():
                return
            reason_text = (
                reason.getErrorMessage()
                if hasattr(reason, "getErrorMessage")
                else ""
            )
            # Log the disconnect reason server-side only — never echo it to
            # the client (Security Gate 1 R4).
            logger.warning(
                "Disconnected before execution: %s", reason_text or "unknown"
            )
            _set_error("Connection lost")

        session = CtraderSession(
            credentials,
            symbols=[symbol],
            on_ready=_on_ready,
            on_message=_on_message,
            on_error=_on_error,
            on_disconnected=_on_disconnected,
        )
        session.start()
        timeout_call = reactor.callLater(self.timeout, _on_timeout)
        reactor.run(installSignalHandlers=False)