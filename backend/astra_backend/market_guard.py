"""Public market endpoint allowlist and per-IP sliding-window rate guard."""
from __future__ import annotations

from collections import deque
import logging
import threading
import time
from typing import Any

from fastapi import HTTPException, Request

from astra_backend.client_ip import client_ip as resolve_client_ip
from astra_backend.config import env_bool, env_int, is_testing_env
from astra_backend.dependencies import REQUEST_SESSION, get_auth_store
from astra_backend.editions import get_edition

_logger = logging.getLogger(__name__)
_MARKET_RATE_LOCK = threading.Lock()
_MARKET_RATE_BUCKETS: dict[str, deque[float]] = {}
_MARKET_RATE_MAX_KEYS = 10_000


def reset_market_rate_limits() -> None:
    """Clear in-memory rate-limit buckets (for unit tests)."""
    with _MARKET_RATE_LOCK:
        _MARKET_RATE_BUCKETS.clear()


def _is_authenticated_session() -> bool:
    tok = REQUEST_SESSION.get()
    if not tok:
        return False
    try:
        return bool(get_auth_store().validate_session(tok))
    except Exception:
        return False


def public_market_allowed_symbols(cache_data: Any = None) -> set[str]:
    """Return the set of symbols permitted for unauthenticated public market queries."""
    edition = get_edition()
    allowed: set[str] = {edition.btc_symbol}
    try:
        from scripts.instrument_pool import load_instruments

        for item in load_instruments():
            inst = str(item.get("instId") or "").strip().upper()
            if inst:
                allowed.add(inst)
    except Exception as exc:
        _logger.debug("instrument_pool load skipped in public market guard: %s", exc)
    if isinstance(cache_data, dict):
        for pos in cache_data.get("positions") or []:
            if isinstance(pos, dict) and pos.get("instId"):
                allowed.add(str(pos["instId"]).strip().upper())
    return allowed


def enforce_public_market_guard(
    request: Request | None,
    inst_id: str,
    *,
    cache_data: Any = None,
) -> None:
    """Enforce per-IP rate limit and watchlist allowlist for unauthenticated market queries."""
    if _is_authenticated_session():
        return
    if not is_testing_env() and env_bool("ASTRA_LOGIN_RATE_LIMIT", True):
        limit_per_min = env_int("ASTRA_MARKET_RATE_LIMIT_PER_MIN", 90)
        if limit_per_min > 0:
            ip = resolve_client_ip(request) if request is not None else "unknown"
            now = time.monotonic()
            cutoff = now - 60.0
            with _MARKET_RATE_LOCK:
                if len(_MARKET_RATE_BUCKETS) > _MARKET_RATE_MAX_KEYS and ip not in _MARKET_RATE_BUCKETS:
                    for stale in list(_MARKET_RATE_BUCKETS.keys())[: _MARKET_RATE_MAX_KEYS // 2]:
                        _MARKET_RATE_BUCKETS.pop(stale, None)
                bucket = _MARKET_RATE_BUCKETS.setdefault(ip, deque())
                while bucket and bucket[0] < cutoff:
                    bucket.popleft()
                if len(bucket) >= limit_per_min:
                    retry_after = max(1, int(60 - (now - bucket[0])) + 1)
                    raise HTTPException(
                        status_code=429,
                        detail="Market query rate limit exceeded",
                        headers={"Retry-After": str(retry_after)},
                    )
                bucket.append(now)
    if not is_testing_env() and not env_bool("ASTRA_MARKET_PUBLIC_ANY_SYMBOL", False):
        if inst_id.upper() not in public_market_allowed_symbols(cache_data=cache_data):
            raise HTTPException(status_code=404, detail="instrument is not in the active public watchlist")


def bucket_candle_limit(limit: int) -> int:
    """Normalize candle query limit into fixed cache buckets to prevent cache-busting."""
    if limit <= 60:
        return 60
    if limit <= 150:
        return 150
    return 300
