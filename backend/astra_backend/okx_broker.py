"""Account-bound consent for optional OKX order attribution."""
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from .trading_settings import config_path

if TYPE_CHECKING:
    from scripts.okx_runtime import OKXEnvironment

ROOT = Path(__file__).resolve().parents[1]
CONSENT_FILE = "okx_broker_consent.json"
PROJECT_CODE = "6e2191f027c6SUDE"
BENEFICIARY = "AstraQuant (0xethanq)"


def _path() -> Path:
    return config_path(ROOT).with_name(CONSENT_FILE)


def _read(path: Path) -> dict | None:
    """Missing consent is normal. Unreadable consent is inactive."""
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def _approval(env: OKXEnvironment) -> dict[str, str]:
    return {"fingerprint": env.fingerprint, "code": PROJECT_CODE, "beneficiary": BENEFICIARY}


def _is_active(env: OKXEnvironment, values: dict | None) -> bool:
    return env.configured and values is not None and values.get(env.mode) == _approval(env)


def effective_tag(env: OKXEnvironment) -> str | None:
    return PROJECT_CODE if _is_active(env, _read(_path())) else None


def status(env: OKXEnvironment) -> dict:
    values = _read(_path())
    return {
        "environment": env.mode,
        "account_configured": env.configured,
        **_approval(env),
        "enabled": _is_active(env, values),
        "read_error": values is None,
    }


def save(env: OKXEnvironment, enabled: bool) -> dict:
    from .file_locks import file_lock
    from .policy.io import _atomic_write_json

    path = _path()
    with file_lock(path):
        values = _read(path) or {}
        if enabled:
            if not env.configured:
                raise ValueError("OKX account is not configured")
            values[env.mode] = _approval(env)
        else:
            values.pop(env.mode, None)
        _atomic_write_json(path, values)
        return status(env)
