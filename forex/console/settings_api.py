"""Settings APIs for broker credentials, trading mode, runtime config and symbols."""
from __future__ import annotations

import json
import os

from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_http_methods

from forex.console.pages import _is_authed
from forex.runtime_env import (
    BROKER_FIELDS as _BROKER_FIELDS,
    apply_runtime_env,
    load_broker_config as _load_broker_config,
    save_broker_config as _save_broker_config,
)

_SECRET_FIELDS = {"CTRADER_CLIENT_SECRET", "CTRADER_ACCESS_TOKEN", "CTRADER_REFRESH_TOKEN"}


def _mask_secret(v):
    v = "" if v is None else str(v)
    if not v: return ""
    if len(v) <= 8: return "*" * len(v)
    return v[:4] + "*" * (len(v) - 8) + v[-4:]


@require_http_methods(["GET", "POST"])
def trading_symbols_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import TradingSymbol
    if request.method == "GET":
        items = [{"id": s.id, "symbol": s.symbol, "enabled": s.enabled} for s in TradingSymbol.objects.all()]
        return JsonResponse({"success": True, "symbols": items})
    data = json.loads(request.body.decode("utf-8") or "{}")
    action = data.get("action", "add")
    if action == "add":
        symbol = str(data.get("symbol", "")).upper().strip()
        if not symbol:
            return JsonResponse({"success": False, "message": "Symbol is required."}, status=400)
        obj, _ = TradingSymbol.objects.update_or_create(symbol=symbol, defaults={"enabled": bool(data.get("enabled", True))})
        return JsonResponse({"success": True, "symbol": {"id": obj.id, "symbol": obj.symbol, "enabled": obj.enabled}})
    if action == "toggle":
        TradingSymbol.objects.filter(id=data.get("id")).update(enabled=bool(data.get("enabled")))
        return JsonResponse({"success": True})
    if action == "remove":
        TradingSymbol.objects.filter(id=data.get("id")).delete()
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)


@require_http_methods(["GET", "POST"])
def trading_assets_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import TradingAssetProfile
    if request.method == "GET":
        items = [{"id": a.id, "symbol": a.symbol, "enabled": a.enabled, "profile": a.profile} for a in TradingAssetProfile.objects.all()]
        return JsonResponse({"success": True, "assets": items})
    data = json.loads(request.body.decode("utf-8") or "{}")
    action = data.get("action", "add")
    if action in ("add", "update"):
        symbol = str(data.get("symbol", "")).upper().strip()
        if not symbol:
            return JsonResponse({"success": False, "message": "Symbol is required."}, status=400)
        profile = data.get("profile") or {}
        if isinstance(profile, str):
            try: profile = json.loads(profile)
            except Exception: return JsonResponse({"success": False, "message": "Profile must be valid JSON."}, status=400)
        obj, _ = TradingAssetProfile.objects.update_or_create(symbol=symbol, defaults={"enabled": bool(data.get("enabled", True)), "profile": profile})
        return JsonResponse({"success": True, "asset": {"id": obj.id, "symbol": obj.symbol, "enabled": obj.enabled, "profile": obj.profile}})
    if action == "toggle":
        TradingAssetProfile.objects.filter(id=data.get("id")).update(enabled=bool(data.get("enabled")))
        return JsonResponse({"success": True})
    if action == "remove":
        TradingAssetProfile.objects.filter(id=data.get("id")).delete()
        return JsonResponse({"success": True})
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)


_RUNTIME_CONFIG_GROUPS = {
    "clickhouse": ["CLICKHOUSE_HOST", "CLICKHOUSE_PORT", "CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD", "CLICKHOUSE_DATABASE", "CLICKHOUSE_SECURE", "CLICKHOUSE_TICKS_TABLE", "CLICKHOUSE_TRADE_HISTORY_TABLE", "CLICKHOUSE_CANDLES_TABLE", "CLICKHOUSE_SIGNALS_V2_TABLE", "CLICKHOUSE_FVG_TABLE"],
    "risk_backtest": ["RISK_STARTING_BALANCE", "RISK_MAX_DAILY_LOSS_PCT", "RISK_MAX_SPREAD_PIPS", "RISK_ACCOUNT_ID"],
    "ticks_engine": ["TICKS_BATCH_SIZE", "TICKS_FLUSH_SECONDS", "TICKS_LOG_LEVEL", "MTF_REFRESH_SECONDS"],
    "mail": ["MAIL_MAILER", "MAIL_HOST", "MAIL_PORT", "MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_ENCRYPTION", "MAIL_FROM_ADDRESS", "MAIL_FROM_NAME", "MAIL_TIMEOUT"],
    "pusher": ["PUSHER_APP_ID", "PUSHER_APP_KEY", "PUSHER_APP_SECRET", "PUSHER_APP_CLUSTER", "PUSHER_HOST", "PUSHER_PORT", "PUSHER_SCHEME"],
    "api_keys": ["GEMINI_API_KEY", "RESEND_API_KEY", "TICKS_INGEST_API_KEY"],
    "trading_defaults": ["TIMEFRAMES", "BUFFER_PIPS", "CLUSTER_PIP_RANGE", "MAX_ALLOWED_PIP_DIFF", "MAX_PIP_DIFF", "MAX_RETRIES", "MIN_RISK_REWARD_RATIO", "MAX_RISK_REWARD_RATIO", "MIN_TP_PIPS", "PIP_VALUE", "REWARD_TO_RISK_RATIO", "RISK_PERCENTAGE", "TOLERANCE", "TOLERANCE_PIPS", "TRADE_DAILY_LIMIT", "TRADE_DAILY_VOLUME_LIMIT", "TRADE_MAX_VOLUME", "VOLATILITY_BOOST", "MARGIN_THRESHOLD"],
    "urls": ["CORS_ALLOWED_ORIGINS", "DEV_API_URL", "DEV_FRONTEND_URL", "PROD_API_URL", "PROD_FRONTEND_URL"],
}
_RUNTIME_SECRET = {"CLICKHOUSE_PASSWORD", "MAIL_PASSWORD", "PUSHER_APP_SECRET", "GEMINI_API_KEY", "RESEND_API_KEY", "TICKS_INGEST_API_KEY", "PUSHER_APP_KEY"}


def _reset_provider():
    try:
        from forex.broker.factory import TradingProviderFactory
        TradingProviderFactory.reset()
    except Exception:
        pass


@require_http_methods(["GET", "POST"])
def trading_env_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import RuntimeConfig
    key = "TRADING_ENV"
    if request.method == "GET":
        apply_runtime_env()
        row = RuntimeConfig.objects.filter(key=key).first()
        mode = ((row.value or {}).get("value") if row else "") or ""
        if mode not in ("demo", "live"):
            from forex.ctrader.client import resolve_environment
            try:
                mode = resolve_environment()
            except Exception:
                mode = "demo"
        return JsonResponse({"success": True, "mode": mode})
    data = json.loads(request.body.decode("utf-8") or "{}")
    mode = str(data.get("mode", "")).lower().strip()
    if mode not in ("demo", "live"):
        return JsonResponse({"success": False, "message": "Mode must be demo or live."}, status=400)
    RuntimeConfig.objects.update_or_create(key=key, defaults={"value": {"value": mode}})
    cfg = _load_broker_config()
    cfg["CTRADER_ENVIRONMENT"] = mode
    cfg["TRADING_MODE"] = "live" if mode == "live" else "demo"
    _save_broker_config(cfg)
    for k, v in [("CTRADER_ENVIRONMENT", mode), ("TRADING_MODE", cfg["TRADING_MODE"])]:
        RuntimeConfig.objects.update_or_create(key=k, defaults={"value": {"value": v}})
    apply_runtime_env()
    _reset_provider()
    return JsonResponse({"success": True, "mode": mode, "message": f"Trading environment set to {mode}."})


def runtime_config_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    from forex.models import RuntimeConfig
    group = request.GET.get("group") or (json.loads(request.body.decode("utf-8") or "{}").get("group") if request.body else "")
    if group not in _RUNTIME_CONFIG_GROUPS:
        return JsonResponse({"success": False, "message": "Unknown group."}, status=400)
    keys = _RUNTIME_CONFIG_GROUPS[group]
    if request.method == "GET":
        apply_runtime_env()
        existing = {r.key: r.value for r in RuntimeConfig.objects.filter(key__in=keys)}
        out = {}
        for k in keys:
            v = (existing.get(k) or {}).get("value", "")
            if k in _RUNTIME_SECRET:
                out[k] = {"masked": _mask_secret(str(v)), "set": bool(v)}
            else:
                out[k] = v
        return JsonResponse({"success": True, "group": group, "config": out})
    data = json.loads(request.body.decode("utf-8") or "{}")
    values = data.get("values") or {}
    for k in keys:
        if k not in values: continue
        v = values[k]
        if k in _RUNTIME_SECRET and v == "__UNCHANGED__":
            continue
        RuntimeConfig.objects.update_or_create(key=k, defaults={"value": {"value": "" if v is None else str(v)}})
    apply_runtime_env()
    existing = {r.key: r.value for r in RuntimeConfig.objects.filter(key__in=keys)}
    out = {}
    for k in keys:
        v = (existing.get(k) or {}).get("value", "")
        if k in _RUNTIME_SECRET:
            out[k] = {"masked": _mask_secret(str(v)), "set": bool(v)}
        else:
            out[k] = v
    return JsonResponse({"success": True, "group": group, "config": out, "message": "Saved."})


def broker_config_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    cfg = _load_broker_config()
    if request.method == "GET":
        apply_runtime_env()
        masked = {}
        for k, v in cfg.items():
            effective = v or os.environ.get(k, "")
            if k == "TRADING_PROVIDER" and effective.strip().lower() in ("", "ctrader", "pepperstone"):
                effective = "ctrader"
            masked[k] = {"masked": _mask_secret(effective), "set": bool(effective)} if k in _SECRET_FIELDS else effective
        return JsonResponse({"success": True, "config": masked})
    data = json.loads(request.body.decode("utf-8") or "{}")
    for k in _BROKER_FIELDS:
        if k in data:
            val = data.get(k)
            if k in _SECRET_FIELDS and val == "__UNCHANGED__":
                continue
            cfg[k] = "" if val is None else str(val).strip()
    if cfg.get("CTRADER_ENVIRONMENT") and cfg.get("CTRADER_ENVIRONMENT") not in ("live", "demo"):
        return JsonResponse({"success": False, "message": "CTRADER_ENVIRONMENT must be live or demo."}, status=400)
    _save_broker_config(cfg)
    apply_runtime_env()
    _reset_provider()
    masked = {}
    for k, v in cfg.items():
        masked[k] = {"masked": _mask_secret(v), "set": bool(v)} if k in _SECRET_FIELDS else v
    return JsonResponse({"success": True, "message": "Broker config saved.", "config": masked})


@require_http_methods(["GET", "POST"])
def broker_accounts_api(request: HttpRequest) -> JsonResponse:
    if not _is_authed(request):
        return JsonResponse({"success": False, "message": "unauthorised"}, status=403)
    apply_runtime_env()
    from forex.broker.factory import TradingProviderFactory
    from forex.ctrader.client import (
        PROTOBUF_PORT,
        resolve_environment,
        resolve_host,
    )
    if request.method == "POST":
        data = json.loads(request.body.decode("utf-8") or "{}")
        account_id = str(data.get("account_id") or "").strip()
        if not account_id.isdigit():
            return JsonResponse({"success": False, "message": "A numeric account id is required."}, status=400)
        try:
            provider = TradingProviderFactory.get_active()
            accounts = provider.list_accounts()
        except Exception as exc:
            return JsonResponse({"success": False, "message": str(exc), "accounts": []}, status=200)
        match = next((a for a in accounts if str(a.get("ctidTraderAccountId")) == account_id), None)
        if match is None:
            return JsonResponse({"success": False, "message": "Account is not available in the current environment."}, status=400)
        cfg = _load_broker_config()
        cfg["CTRADER_ACCOUNT_ID"] = account_id
        mode = resolve_environment()
        cfg["CTRADER_ENVIRONMENT"] = mode
        cfg["TRADING_MODE"] = mode
        _save_broker_config(cfg)
        from forex.models import RuntimeConfig
        RuntimeConfig.objects.update_or_create(key="CTRADER_ACCOUNT_ID", defaults={"value": {"value": account_id}})
        apply_runtime_env()
        _reset_provider()
        return JsonResponse({
            "success": True,
            "message": f"Account {account_id} set active ({mode}).",
            "mode": mode,
            "active_account_id": account_id,
            "accounts": accounts,
        })
    mode = resolve_environment()
    host = resolve_host(mode)
    active = (
        os.environ.get("CTRADER_ACCOUNT_ID", "").strip()
        or os.environ.get("PEPPERSTONE_ACCOUNT_ID", "").strip()
    )
    try:
        provider = TradingProviderFactory.get_active()
        accounts = provider.list_accounts()
    except Exception as exc:
        return JsonResponse({
            "success": False,
            "message": str(exc),
            "mode": mode,
            "host": f"{host}:{PROTOBUF_PORT}",
            "active_account_id": active,
            "accounts": [],
        }, status=200)
    return JsonResponse({
        "success": True,
        "mode": mode,
        "host": f"{host}:{PROTOBUF_PORT}",
        "active_account_id": active,
        "accounts": accounts,
    })
