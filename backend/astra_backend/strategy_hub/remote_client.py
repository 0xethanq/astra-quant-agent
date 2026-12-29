"""SSRF-hardened remote catalog & `.astra` URL fetcher with offline fail-soft degradation."""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from astra_backend.config import env_bool
from astra_backend.editions import active_community_hub_url, get_edition, strict_promo_mode
from astra_backend.strategy_hub.schema import MAX_PACKAGE_BYTES

_logger = logging.getLogger(__name__)

_MAX_CATALOG_BYTES = 524_288  # 512 KiB
_CATALOG_CACHE_TTL_SECONDS = 300.0
_OFFICIAL_GITHUB_HOST = "raw.githubusercontent.com"
_OFFICIAL_GITHUB_PREFIX = "/0xethanq/astra-quant-strategies/"
_CATALOG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def remote_hub_enabled() -> bool:
    """Return True only when explicitly enabled via env and NOT in strict promo mode."""
    if strict_promo_mode():
        return False
    return env_bool("ASTRA_STRATEGY_HUB_REMOTE_ENABLED", False)


def allowed_remote_hosts() -> frozenset[str]:
    hub_host = (urlparse(active_community_hub_url()).hostname or "").strip().lower()
    hosts = {_OFFICIAL_GITHUB_HOST}
    if hub_host:
        hosts.add(hub_host)
    return frozenset(hosts)


def _assert_public_ip(ip_text: str) -> None:
    addr = ipaddress.ip_address(ip_text)
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise ValueError(f"Blocked non-public destination IP: {ip_text}")


def validate_remote_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Fail-closed URL validator enforcing HTTPS, allowlisted host, and public-only DNS IPs."""
    url = str(raw_url or "").strip()
    if not url or len(url) > 512:
        raise ValueError("Invalid remote package URL")
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("Only HTTPS URLs are allowed for remote Strategy Hub imports")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URL are forbidden")
    if parsed.port not in (None, 443):
        raise ValueError("Non-443 HTTPS ports are forbidden")

    host = (parsed.hostname or "").strip().lower()
    if not host or host not in allowed_remote_hosts():
        raise ValueError(f"Host {host!r} is not in the trusted Strategy Hub allowlist")
    if host == _OFFICIAL_GITHUB_HOST and not parsed.path.startswith(_OFFICIAL_GITHUB_PREFIX):
        raise ValueError("GitHub raw imports are restricted to 0xethanq/astra-quant-strategies")

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Unable to resolve host {host!r}: {exc}") from exc
        if not infos:
            raise ValueError(f"Host {host!r} resolved to no IP addresses")
        for info in infos:
            ip_str = str(info[4][0])
            _assert_public_ip(ip_str)
    return url


def _http_get_bounded(url: str, *, max_bytes: int, params: dict[str, Any] | None = None) -> bytes:
    timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        with client.stream("GET", url, params=params, headers={"Accept": "application/json"}) as resp:
            if 300 <= resp.status_code < 400:
                raise ValueError("Cross-host HTTP redirects are blocked for security")
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Remote response exceeded maximum size ({max_bytes} bytes)")
                chunks.append(chunk)
            return b"".join(chunks)


def fetch_remote_catalog(
    *,
    kind: str | None = None,
    q: str | None = None,
    sort: str = "popular",
    limit: int = 24,
    offset: int = 0,
    style: str | None = None,
    timeframe: str | None = None,
    risk_tier: str | None = None,
    requires_llm: bool | None = None,
) -> dict[str, Any]:
    """Fetch public catalog from the configured Strategy Hub (fail-soft offline fallback)."""
    if not remote_hub_enabled():
        return {
            "enabled": False,
            "offline": False,
            "hub_url": "",
            "total": 0,
            "items": [],
        }

    hub_url = active_community_hub_url()
    endpoint = f"{hub_url}/api/v1/packages"
    params: dict[str, Any] = {
        "venue": get_edition().venue, "sort": sort, "limit": min(max(1, int(limit)), 50), "offset": offset,
    }
    for key, value in (("kind", kind), ("q", (q or "").strip()[:100]), ("style", style),
                       ("timeframe", timeframe), ("risk_tier", risk_tier)):
        if value:
            params[key] = value
    if requires_llm is not None:
        params["requires_llm"] = str(requires_llm).lower()
    cache_key = f"{endpoint}?{urlencode(params)}"
    now = time.monotonic()
    cached = _CATALOG_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _CATALOG_CACHE_TTL_SECONDS:
        return dict(cached[1])

    try:
        validate_remote_url(endpoint, resolve_dns=True)
        raw = _http_get_bounded(endpoint, max_bytes=_MAX_CATALOG_BYTES, params=params)
        data = json.loads(raw.decode("utf-8"))
        items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else []
        result = {
            "enabled": True,
            "offline": False,
            "hub_url": hub_url,
            "total": int(data.get("total") or len(items)) if isinstance(data, dict) else len(items),
            "items": items,
        }
        if len(_CATALOG_CACHE) >= 64:
            _CATALOG_CACHE.pop(next(iter(_CATALOG_CACHE), ""), None)
        _CATALOG_CACHE[cache_key] = (now, result)
        return dict(result)
    except (ValueError, httpx.HTTPError, json.JSONDecodeError, OSError) as exc:
        _logger.warning("Remote Strategy Hub catalog unavailable (degrading offline): %s", exc)
        return {
            "enabled": True,
            "offline": True,
            "hub_url": hub_url,
            "error": str(exc),
            "total": 0,
            "items": [],
        }


def fetch_remote_package_json(raw_url: str) -> dict[str, Any]:
    """Download a remote `.astra` JSON package after strict SSRF & size checks."""
    if not remote_hub_enabled():
        raise ValueError(
            "Remote Strategy Hub import is disabled (set ASTRA_STRATEGY_HUB_REMOTE_ENABLED=1 "
            "with ASTRA_STRICT_PROMO_MODE=0 to enable)"
        )
    url = validate_remote_url(raw_url, resolve_dns=True)
    raw = _http_get_bounded(url, max_bytes=MAX_PACKAGE_BYTES)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Remote file is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Remote `.astra` payload must be a JSON object")
    return parsed
