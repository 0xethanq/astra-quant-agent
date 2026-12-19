"""Small native OKX REST client; public endpoints work without credentials."""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.config import is_testing_env
from astra_backend.editions import exchange_http_proxy
from scripts import okx_rest
from scripts.okx_runtime import OKXEnvironment, current_environment

OKX_HOSTS = ("https://www.okx.com", "https://aws.okx.com")
_PUBLIC_ALLOWLIST = frozenset({
    "/api/v5/market/ticker",
    "/api/v5/market/candles",
    "/api/v5/public/instruments",
})
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_PUBLIC_RETRIES_PER_HOST = 1


def _open_url(req: Request, timeout: float = 10.0) -> Any:
    """Open HTTP request, routing through exchange_http_proxy() when configured."""
    proxy = exchange_http_proxy()
    if proxy:
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urlopen(req, timeout=timeout)


def _parse_retry_after(headers: Any, attempt: int) -> float:
    """Parse numeric Retry-After header clamped to [0, 5]s, else exponential backoff."""
    default = 0.25 * (2 ** attempt)
    if headers is None:
        return default
    try:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
        if raw is None:
            return default
        return max(0.0, min(5.0, float(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _retry_sleep(delay: float) -> None:
    """Sleep between retries unless running under ASTRA_TESTING=1."""
    if is_testing_env() or delay <= 0:
        return
    time.sleep(delay)


class OKXClient:
    def __init__(self) -> None:
        self.base_url = OKX_HOSTS[0]

    def _candidate_hosts(self) -> tuple[str, ...]:
        primary = (self.base_url or OKX_HOSTS[0]).rstrip("/")
        if primary == OKX_HOSTS[0]:
            return OKX_HOSTS
        return (primary,)

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        # Only these public reads may use the unsigned transport. Every other
        # path goes through the single fail-closed private transport.
        if method.upper() != "GET" or path not in _PUBLIC_ALLOWLIST:
            return okx_rest.request(method, path, params, env=current_environment())
        params = params or {}
        query = urlencode(params)
        request_path = path + (f"?{query}" if query else "")
        headers = {"User-Agent": "ASTRA-Standalone/6.6.2"}

        last_err: Exception | None = None
        for host in self._candidate_hosts():
            url = f"{host}{request_path}"
            for attempt in range(_MAX_PUBLIC_RETRIES_PER_HOST + 1):
                req = Request(url, headers=headers, method="GET")
                try:
                    with _open_url(req, timeout=10.0) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                except HTTPError as exc:
                    if exc.code in _RETRYABLE_STATUSES:
                        last_err = exc
                        if attempt < _MAX_PUBLIC_RETRIES_PER_HOST:
                            _retry_sleep(_parse_retry_after(exc.headers, attempt))
                            continue
                        break
                    raise
                except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    last_err = exc
                    break

                if payload.get("code") not in (None, "0", 0):
                    raise RuntimeError(payload.get("msg", "OKX request failed"))
                return payload.get("data", payload)

        if last_err is not None:
            raise last_err
        raise RuntimeError("OKX public request failed")

    def ticker(self, inst_id: str) -> Any:
        return self._request("GET", "/api/v5/market/ticker", {"instId": inst_id})

    def candles(self, inst_id: str, bar: str = "1H", limit: int = 100) -> Any:
        return self._request("GET", "/api/v5/market/candles", {"instId": inst_id, "bar": bar, "limit": limit})

    def instruments(self, inst_type: str = "SWAP", inst_id: str | None = None) -> Any:
        params = {"instType": inst_type}
        if inst_id:
            params["instId"] = inst_id
        return self._request("GET", "/api/v5/public/instruments", params)

    def balance(self, *, env: OKXEnvironment | None = None) -> Any:
        return okx_rest.balances(env=env or current_environment())

    def positions(self, *, env: OKXEnvironment | None = None) -> Any:
        return okx_rest.positions(env=env or current_environment())

    def close_position(self, inst_id: str, pos_side: str, *, env: OKXEnvironment | None = None) -> Any:
        if pos_side not in {"long", "short"}:
            raise ValueError("pos_side must be long or short")
        return okx_rest.close_position(inst_id, pos_side, env=env or current_environment())
