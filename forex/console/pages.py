"""Server-rendered console pages, session gating and live dashboard data."""
from __future__ import annotations

import json
import os
import time

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

SESSION_KEY = "fluxq_dashboard_ok"
AUTH_BACKEND = "django.contrib.auth.backends.ModelBackend"
CONSOLE_USER = "console"

NAV = [
    ("dashboard", "Overview", "dashboard"),
    ("markets", "Markets", "console-markets"),
    ("signals", "Signals", "console-signals"),
    ("strategies", "Strategies", "console-strategies"),
    ("backtest", "Backtest", "console-backtest"),
    ("journal", "Journal", "console-journal"),
    ("system", "System", "console-system"),
    ("retention", "Retention", "retention-overview"),
    ("settings", "Settings", "console-settings"),
]


def _tick_summary() -> dict:
    """Latest ticks, read from ClickHouse - the tick store, not a local file."""
    from forex.clickhouse.connection import get_clickhouse_client
    from forex.clickhouse.schema import TICKS_TABLE

    try:
        client = get_clickhouse_client()
        if client is None:
            return {"enabled": False, "reason": "clickhouse unreachable"}
        rows, newest, per_minute = client.query(
            "SELECT count(), toUnixTimestamp64Milli(max(timestamp)), "
            f"countIf(timestamp > now() - INTERVAL 60 SECOND) FROM {TICKS_TABLE}"
        ).result_rows[0]
        latest = {
            symbol: {"bid": float(bid), "ask": float(ask), "ts_ms": int(ts)}
            for symbol, bid, ask, ts in client.query(
                "SELECT symbol, argMax(bid, timestamp), argMax(ask, timestamp), "
                f"toUnixTimestamp64Milli(max(timestamp)) FROM {TICKS_TABLE} "
                "GROUP BY symbol ORDER BY symbol"
            ).result_rows
        }
    except Exception as exc:  # noqa: BLE001 degrade, never 500 the console
        return {"enabled": False, "reason": str(exc)}

    return {
        "enabled": True,
        "source": "clickhouse",
        "rows": int(rows),
        "newest_ms": int(newest or 0),
        "rows_last_minute": int(per_minute),
        "latest": latest,
    }


def _pusher_config() -> dict:
    """Public Pusher coordinates for the browser subscription (no secret)."""
    return {
        "key": os.environ.get("PUSHER_APP_KEY", ""),
        "cluster": os.environ.get("PUSHER_APP_CLUSTER", "ap2"),
        "channel": "fluxq-market",
    }


def _signal_summary(limit: int = 40) -> dict:
    """Latest signals from ClickHouse - the source of truth, not disk."""
    from forex.clickhouse.connection import get_clickhouse_client
    from forex.clickhouse.schema import get_signals_v2

    try:
        client = get_clickhouse_client()
        if client is None:
            return {"enabled": False, "reason": "clickhouse unreachable"}
        rows = get_signals_v2(client, limit=limit)
    except Exception as exc:  # noqa: BLE001 degrade, never 500 the console
        return {"enabled": False, "reason": str(exc)}

    return {
        "enabled": True,
        "source": "clickhouse",
        "count": len(rows),
        "signals": rows,
    }


def _notify_address() -> str:
    """The console's own notification address (first SIGNAL_EMAIL_TO entry)."""
    from django.conf import settings

    addresses = list(getattr(settings, "SIGNAL_EMAIL_TO", []) or [])
    return addresses[0] if addresses else ""


def _email_state() -> dict:
    from notifications.signal_mail import get_subscription

    address = _notify_address()
    if not address:
        return {"enabled": False, "reason": "SIGNAL_EMAIL_TO is not configured"}
    try:
        return {"enabled": True, "address": address, "subscribed": get_subscription(address)}
    except Exception as exc:  # noqa: BLE001 degrade, never 500 the console
        return {"enabled": False, "reason": str(exc)}


def _notification_feed(limit: int = 25) -> dict:
    """Recent signal mails, read from the ClickHouse notifications table."""
    from forex.clickhouse.connection import get_clickhouse_client

    try:
        client = get_clickhouse_client()
        if client is None:
            return {"enabled": False, "reason": "clickhouse unreachable"}
        rows = client.query(
            "SELECT id, subject, message, timestamp FROM notifications "
            "ORDER BY timestamp DESC LIMIT {lim:UInt32}",
            parameters={"lim": limit},
        ).result_rows
    except Exception as exc:  # noqa: BLE001 degrade, never 500 the console
        return {"enabled": False, "reason": str(exc)}

    items = [
        {
            "id": str(row[0]),
            "subject": row[1],
            "message": row[2],
            "timestamp": (
                row[3].strftime("%d/%m/%Y, %H:%M:%S")
                if hasattr(row[3], "strftime") else str(row[3])
            ),
        }
        for row in rows
    ]
    return {"enabled": True, "count": len(items), "items": items}


def _likely_summary() -> dict:
    """Setups the next 15M close would confirm - published by the tick engine."""
    from forex.analysis.likely import read_likely

    try:
        items = read_likely()
    except Exception as exc:  # noqa: BLE001 degrade, never 500 the console
        return {"enabled": False, "reason": str(exc)}
    return {"enabled": True, "count": len(items), "items": items}


def _is_authed(request: HttpRequest) -> bool:
    return bool(request.session.get(SESSION_KEY)) and request.user.is_authenticated


def _grant(request: HttpRequest, user) -> None:
    """Mark the session signed in and attach the authenticated DB principal."""
    request.session[SESSION_KEY] = True
    auth_login(request, user, backend=AUTH_BACKEND)


def _gate(request: HttpRequest) -> dict:
    User = get_user_model()
    configured = User.objects.filter(is_active=True).exists()
    error = None

    if request.method == "POST":
        identifier = (request.POST.get("email") or request.POST.get("username") or "").strip()
        supplied = request.POST.get("password", "")
        user = None
        if supplied:
            if identifier:
                # DB is source of truth: authenticate by email, then username.
                candidate = User.objects.filter(email__iexact=identifier).first()
                if candidate is None:
                    candidate = User.objects.filter(username__iexact=identifier).first()
                if candidate is not None and candidate.check_password(supplied) and candidate.is_active:
                    user = candidate
            else:
                # Backward compat for old password-only form / cached page.
                for candidate in User.objects.filter(is_active=True):
                    if candidate.check_password(supplied):
                        user = candidate
                        break
        if user is not None:
            _grant(request, user)
        else:
            request.session.pop(SESSION_KEY, None)
            try:
                auth_logout(request)
            except Exception:
                pass
            error = "Wrong email or password." if configured else "No active console user exists. Create one with manage.py createsuperuser."
            time.sleep(1)

    return {"authed": _is_authed(request), "configured": configured, "error": error}


def _page(request: HttpRequest, template: str, active: str) -> HttpResponse:
    return render(
        request,
        template,
        {**_gate(request), "nav": NAV, "active": active, "pusher": json.dumps(_pusher_config())},
    )


@require_http_methods(["GET", "POST"])
def dashboard(request: HttpRequest) -> HttpResponse:
    return _page(request, "dashboard.html", "dashboard")


@require_http_methods(["GET", "POST"])
def console_markets(request: HttpRequest) -> HttpResponse:
    return _page(request, "markets.html", "markets")


@require_http_methods(["GET", "POST"])
def console_signals(request: HttpRequest) -> HttpResponse:
    return _page(request, "signals.html", "signals")


@require_http_methods(["GET", "POST"])
def console_strategies(request: HttpRequest) -> HttpResponse:
    return _page(request, "strategies.html", "strategies")


@require_http_methods(["GET", "POST"])
def console_system(request: HttpRequest) -> HttpResponse:
    return _page(request, "system.html", "system")


@require_http_methods(["GET", "POST"])
def console_journal(request: HttpRequest) -> HttpResponse:
    return _page(request, "journal.html", "journal")


@require_http_methods(["GET", "POST"])
def console_backtest(request: HttpRequest) -> HttpResponse:
    return _page(request, "backtest.html", "backtest")


@require_http_methods(["GET", "POST"])
def console_settings(request: HttpRequest) -> HttpResponse:
    return _page(request, "settings.html", "settings")


@require_http_methods(["GET", "POST"])
def console_research(request: HttpRequest) -> HttpResponse:
    return _page(request, "research.html", "research")


@require_http_methods(["GET", "POST"])
def dashboard_logout(request: HttpRequest) -> HttpResponse:
    request.session.pop(SESSION_KEY, None)
    auth_logout(request)
    return render(
        request,
        "dashboard.html",
        {**_gate(request), "nav": NAV, "active": "dashboard", "pusher": json.dumps(_pusher_config())},
    )


def dashboard_live(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)
    return JsonResponse({
        "ticks": _tick_summary(),
        "cards": _signal_summary(),
        "likely": _likely_summary(),
        "notifications": _notification_feed(),
        "email": _email_state(),
    })


@csrf_exempt
@require_http_methods(["POST"])
def dashboard_email_toggle(request: HttpRequest) -> JsonResponse:
    """Turn signal email notifications on or off for the console address."""
    if not _is_authed(request):
        return JsonResponse({"error": "unauthorised"}, status=403)

    try:
        from notifications.signal_mail import get_subscription, set_subscription

        address = _notify_address()
        if not address:
            return JsonResponse(
                {"success": False, "message": "SIGNAL_EMAIL_TO is not configured"},
                status=400,
            )
        raw = request.POST.get("enabled")
        if raw is None:
            enabled = not get_subscription(address)
        else:
            enabled = raw.strip().lower() not in ("0", "false", "off", "no", "")
        ok = set_subscription(address, enabled)
        return JsonResponse(
            {
                "success": ok,
                "subscribed": enabled if ok else get_subscription(address),
                "address": address,
                "message": "" if ok else "Could not update subscription",
            },
            status=200 if ok else 503,
        )
    except Exception as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=503)
