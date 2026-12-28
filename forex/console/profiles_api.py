"""User profile and trading-journal APIs."""
from __future__ import annotations

import json

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods

from forex.console.pages import _is_authed


def profile_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    user = request.user
    if request.method == "GET":
        return JsonResponse({"success": True, "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name}})
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = request.POST
    action = (data.get("action") or "").strip()
    if action == "update_profile":
        email = (data.get("email") or "").strip()
        first_name = (data.get("first_name") or "").strip()
        last_name = (data.get("last_name") or "").strip()
        username = (data.get("username") or "").strip() or user.username
        if email:
            from django.contrib.auth import get_user_model
            U = get_user_model()
            if U.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                return JsonResponse({"success": False, "message": "Email already in use."}, status=400)
            user.email = email
        user.username = username
        user.first_name = first_name
        user.last_name = last_name
        user.save(update_fields=["username", "email", "first_name", "last_name"])
        return JsonResponse({"success": True, "message": "Profile updated.", "user": {"username": user.username, "email": user.email, "first_name": user.first_name, "last_name": user.last_name}})
    if action == "change_password":
        current = data.get("current_password") or ""
        new = data.get("new_password") or ""
        if not user.check_password(current):
            return JsonResponse({"success": False, "message": "Current password is wrong."}, status=400)
        if len(new) < 8:
            return JsonResponse({"success": False, "message": "New password must be at least 8 characters."}, status=400)
        user.set_password(new)
        user.save(update_fields=["password"])
        from django.contrib.auth import update_session_auth_hash
        update_session_auth_hash(request, user)
        return JsonResponse({"success": True, "message": "Password updated."})
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)


def _profile_json(p):
    return {"id": p.id, "name": p.name, "kind": p.kind, "broker_name": p.broker_name, "broker_details": p.broker_details, "strategy": p.strategy, "symbols": p.symbols or [], "account_balance": p.account_balance, "is_active": p.is_active, "created_at": p.created_at.isoformat() if p.created_at else None}


def _trade_json(tr):
    return {"id": tr.id, "profile_id": tr.profile_id, "symbol": tr.symbol, "side": tr.side, "entry_price": tr.entry_price, "exit_price": tr.exit_price, "stop_loss": tr.stop_loss, "take_profit": tr.take_profit, "lot_size": tr.lot_size, "pnl": tr.pnl, "rr": tr.rr, "risk_percent": tr.risk_percent, "strategy": tr.strategy, "session": tr.session, "result": tr.result, "notes": tr.notes, "opened_at": tr.opened_at.isoformat() if tr.opened_at else None, "closed_at": tr.closed_at.isoformat() if tr.closed_at else None, "created_at": tr.created_at.isoformat() if tr.created_at else None}


@require_http_methods(["GET", "POST"])
def profiles_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import TradingProfile
    if request.method == "GET":
        items = [_profile_json(p) for p in TradingProfile.objects.filter(user=request.user)]
        return JsonResponse({"success": True, "profiles": items})
    data = json.loads(request.body.decode("utf-8") or "{}")
    action = data.get("action", "create")
    if action == "create":
        name = (data.get("name") or "").strip()
        if not name:
            return JsonResponse({"success": False, "message": "Profile name is required."}, status=400)
        is_active = bool(data.get("is_active"))
        if is_active:
            TradingProfile.objects.filter(user=request.user, is_active=True).update(is_active=False)
        p = TradingProfile.objects.create(
            user=request.user, name=name,
            kind=(data.get("kind") or "manual").strip(),
            broker_name=(data.get("broker_name") or "").strip(),
            broker_details=(data.get("broker_details") or "").strip(),
            strategy=(data.get("strategy") or "").strip(),
            symbols=data.get("symbols") or [],
            account_balance=float(data.get("account_balance") or 0),
            is_active=is_active,
        )
        return JsonResponse({"success": True, "profile": _profile_json(p)})
    if action == "set_active":
        pid = data.get("id")
        TradingProfile.objects.filter(user=request.user, is_active=True).update(is_active=False)
        TradingProfile.objects.filter(user=request.user, id=pid).update(is_active=True)
        return JsonResponse({"success": True})
    if action == "delete":
        TradingProfile.objects.filter(user=request.user, id=data.get("id")).delete()
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)


@require_http_methods(["GET", "POST"])
def profile_trades_api(request: HttpRequest, profile_id: int) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import TradingProfile, ManualTrade
    p = TradingProfile.objects.filter(user=request.user, id=profile_id).first()
    if not p:
        return JsonResponse({"success": False, "message": "Profile not found."}, status=404)
    if request.method == "GET":
        return JsonResponse({"success": True, "trades": [_trade_json(tr) for tr in p.trades.all()[:1000]]})
    data = json.loads(request.body.decode("utf-8") or "{}")
    action = data.get("action", "create")
    if action == "create":
        from datetime import datetime
        def parse_dt(v):
            if not v: return None
            try: return datetime.fromisoformat(str(v).replace('Z', '+00:00'))
            except Exception: return None
        tr = ManualTrade.objects.create(
            profile=p,
            symbol=(data.get("symbol") or "").upper().strip(),
            side=(data.get("side") or "BUY").upper().strip(),
            entry_price=data.get("entry_price"),
            exit_price=data.get("exit_price"),
            stop_loss=data.get("stop_loss"),
            take_profit=data.get("take_profit"),
            lot_size=data.get("lot_size"),
            pnl=data.get("pnl"),
            rr=data.get("rr"),
            risk_percent=data.get("risk_percent"),
            strategy=(data.get("strategy") or "").strip(),
            session=(data.get("session") or "").strip(),
            result=(data.get("result") or "open").strip(),
            notes=(data.get("notes") or "").strip(),
            opened_at=parse_dt(data.get("opened_at")),
            closed_at=parse_dt(data.get("closed_at")),
        )
        return JsonResponse({"success": True, "trade": _trade_json(tr)})
    if action == "delete":
        ManualTrade.objects.filter(profile=p, id=data.get("id")).delete()
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)
