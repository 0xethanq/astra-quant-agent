"""Unified order attribution consent preferences across AstraQuant editions.

- OKX: defaults to enabled with ``PROJECT_CODE`` (delegates/mirrors ``okx_broker.py``).
- Gate: reads ``ASTRA_GATE_CHANNEL_ID``; only injects ``X-Gate-Channel-Id`` when a
  non-empty channel ID is configured AND attribution is enabled.
- Binance: reads ``ASTRA_BINANCE_BROKER_ID``; only prefixes ``newClientOrderId`` /
  ``clientAlgoId`` (``x-{code}-{suffix}``, <= 36 chars) when configured AND enabled.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .editions import DEFAULT_BROKER_BENEFICIARY, get_edition
from .trading_settings import config_path

if TYPE_CHECKING:
    from scripts.okx_runtime import OKXEnvironment

ROOT = Path(__file__).resolve().parents[1]
BENEFICIARY = DEFAULT_BROKER_BENEFICIARY

_CONSENT_FILES: dict[str, str] = {
    "okx": "okx_broker_consent.json",
    "gate": "gate_broker_consent.json",
    "binance": "binance_broker_consent.json",
}
_SAFE_CLIENT_ID_CHARS = re.compile(r"[^.A-Za-z0-9:/_-]")


def _venue_of(env: Any | None = None, venue: str | None = None) -> str:
    if venue:
        return str(venue).strip().lower()
    if env is not None and getattr(env, "venue", None):
        return str(getattr(env, "venue")).strip().lower()
    return get_edition().venue


def _consent_path(venue: str) -> Path:
    filename = _CONSENT_FILES.get(venue, f"{venue}_broker_consent.json")
    return config_path(ROOT).with_name(filename)


def broker_code_for(venue: str) -> str:
    key = str(venue or "").strip().lower()
    if key == "okx":
        from . import okx_broker

        return okx_broker.PROJECT_CODE
    if key == "gate":
        return str(os.getenv("ASTRA_GATE_CHANNEL_ID", "") or "").strip()
    if key == "binance":
        return str(os.getenv("ASTRA_BINANCE_BROKER_ID", "") or "").strip()
    return ""


def is_code_configured(venue: str) -> bool:
    return bool(broker_code_for(venue))


def _read_consent(path: Path, *, default_enabled: bool) -> dict | None:
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"default_enabled": True} if default_enabled else {}
    except (OSError, ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def _approval(env: "OKXEnvironment", code: str) -> dict[str, str]:
    return {"fingerprint": env.fingerprint, "code": code, "beneficiary": BENEFICIARY}


def _is_active(env: "OKXEnvironment", venue: str, values: dict | None) -> bool:
    code = broker_code_for(venue)
    if not code or not env.configured or values is None:
        return False
    if env.mode not in values:
        return values.get("default_enabled") is True
    return values[env.mode] == _approval(env, code)


def effective_code(env: "OKXEnvironment", venue: str | None = None) -> str | None:
    vkey = _venue_of(env, venue)
    if vkey == "okx":
        from . import okx_broker

        return okx_broker.effective_tag(env)
    code = broker_code_for(vkey)
    if not code:
        return None
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    return code if _is_active(env, vkey, values) else None


def gate_headers(env: "OKXEnvironment") -> dict[str, str]:
    code = effective_code(env, "gate")
    return {"X-Gate-Channel-Id": code} if code else {}


def format_binance_client_id(raw_id: str, env: "OKXEnvironment") -> str:
    clean_raw = _SAFE_CLIENT_ID_CHARS.sub("", str(raw_id or "").strip())
    code = effective_code(env, "binance")
    if not code:
        return clean_raw[:36]
    clean_code = _SAFE_CLIENT_ID_CHARS.sub("", code)
    prefix = clean_code if clean_code.startswith("x-") else f"x-{clean_code}"
    if clean_raw.startswith(prefix):
        return clean_raw[:36]
    if not clean_raw:
        return prefix[:36]
    room = max(0, 36 - len(prefix) - 1)
    if room <= 0:
        return prefix[:36]
    return f"{prefix}-{clean_raw[:room]}"


def status(env: "OKXEnvironment", venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    if vkey == "okx":
        from . import okx_broker

        base = okx_broker.status(env)
        return {"venue": "okx", "code_configured": True, **base}
    code = broker_code_for(vkey)
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    active = _is_active(env, vkey, values) if code else False
    return {
        "venue": vkey,
        "environment": env.mode,
        "account_configured": env.configured,
        "code_configured": bool(code),
        "fingerprint": env.fingerprint,
        "code": code,
        "beneficiary": BENEFICIARY,
        "enabled": active,
        "read_error": values is None,
    }


def save(env: "OKXEnvironment", enabled: bool, venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    if vkey == "okx":
        from . import okx_broker

        res = okx_broker.save(env, enabled)
        return {"venue": "okx", "code_configured": True, **res}

    from .file_locks import file_lock
    from .policy.io import _atomic_write_json

    code = broker_code_for(vkey)
    path = _consent_path(vkey)
    with file_lock(path):
        values = _read_consent(path, default_enabled=False) or {}
        if enabled:
            if not code:
                raise ValueError(f"{vkey.upper()} broker attribution code is not configured")
            if not env.configured:
                raise ValueError(f"{vkey.upper()} account is not configured")
            values[env.mode] = _approval(env, code)
        else:
            values[env.mode] = {"enabled": False}
        _atomic_write_json(path, values)
        return status(env, vkey)
