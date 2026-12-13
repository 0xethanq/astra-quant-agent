"""Single source of truth for OKX live/demo credentials used by signed REST."""
from __future__ import annotations
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
import time

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_ENVIRONMENTS = {"demo", "live"}


def _load_dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line: continue
            key, value = line.split("=", 1); values[key.strip()] = value.strip().strip('"').strip("'")
    try:
        from astra_gateway.secrets import load_secrets
        values.update(load_secrets())
    except Exception:
        pass
    # Dynamic project configuration and encrypted secrets override stale inherited process values.
    return {**os.environ, **values}


@dataclass(frozen=True)
class OKXEnvironment:
    mode: str
    api_key: str
    secret_key: str
    passphrase: str
    base_url: str = "https://www.okx.com"
    source: str = "environment"
    venue: str = "okx"

    @property
    def simulated(self) -> bool: return self.mode in ("demo", "testnet", "sandbox")
    @property
    def configured(self) -> bool:
        if self.venue == "okx":
            return bool(self.api_key and self.secret_key and self.passphrase)
        return bool(self.api_key and self.secret_key)
    @property
    def fingerprint(self) -> str:
        seed = f"{self.mode}:{self.api_key}".encode()
        return hashlib.sha256(seed).hexdigest()[:12] if self.api_key else f"{self.mode}-not-configured"
    @property
    def identity(self) -> str: return f"{self.venue}:{self.mode}:{self.fingerprint}"


VenueEnvironment = OKXEnvironment


def _resolve_venue_base_url(venue: str, mode: str, env: Mapping[str, str]) -> str:
    profile_env = "sandbox" if (venue == "gate" and mode == "demo") else mode
    override = str(env.get(f"{venue.upper()}_BASE_URL") or "").strip()
    if profile_env == "live" and override:
        from urllib.parse import urlparse

        parsed = urlparse(override)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{venue.upper()}_BASE_URL 必须是绝对 http(s) URL（当前 {override!r}）")
        return override.rstrip("/")
    try:
        from astra_backend.exchanges import env_profiles

        pinned = env_profiles.pinned_base_url(venue, profile_env)
        if pinned:
            return pinned
        return env_profiles.get_profile(venue, profile_env).urls[0]
    except Exception:
        if venue == "gate":
            return "https://api-testnet.gateapi.io" if mode == "demo" else "https://api.gateio.ws"
        if venue == "binance":
            if mode == "testnet":
                return "https://testnet.binancefuture.com"
            return "https://demo-fapi.binance.com" if mode == "demo" else "https://fapi.binance.com"
        return "https://www.okx.com"


def selected_environment(values: Mapping[str, str] | None = None) -> OKXEnvironment:
    env = dict(_load_dotenv() if values is None else values)
    from astra_backend.editions import get_edition

    edition = get_edition(env if values is not None else None)
    venue = edition.venue
    if venue == "okx":
        legacy_simulated = str(env.get("OKX_IS_SIMULATED", "1")).lower() in {"1", "true", "yes"}
        mode = str(env.get("ASTRA_OKX_ENV") or ("demo" if legacy_simulated else "live")).lower()
        if mode not in ALLOWED_ENVIRONMENTS: mode = "demo"
        prefix = "OKX_DEMO" if mode == "demo" else "OKX_LIVE"
        # A profile is an atomic credential group. A partially entered profile must
        # never borrow individual fields from a different (legacy) identity.
        fields = ("API_KEY", "SECRET_KEY", "PASSPHRASE")
        profile = tuple(str(env.get(f"{prefix}_{field}") or "") for field in fields)
        legacy = tuple(str(env.get(f"OKX_{field}") or "") for field in fields)
        api_key, secret_key, passphrase = profile if any(profile) else legacy
        base_url = str(env.get("OKX_BASE_URL") or "https://www.okx.com").rstrip("/")
        if base_url != "https://www.okx.com": raise ValueError("OKX REST Base URL 只允许 https://www.okx.com")
        return OKXEnvironment(mode, api_key, secret_key, passphrase, base_url, "separate-credentials" if env.get(f"{prefix}_API_KEY") else "legacy-shared-key", venue="okx")

    vupper = venue.upper()
    mode = str(env.get(edition.env_var_name) or env.get("ASTRA_TRADING_ENV") or "demo").strip().lower()
    if mode not in edition.env_modes:
        mode = "demo"
    tier_tag = "LIVE" if mode == "live" else ("TESTNET" if mode == "testnet" else "DEMO")
    prefix = f"{vupper}_{tier_tag}"
    profile = (
        str(env.get(f"{prefix}_API_KEY") or ""),
        str(env.get(f"{prefix}_SECRET_KEY") or ""),
    )
    if not any(profile) and mode == "demo" and venue == "gate":
        sandbox_prefix = f"{vupper}_SANDBOX"
        sandbox_pair = (
            str(env.get(f"{sandbox_prefix}_API_KEY") or ""),
            str(env.get(f"{sandbox_prefix}_SECRET_KEY") or ""),
        )
        if any(sandbox_pair):
            profile = sandbox_pair
    legacy = (
        str(env.get(f"{vupper}_API_KEY") or ""),
        str(env.get(f"{vupper}_SECRET_KEY") or ""),
    )
    api_key, secret_key = profile if any(profile) else legacy
    base_url = _resolve_venue_base_url(venue, mode, env)
    src = "separate-credentials" if env.get(f"{prefix}_API_KEY") else "legacy-shared-key"
    return OKXEnvironment(mode, api_key, secret_key, "", base_url, src, venue=venue)


_FROZEN_ENVIRONMENT: OKXEnvironment | None = None


def freeze_environment(values: Mapping[str, str] | None = None) -> OKXEnvironment:
    """Freeze LIVE/DEMO and credentials for one trading cycle."""
    global _FROZEN_ENVIRONMENT
    _FROZEN_ENVIRONMENT = selected_environment(values)
    return _FROZEN_ENVIRONMENT


def unfreeze_environment() -> None:
    global _FROZEN_ENVIRONMENT
    _FROZEN_ENVIRONMENT = None


def current_environment(values: Mapping[str, str] | None = None) -> OKXEnvironment:
    """The environment the process must use right now: a frozen cycle env wins,
    otherwise the live LIVE/DEMO selection. Signed REST callers must use this
    instead of calling selected_environment() directly."""
    return _FROZEN_ENVIRONMENT or selected_environment(values)


_LAST_BALANCE_EQUITY: dict[str, Any] = {}


def last_balance_equity(max_age_seconds: float = 180.0) -> dict[str, Any] | None:
    """Return the most recently observed account equity/available snapshot from ``balances()``."""
    snap = dict(_LAST_BALANCE_EQUITY)
    if not snap:
        return None
    if max_age_seconds > 0 and (time.time() - float(snap.get("ts") or 0.0)) > max_age_seconds:
        return None
    return snap


def record_balance_equity(rows: Any) -> None:
    """Record account total equity / USDT available balance from a normalized balances() payload."""
    if not isinstance(rows, list) or not rows:
        return
    head = rows[0] if isinstance(rows[0], dict) else {}
    try:
        total_eq = float(head.get("totalEq") or 0.0)
    except (TypeError, ValueError):
        total_eq = 0.0
    usdt_eq = 0.0
    usdt_avail = 0.0
    for d in head.get("details") or []:
        if isinstance(d, dict) and str(d.get("ccy") or "").upper() == "USDT":
            try:
                usdt_eq = float(d.get("eq") or 0.0)
            except (TypeError, ValueError):
                usdt_eq = 0.0
            try:
                usdt_avail = float(d.get("availBal") or 0.0)
            except (TypeError, ValueError):
                usdt_avail = 0.0
            break
    eq = total_eq if total_eq > 0 else usdt_eq
    if eq > 0 or usdt_avail > 0:
        _LAST_BALANCE_EQUITY.clear()
        _LAST_BALANCE_EQUITY.update({
            "ts": time.time(),
            "total_eq": eq,
            "usdt_eq": usdt_eq,
            "usdt_avail": usdt_avail,
        })
