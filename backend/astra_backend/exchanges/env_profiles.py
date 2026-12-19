"""(venue, environment) -> 端点环境 profile（edition-scoped）。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.config import env_str
from astra_backend.editions import exchange_http_proxy, get_edition
from .base import ExchangeCapabilityError
import logging
_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
PROFILE_FILE = ROOT / "data" / "venue_env_profile.json"
PROBE_PATH = "/api/v4/futures/usdt/contracts"
PROBE_TIMEOUT_SECONDS = 4.0


@dataclass(frozen=True)
class EnvProfile:
    venue: str
    environment: str                 # live | demo | testnet | sandbox
    urls: Tuple[str, ...]            # 候选域列表（长度 > 1 时需要择优探测）
    simulated_trading: bool = False  # OKX demo 同域头开关

    @property
    def needs_probe(self) -> bool:
        return len(self.urls) > 1


PROFILES: Dict[Tuple[str, str], EnvProfile] = {
    ("okx", "live"): EnvProfile("okx", "live", ("https://www.okx.com",)),
    ("okx", "demo"): EnvProfile("okx", "demo", ("https://www.okx.com",), simulated_trading=True),
}

_EDITION_PROFILES: Dict[Tuple[str, str], EnvProfile] = {
    ("gate", "live"): EnvProfile("gate", "live", ("https://api.gateio.ws",)),
    ("gate", "sandbox"): EnvProfile(
        "gate",
        "sandbox",
        (
            "https://api-testnet.gateapi.io",
            "https://fx-api-testnet.gateio.ws",
        ),
    ),
    ("binance", "live"): EnvProfile("binance", "live", ("https://fapi.binance.com",)),
    ("binance", "demo"): EnvProfile("binance", "demo", ("https://demo-fapi.binance.com",)),
    ("binance", "testnet"): EnvProfile("binance", "testnet", ("https://testnet.binancefuture.com",)),
}

#: ASTRA_{VENUE}_TESTNET=1 旧布尔开关 -> 沙盒档映射（OKX 无旧沙盒档）。
LEGACY_FLAG_ENV: Dict[str, str] = {}
_EDITION_LEGACY_FLAG_ENV: Dict[str, str] = {"gate": "sandbox", "binance": "demo"}

_TRUE = ("1", "true", "yes", "on")


def _active_profiles() -> Dict[Tuple[str, str], EnvProfile]:
    active_venue = get_edition().venue
    if active_venue == "okx":
        return PROFILES
    return {k: v for k, v in _EDITION_PROFILES.items() if k[0] == active_venue}


def has_env(venue: str, environment: str) -> bool:
    vkey = str(venue).lower()
    ekey = str(environment).lower()
    profiles = _active_profiles()
    if (vkey, ekey) in profiles:
        return True
    from .identity import is_sandbox_environment
    if is_sandbox_environment(ekey):
        return any((vkey, candidate) in profiles for candidate in ("demo", "sandbox", "testnet"))
    return False


def get_profile(venue: str, environment: str) -> EnvProfile:
    vkey = str(venue).lower()
    ekey = str(environment).lower()
    profiles = _active_profiles()
    prof = profiles.get((vkey, ekey))
    if prof is None:
        from .identity import is_sandbox_environment
        if is_sandbox_environment(ekey):
            for candidate in ("demo", "sandbox", "testnet"):
                if (vkey, candidate) in profiles:
                    return profiles[(vkey, candidate)]
        raise ExchangeCapabilityError(
            f"未知环境档 venue={venue!r} environment={environment!r}"
            f"，可用: {sorted(profiles)}")
    return prof


def environments_of(venue: str) -> List[str]:
    profiles = _active_profiles()
    return sorted(env for (v, env) in profiles if v == str(venue).lower())


def _probe_candidate(url: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> Optional[int]:
    """Return latency in ms for a reachable read-only public endpoint, or None."""
    t0 = time.monotonic()
    try:
        req = Request(
            url + PROBE_PATH,
            headers={
                "User-Agent": "ASTRA-env-profile-probe/1.0",
                "Accept": "application/json",
            },
            method="GET",
        )
        proxy = exchange_http_proxy()
        if proxy:
            opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
            ctx = opener.open(req, timeout=timeout)
        else:
            ctx = urlopen(req, timeout=timeout)
        with ctx as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            resp.read(2048)
        return max(1, round((time.monotonic() - t0) * 1000))
    except Exception:
        return None


def _load_persisted() -> Dict:
    try:
        if PROFILE_FILE.exists():
            data = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    return {}


def _persist(venue: str, environment: str, base_url: str, evidence: Dict[str, Optional[int]]) -> None:
    doc = _load_persisted()
    doc.setdefault(str(venue).lower(), {})[str(environment).lower()] = {
        "base_url": base_url,
        "probed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "evidence_ms": evidence,
    }
    tmp = Path(str(PROFILE_FILE) + ".tmp")
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, PROFILE_FILE)
    except Exception:
        try:
            tmp.unlink()
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


_VENUE_BASE_URL_ENV: Dict[str, str] = {
    "binance": "BINANCE_BASE_URL",
    "gate": "GATE_BASE_URL",
}


def base_url_override(venue: str, environment: str) -> Optional[str]:
    """Operator-declared live REST endpoint (self-hosted mirrors / restricted regions).

    Only applies to the ``live`` environment: sandbox endpoints must stay on the
    exchange-operated hosts so demo/testnet credentials never hit a mirror.
    """
    if str(environment).strip().lower() != "live":
        return None
    env_key = _VENUE_BASE_URL_ENV.get(str(venue).strip().lower())
    if not env_key:
        return None
    raw = env_str(env_key)
    if not raw:
        return None
    from urllib.parse import urlparse
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ExchangeCapabilityError(
            f"{env_key} 必须是绝对 http(s) URL（当前 {raw!r}）")
    return raw.rstrip("/")


def pinned_base_url(venue: str, environment: str) -> Optional[str]:
    prof = get_profile(venue, environment)
    pinned = (
        ((_load_persisted().get(str(prof.venue).lower()) or {}).get(str(prof.environment).lower()) or {})
        .get("base_url")
        or ""
    )
    return pinned if pinned and pinned in prof.urls else None


def resolve_base_url(
    venue: str,
    environment: str,
    probe_fn=None,
    persist: bool = True,
) -> str:
    """(venue, environment) -> 唯一 base_url（多候选则无凭证探测择优并可选持久化）。"""
    prof = get_profile(venue, environment)
    override = base_url_override(prof.venue, prof.environment)
    if override:
        return override
    if not prof.needs_probe:
        return prof.urls[0]
    pinned = pinned_base_url(prof.venue, prof.environment)
    if pinned:
        return pinned
    probe = probe_fn or _probe_candidate
    evidence = {url: probe(url) for url in prof.urls}
    reachable = sorted(((ms, url) for url, ms in evidence.items() if ms is not None))
    if not reachable:
        raise ExchangeCapabilityError(
            f"{venue} {environment} 档全部候选域不可达（fail-closed，禁止回退 live）：{evidence}"
        )
    chosen = reachable[0][1]
    if persist:
        _persist(prof.venue, prof.environment, chosen, evidence)
    return chosen


def legacy_environment_for(venue: str) -> str:
    """ASTRA_{VENUE}_TESTNET 布尔 -> 档位名（无声明档 -> 维持 live 现状）。"""
    vkey = str(venue or "").strip().lower()
    on = env_str(f"ASTRA_{vkey.upper()}_TESTNET", "0").lower() in _TRUE
    if not on:
        return "live"
    flag_map = LEGACY_FLAG_ENV if get_edition().venue == "okx" else _EDITION_LEGACY_FLAG_ENV
    env = flag_map.get(vkey)
    if env and has_env(vkey, env):
        return env
    return "live"
