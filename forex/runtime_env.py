"""Apply DB/JSON runtime configuration to the process environment.

Broker config JSON and RuntimeConfig rows are the runtime source of truth;
``.env`` remains the bootstrap fallback. Never log values here (secrets).
Legacy ``PEPPERSTONE_*`` keys remain accepted as aliases for existing `.env`
files and saved broker configs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BROKER_FIELDS = [
    "CTRADER_CLIENT_ID",
    "CTRADER_CLIENT_SECRET",
    "CTRADER_ACCESS_TOKEN",
    "CTRADER_REFRESH_TOKEN",
    "CTRADER_ACCOUNT_ID",
    "CTRADER_ENVIRONMENT",
    "TRADING_PROVIDER",
    "TRADING_MODE",
]

LEGACY_ALIASES = {
    "CTRADER_CLIENT_ID": "PEPPERSTONE_CLIENT_ID",
    "CTRADER_CLIENT_SECRET": "PEPPERSTONE_CLIENT_SECRET",
    "CTRADER_ACCESS_TOKEN": "PEPPERSTONE_ACCESS_TOKEN",
    "CTRADER_REFRESH_TOKEN": "PEPPERSTONE_REFRESH_TOKEN",
    "CTRADER_ACCOUNT_ID": "PEPPERSTONE_ACCOUNT_ID",
    "CTRADER_ENVIRONMENT": "PEPPERSTONE_ENVIRONMENT",
}


def broker_config_path() -> Path:
    return Path(
        os.environ.get("BROKER_CONFIG_PATH")
        or (
            "/data/broker_config.json"
            if Path("/data").exists()
            else str(Path(__file__).resolve().parents[1] / "broker_config.json")
        )
    )


def load_broker_config() -> dict:
    p = broker_config_path()
    data = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text())
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    out = {k: "" for k in BROKER_FIELDS}
    for k in BROKER_FIELDS:
        legacy = LEGACY_ALIASES.get(k)
        value = data.get(k)
        if value in (None, "") and legacy:
            value = data.get(legacy)
        if value is not None:
            out[k] = str(value)
    return out


def save_broker_config(data: dict) -> None:
    p = broker_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(p)


def trading_env_from_db() -> str | None:
    try:
        from forex.models import RuntimeConfig

        row = RuntimeConfig.objects.filter(key="TRADING_ENV").first()
        if row:
            mode = str((row.value or {}).get("value") or "").lower().strip()
            if mode in ("demo", "live"):
                return mode
    except Exception:
        pass
    return None


def _set_cred(key: str, value: str) -> None:
    os.environ[key] = value
    legacy = LEGACY_ALIASES.get(key)
    if legacy:
        os.environ[legacy] = value


def apply_runtime_env() -> dict:
    """Load RuntimeConfig + broker config into ``os.environ``.

    Returns the broker config dict. Never raises: missing DB / unreadable JSON
    leaves the existing ``.env`` values untouched.
    """
    try:
        from forex.models import RuntimeConfig

        for row in RuntimeConfig.objects.all():
            if row.key == "TRADING_ENV":
                continue
            value = row.value if isinstance(row.value, dict) else {}
            val = value.get("value")
            if isinstance(val, str) and val.strip():
                val = val.strip()
                if row.key in LEGACY_ALIASES.values():
                    for canonical, legacy in LEGACY_ALIASES.items():
                        if legacy == row.key:
                            _set_cred(canonical, val)
                            break
                else:
                    os.environ[row.key] = val
    except Exception:
        pass

    cfg = load_broker_config()
    for k in BROKER_FIELDS:
        val = str(cfg.get(k) or "").strip()
        if val:
            _set_cred(k, val)

    for canonical, legacy in LEGACY_ALIASES.items():
        if not os.environ.get(canonical) and os.environ.get(legacy):
            os.environ[canonical] = os.environ[legacy]

    mode = trading_env_from_db()
    if mode not in ("demo", "live"):
        cfg_mode = str(
            cfg.get("CTRADER_ENVIRONMENT") or cfg.get("TRADING_MODE") or ""
        ).strip().lower()
        mode = cfg_mode if cfg_mode in ("demo", "live") else None
    if mode:
        _set_cred("CTRADER_ENVIRONMENT", mode)
        os.environ["TRADING_MODE"] = mode

    provider = os.environ.get("TRADING_PROVIDER", "").strip().lower()
    if not provider or provider == "pepperstone":
        os.environ["TRADING_PROVIDER"] = "ctrader"

    return cfg
