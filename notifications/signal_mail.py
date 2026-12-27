"""Weltrade-style signal updates mailed through the existing notification mailer.

ClickHouse holds the subscriber list (``signal_subscribers``) and every message
is recorded in the ``notifications`` table by ``notifications.views.send_email``
- the same table the console feed reads. No second mailer, no second inbox.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger("notifications.signal_mail")

_SUBSCRIBERS_DDL = """
CREATE TABLE IF NOT EXISTS signal_subscribers (
    email String,
    enabled UInt8,
    updated_at DateTime
) ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (email)
"""

# Signal lifecycle state -> the four states the Weltrade mail uses.
_STATE_LABEL = {
    "CANDIDATE": "Subscribed",
    "WAITING": "Active",
    "ACTIVE": "Active",
    "TRIGGERED": "Active",
    "CONFIRMED": "Active",
    "COMPLETED": "Completed",
    "CLOSED": "Completed",
    "CANCELLED": "Cancelled",
    "INVALIDATED": "Cancelled",
    "EXPIRED": "Cancelled",
}

_ensured = False


def _client():
    from forex.clickhouse.connection import get_clickhouse_client

    return get_clickhouse_client()


def ensure_subscribers(client=None) -> bool:
    """Create the subscriber table once per process."""
    global _ensured
    if _ensured:
        return True
    client = client or _client()
    if client is None:
        return False
    try:
        client.command(_SUBSCRIBERS_DDL)
    except Exception as exc:  # noqa: BLE001 - a missing table must not 500 the console
        logger.warning("Could not create signal_subscribers: %s", exc)
        return False
    _ensured = True
    return True


def set_subscription(email: str, enabled: bool = True) -> bool:
    """Persist one address's choice. True when the write landed."""
    try:
        client = _client()
        if client is None or not email:
            return False
        ensure_subscribers(client)
        client.insert(
            "signal_subscribers",
            [(email, 1 if enabled else 0, datetime.now(timezone.utc))],
            column_names=["email", "enabled", "updated_at"],
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not write subscription for %s: %s", email, exc)
        return False


def get_subscription(email: str) -> bool:
    try:
        client = _client()
        if client is None or not email:
            return False
        ensure_subscribers(client)
        rows = client.query(
            "SELECT enabled FROM signal_subscribers FINAL WHERE email = {e:String}",
            parameters={"e": email},
        ).result_rows
        return bool(rows and rows[0][0])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read subscription for %s: %s", email, exc)
        return False


def list_subscribers() -> list[str]:
    try:
        client = _client()
        if client is None:
            return []
        ensure_subscribers(client)
        return [
            row[0]
            for row in client.query(
                "SELECT email FROM signal_subscribers FINAL WHERE enabled = 1"
            ).result_rows
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not list subscribers: %s", exc)
        return []


def _num(price, digits: int | None = None) -> str:
    try:
        value = float(price)
    except (TypeError, ValueError):
        return "-"
    if digits is None:
        from forex.analysis.tp_ladder import digits_for

        digits = digits_for(value)
    return f"{value:.{digits}f}"


def _take_profits(signal: dict) -> list[str]:
    """TP1..TP3 from the shared ladder; the stored take_profit is TP1's fallback."""
    direction = str(signal.get("direction", "")).upper()
    entry = signal.get("entry")
    stop = signal.get("stop_loss")
    try:
        from forex.analysis.tp_ladder import build_tp_ladder

        ladder = build_tp_ladder(direction, entry, stop)
        prices = [_num(rung["price"]) for rung in ladder[:3]]
    except Exception:  # noqa: BLE001 - a missing ladder degrades to the stored TP
        prices = []
    while len(prices) < 3:
        prices.append(_num(signal.get("take_profit")) if not prices else "-")
    return prices


def build_signal_email(signal: dict) -> tuple[str, str, str]:
    """Return ``(subject, text, html)`` in the Weltrade notification format."""
    symbol = str(signal.get("symbol") or "?")
    direction = str(signal.get("direction") or "").upper()
    state = str(signal.get("state") or "").upper()
    label = _STATE_LABEL.get(state, state.title() or "Subscribed")
    entry = _num(signal.get("entry"))
    stop = _num(signal.get("stop_loss"))
    tps = _take_profits(signal)
    created = signal.get("created_at") or ""
    if hasattr(created, "strftime"):
        created = created.strftime("%d/%m/%Y, %H:%M:%S")

    # The compact line doubles as the subject and as the console feed row, so
    # the feed reads like "BUY XAUUSD at 4041.98. Take profit: ..., Stop loss: ...".
    subject = (
        f"{direction} {symbol} at {entry}. "
        f"Take profit: {tps[0]}, Stop loss: {stop}"
    )

    text = "\n".join([
        "Hello,",
        "",
        "A trading signal has been updated:",
        "",
        f"{symbol} {direction}",
        label,
        "",
        f"Asset: {symbol}",
        f"Entry Price: {entry}",
        f"Take Profit1: {tps[0]}",
        f"Take Profit2: {tps[1]}",
        f"Take Profit3: {tps[2]}",
        f"Stop Loss: {stop}",
        f"entryDatetime: {created}",
        "",
        "This is a free notification service. You're receiving this email "
        "because you subscribed to our trading signals.",
    ])

    rows = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:#8b93a7">{k}</td>'
        f'<td style="padding:4px 0;font-weight:600">{v}</td></tr>'
        for k, v in [
            ("Asset", symbol),
            ("Entry Price", entry),
            ("Take Profit1", tps[0]),
            ("Take Profit2", tps[1]),
            ("Take Profit3", tps[2]),
            ("Stop Loss", stop),
            ("entryDatetime", created),
        ]
    )
    html = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;'
        'font-size:14px;color:#11161f">'
        "<p>Hello,</p><p>A trading signal has been updated:</p>"
        f'<p style="font-size:18px;font-weight:700;margin:8px 0 0">{symbol} {direction}</p>'
        f'<p style="color:#2f7d4f;font-weight:600;margin:0 0 12px">{label}</p>'
        f"<table>{rows}</table>"
        '<p style="color:#8b93a7;font-size:12px;margin-top:16px">'
        "This is a free notification service. You're receiving this email "
        "because you subscribed to our trading signals.</p></div>"
    )
    return subject, text, html


def notify_signal(signal: dict) -> int:
    """Mail one signal update to every subscribed address. Returns sends."""
    from notifications.views import send_email

    try:
        subject, text, html = build_signal_email(signal)
    except Exception as exc:  # noqa: BLE001 - mail must never break the tick path
        logger.warning("Could not build signal email: %s", exc)
        return 0
    sent = 0
    for address in list_subscribers():
        try:
            if send_email(address, subject, text, html=html).get("success"):
                sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Signal mail to %s raised: %s", address, exc)
    if sent:
        logger.info("[SIGNAL-MAIL] %s %s -> %d recipient(s)", signal.get("symbol"),
                    signal.get("state"), sent)
    return sent
