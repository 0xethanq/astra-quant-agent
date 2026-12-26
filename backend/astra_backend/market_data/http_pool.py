"""Unified Keep-Alive HTTP pool with proxy and market-data health telemetry.

Replaces scattered raw ``urllib.request.urlopen`` calls in factor/news/ingest
workers so every public market data call shares connection pooling, respects
``exchange_http_proxy()``, and reports latency/failures to ``market_data_health``.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter

_logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_POOL_LOCK = threading.Lock()
_SESSIONS: Dict[str, requests.Session] = {}


def _resolve_proxy() -> str:
    try:
        from astra_backend.editions import exchange_http_proxy

        return str(exchange_http_proxy() or "").strip()
    except Exception as exc:
        _logger.debug("Proxy lookup fallback in http_pool: %s", exc)
        return ""


def get_pooled_session(*, proxy_url: Optional[str] = None) -> requests.Session:
    """Return a thread-safe Keep-Alive ``requests.Session`` keyed by proxy URL."""
    proxy = _resolve_proxy() if proxy_url is None else str(proxy_url or "").strip()
    with _POOL_LOCK:
        sess = _SESSIONS.get(proxy)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update(_DEFAULT_HEADERS)
            if proxy:
                sess.proxies = {"http": proxy, "https": proxy}
            _SESSIONS[proxy] = sess
        return sess


def reset_http_pool() -> None:
    """Close and clear pooled sessions (primarily for tests or proxy rotation)."""
    with _POOL_LOCK:
        for sess in _SESSIONS.values():
            try:
                sess.close()
            except Exception as exc:
                _logger.debug("Ignoring session close error: %s", exc)
        _SESSIONS.clear()


def _record_health(venue: str, endpoint: str, ok: bool, latency_ms: float, error: str = "") -> None:
    try:
        from scripts import market_data_health as mdh

        kind = f"{venue}:{endpoint}" if venue else endpoint
        note_call = getattr(mdh, "note_call", None)
        if callable(note_call):
            note_call(kind, float(latency_ms) / 1000.0, ok=ok)
        if not ok and error:
            note_failure = getattr(mdh, "note_failure", None)
            if callable(note_failure):
                note_failure(kind, RuntimeError(error))
    except Exception as exc:
        _logger.debug("Health telemetry record skipped: %s", exc)


def fetch_json(
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 4.0,
    headers: Optional[Dict[str, str]] = None,
    venue: str = "okx",
    endpoint: str = "",
    max_429_retries: int = 2,
    proxy_url: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Optional[Any]:
    """Perform a pooled GET returning decoded JSON, with 429 backoff and health metrics."""
    sess = session or get_pooled_session(proxy_url=proxy_url)
    t0 = time.monotonic()
    last_err = ""
    attempts = max(1, int(max_429_retries) + 1)
    for attempt in range(attempts):
        try:
            resp = sess.get(url, params=params, timeout=timeout, headers=headers)
            if resp.status_code == 429 and attempt < attempts - 1:
                retry_after = 0.0
                try:
                    retry_after = float(resp.headers.get("Retry-After") or 0.0)
                except (TypeError, ValueError):
                    retry_after = 0.0
                time.sleep(min(2.5, max(0.35 * (2 ** attempt), retry_after)))
                continue
            resp.raise_for_status()
            data = resp.json()
            _record_health(venue, endpoint or url, True, (time.monotonic() - t0) * 1000.0)
            return data
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt >= attempts - 1:
                break
    _record_health(venue, endpoint or url, False, (time.monotonic() - t0) * 1000.0, error=last_err)
    return None
