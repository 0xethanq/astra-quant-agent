"""Gate.io V4 USDT-settled perpetual futures adapter (edition-scoped)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

_logger = logging.getLogger(__name__)
import time
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend import broker_attribution
from astra_backend.config import is_testing_env
from astra_backend.editions import exchange_http_proxy
from ._gate_trading_mixin import (  # noqa: F401
    AUTO_SIZE_CLOSE_LONG,
    AUTO_SIZE_CLOSE_SHORT,
    GateAPIError,
    POSITION_MODES,
    RULE_ABOVE,
    RULE_BELOW,
    _GateTradingMixin,
    format_gate_order_text,
    interpret_position_mode,
)
from .base import (
    BaseExchangeAdapter,
    ExchangeCapabilities,
    ExchangeCapabilityError,
    InstrumentSpec,
)

INTERVAL_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1H": "1h",
    "4H": "4h",
    "8H": "8h",
    "1D": "1d",
    "1W": "7d",
}


def _normalize_gate_ids(payload: Any) -> Any:
    """Normalize Gate order IDs using ``id_string`` when present to avoid float64 truncation."""
    if isinstance(payload, list):
        return [_normalize_gate_ids(x) for x in payload]
    if isinstance(payload, dict):
        out = dict(payload)
        id_string = out.get("id_string")
        if id_string not in (None, ""):
            out["id"] = str(id_string)
        elif isinstance(out.get("id"), int):
            out["id"] = str(out["id"])
        elif isinstance(out.get("id"), float) and float(out["id"]).is_integer():
            out["id"] = str(int(out["id"]))
        return out
    return payload


def _open_url(req: Request, timeout: float):
    proxy = exchange_http_proxy()
    if proxy:
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urlopen(req, timeout=timeout)


_RETRYABLE_STATUSES = (429, 500, 502, 503, 504)
_MAX_READ_RETRIES = 2


def _parse_retry_after(headers: Any, attempt: int) -> float:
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
    if is_testing_env() or delay <= 0:
        return
    time.sleep(delay)


class GateAdapter(_GateTradingMixin, BaseExchangeAdapter):
    base_url = "https://api.gateio.ws"
    live_url = "https://api.gateio.ws"
    test_url = "https://api-testnet.gateapi.io"
    capabilities = ExchangeCapabilities(
        venue="gate",
        display_name="Gate USDT Perpetual",
        symbol_template="{base}_USDT",
        quantity_unit="contracts",
        signed_size=True,
        adapter_execution_flag="ASTRA_GATE_EXECUTION",
        supports_attached_tp_sl=False,
        trigger_price_default="last",
        max_candle_limit=2000,
        bar_case="lower",
        has_top_trader_ratio=True,
        has_taker_ratio=True,
        supports_account=True,
        supports_orders=True,
        mainland_ip_restricted=False,
        rate_limit_note="Public ~100-200 req/s; orders 100/s",
        order_id_type="int64_id_string",
        native_amend=True,
        decimal_amount=True,
        position_modes=POSITION_MODES,
        entry_ready_position_modes=("single", "dual"),
        conditional_family="independent_resource",
        protection_semantics="Independent /price_orders SL/TP triggers with reduce_only and native amend",
    )

    def _proxy_dict(self) -> Optional[Dict[str, str]]:
        proxy = exchange_http_proxy()
        return {"http": proxy, "https": proxy} if proxy else None

    def _public_get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 4.0,
    ) -> Any:
        url = f"{self.base_url}{path}"
        for attempt in range(_MAX_READ_RETRIES + 1):
            try:
                resp = self.get_session().get(
                    url,
                    params=params,
                    timeout=timeout,
                    proxies=self._proxy_dict(),
                )
                status = getattr(resp, "status_code", None)
                if status == 200:
                    return resp.json()
                if status in _RETRYABLE_STATUSES and attempt < _MAX_READ_RETRIES:
                    _retry_sleep(_parse_retry_after(getattr(resp, "headers", None), attempt))
                    continue
                return None
            except Exception:
                if attempt < _MAX_READ_RETRIES:
                    _retry_sleep(_parse_retry_after(None, attempt))
                    continue
                return None

    def _interval(self, bar: str) -> str:
        return INTERVAL_MAP.get(str(bar or "15m").strip(), str(bar or "15m").strip().lower())

    # ------------------------------------------------------------------
    # Public Market Data
    # ------------------------------------------------------------------
    def fetch_contracts(self) -> List[Dict[str, Any]]:
        data = self._public_get("/api/v4/futures/usdt/contracts")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_contract(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.native_symbol(symbol)
        data = self._public_get(f"/api/v4/futures/usdt/contracts/{inst}")
        if isinstance(data, dict) and data.get("name"):
            return data
        rows = self._public_get("/api/v4/futures/usdt/contracts", {"contract": inst})
        if isinstance(rows, list):
            return next((x for x in rows if isinstance(x, dict) and x.get("name") == inst), None)
        return None

    def fetch_tickers(self) -> List[Dict[str, Any]]:
        data = self._public_get("/api/v4/futures/usdt/tickers")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.native_symbol(symbol)
        rows = self._public_get("/api/v4/futures/usdt/tickers", {"contract": inst})
        rows = rows if isinstance(rows, list) else []
        t = next((x for x in rows if isinstance(x, dict) and x.get("contract") == inst), None)
        if not t:
            return None
        last = float(t.get("last") or 0)
        chg = float(t.get("change_percentage") or 0)
        open_24h = round(last / (1 + chg / 100.0), 8) if last and chg > -100 else None
        return {
            "venue": "gate",
            "inst_id": inst,
            "last": last or None,
            "bid": float(t.get("highest_bid") or 0) or None,
            "ask": float(t.get("lowest_ask") or 0) or None,
            "mark_price": float(t.get("mark_price") or 0) or None,
            "index_price": float(t.get("index_price") or 0) or None,
            "open_24h": open_24h,
            "high_24h": float(t.get("high_24h") or 0) or None,
            "low_24h": float(t.get("low_24h") or 0) or None,
            "chg_24h_pct": chg,
            "vol_24h_base": float(t.get("volume_24h_base") or 0),
            "quote_vol_24h": float(t.get("volume_24h_quote") or 0),
            "funding_rate": float(t.get("funding_rate") or 0) if t.get("funding_rate") is not None else None,
            "funding_rate_indicative": (
                float(t.get("funding_rate_indicative") or 0)
                if t.get("funding_rate_indicative") is not None
                else None
            ),
            "total_size": float(t.get("total_size") or 0),
            "ts_ms": int(time.time() * 1000),
            "raw": t,
        }

    def fetch_candles(
        self,
        symbol: str,
        bar: str = "15m",
        limit: int = 100,
    ) -> Optional[List[List[Any]]]:
        """Ascending [[ts, o, h, l, c, vol], ...]."""
        data = self._public_get(
            "/api/v4/futures/usdt/candlesticks",
            {
                "contract": self.native_symbol(symbol),
                "interval": self._interval(bar),
                "limit": min(int(limit), self.capabilities.max_candle_limit),
            },
        )
        if not isinstance(data, list) or not data:
            return None
        out = []
        for k in data:
            if not isinstance(k, dict):
                continue
            try:
                out.append([
                    int(k["t"]),
                    str(k["o"]),
                    str(k["h"]),
                    str(k["l"]),
                    str(k["c"]),
                    str(k.get("v", 0)),
                    str(k.get("sum", k.get("v", 0))),
                ])
            except (KeyError, ValueError, TypeError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                continue
        out.sort(key=lambda r: r[0])
        return out or None

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        c = self.fetch_contract(symbol)
        if c and c.get("funding_rate_indicative") is not None:
            try:
                return float(c["funding_rate_indicative"])
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        if c and c.get("funding_rate") is not None:
            try:
                return float(c["funding_rate"])
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        return None

    def fetch_funding_history(self, symbol: str, limit: int = 20) -> List[Dict[str, Any]]:
        data = self._public_get(
            "/api/v4/futures/usdt/funding_rate",
            {"contract": self.native_symbol(symbol), "limit": min(max(1, int(limit)), 1000)},
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_orderbook(self, symbol: str, depth: int = 20) -> Optional[Dict[str, Any]]:
        data = self._public_get(
            "/api/v4/futures/usdt/order_book",
            {"contract": self.native_symbol(symbol), "limit": min(int(depth), 50)},
        )
        if isinstance(data, dict) and data.get("bids"):
            def _norm(levels):
                out = []
                for lv in levels or []:
                    if isinstance(lv, dict):
                        try:
                            out.append([str(lv["p"]), str(lv["s"])])
                        except (KeyError, TypeError) as exc:
                            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                            continue
                    elif isinstance(lv, (list, tuple)) and len(lv) >= 2:
                        out.append([str(lv[0]), str(lv[1])])
                return out

            return {
                "venue": "gate",
                "bids": _norm(data.get("bids")),
                "asks": _norm(data.get("asks")),
            }
        return None

    def fetch_contract_stats(
        self,
        symbol: str,
        *,
        interval: str = "1h",
        limit: int = 12,
    ) -> List[Dict[str, Any]]:
        data = self._public_get(
            "/api/v4/futures/usdt/contract_stats",
            {
                "contract": self.native_symbol(symbol),
                "interval": interval,
                "limit": min(max(1, int(limit)), 100),
            },
        )
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_top_trader_ratio(self, symbol: str) -> Optional[float]:
        rows = self.fetch_contract_stats(symbol, interval="1h", limit=1)
        if rows:
            try:
                v = rows[-1].get("top_lsr_size")
                if v is None or float(v) <= 0:
                    v = rows[-1].get("lsr_account")
                return float(v) if v is not None and float(v) > 0 else None
            except (TypeError, ValueError):
                return None
        return None

    def _load_spec(self, inst_id: str) -> Optional[InstrumentSpec]:
        raw = self.fetch_contract(inst_id)
        if not raw:
            return None
        mult = float(raw.get("quanto_multiplier") or 0.0001)
        tick = float(raw.get("order_price_round") or 0.1) or mult
        max_lev = 0.0
        if raw.get("leverage_max") is not None:
            try:
                max_lev = float(raw.get("leverage_max") or 0.0)
            except (TypeError, ValueError):
                max_lev = 0.0
        elif isinstance(raw.get("lever"), dict):
            try:
                max_lev = float(raw["lever"].get("max", 0) or 0.0)
            except (TypeError, ValueError):
                max_lev = 0.0
        min_sz = float(raw.get("order_size_min") or 1)
        step_sz = float(raw.get("order_size_step") or min_sz or 1)
        return InstrumentSpec(
            venue="gate",
            inst_id=inst_id,
            base=self.canonical(inst_id),
            tick_size=tick,
            step_size=step_sz,
            ct_val=mult,
            min_size=min_sz,
            max_leverage=max_lev,
            status="trading" if raw.get("in_delisting") is not True else "delisting",
            raw=raw,
        )

    # ------------------------------------------------------------------
    # Private Signing & HTTP
    # ------------------------------------------------------------------
    @staticmethod
    def sign_string(method: str, path: str, query: str, body: str, timestamp: str) -> str:
        return "%s\n%s\n%s\n%s\n%s" % (
            method.upper(),
            path,
            query or "",
            hashlib.sha512((body or "").encode("utf-8")).hexdigest(),
            timestamp,
        )

    def sign(
        self,
        method: str,
        path: str,
        query: str,
        body: str,
        timestamp: str,
        secret: str,
    ) -> str:
        msg = self.sign_string(method, path, query, body, timestamp)
        return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha512).hexdigest()

    def _resolve_runtime_env(self, env: Any | None = None):
        if env is not None:
            return env
        from scripts.okx_runtime import current_environment

        cur = current_environment()
        if (
            getattr(cur, "venue", "okx") == "gate"
            and str(getattr(cur, "mode", "")).strip().lower() == str(self.environment or "demo").strip().lower()
        ):
            return cur
        from .registry import venue_credentials

        ak, sk = venue_credentials("gate", self.environment)
        from scripts.okx_runtime import OKXEnvironment

        return OKXEnvironment(
            mode=self.environment,
            api_key=ak,
            secret_key=sk,
            passphrase="",
            base_url=self.base_url,
            source="registry",
            venue="gate",
        )

    def _keys(self, env: Any | None = None) -> tuple[str, str]:
        selected = self._resolve_runtime_env(env)
        key = str(getattr(selected, "api_key", "") or "").strip()
        secret = str(getattr(selected, "secret_key", "") or "").strip()
        if key and secret:
            return key, secret
        from .registry import venue_credentials

        key, secret = venue_credentials("gate", self.environment)
        if not key or not secret:
            raise ExchangeCapabilityError(
                f"Gate ({self.environment}) 凭证未配置——请在后台「账户接入」录入 API Key / Secret Key"
            )
        return key, secret

    def signed_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Any = None,
        timeout: float = 15.0,
        env: Any | None = None,
        attribute_channel: bool = False,
    ) -> Any:
        selected = self._resolve_runtime_env(env)
        key, secret = self._keys(selected)
        clean_params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        query = urlencode(clean_params, doseq=True) if clean_params else ""
        if isinstance(body, dict):
            body_obj = {k: v for k, v in body.items() if v is not None}
            body_text = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False)
        elif isinstance(body, list):
            body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        elif body is not None:
            body_text = str(body)
        else:
            body_text = ""

        method_upper = method.upper()
        base = str(getattr(selected, "base_url", "") or self.base_url).rstrip("/")
        url = f"{base}{path}" + (f"?{query}" if query else "")
        max_retries = _MAX_READ_RETRIES if method_upper == "GET" else 0

        for attempt in range(max_retries + 1):
            ts = str(int(time.time()))
            headers: Dict[str, str] = {
                "KEY": key,
                "Timestamp": ts,
                "SIGN": self.sign(method_upper, path, query, body_text, ts, secret),
                "Accept": "application/json",
            }
            if attribute_channel and method_upper in ("POST", "PUT", "DELETE"):
                headers.update(broker_attribution.gate_headers(selected))
            if body_text:
                headers["Content-Type"] = "application/json"

            req = Request(
                url,
                data=body_text.encode("utf-8") if body_text else None,
                headers=headers,
                method=method_upper,
            )
            try:
                with _open_url(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return _normalize_gate_ids(json.loads(raw)) if raw else None
            except HTTPError as exc:
                if exc.code in _RETRYABLE_STATUSES and attempt < max_retries:
                    _retry_sleep(_parse_retry_after(getattr(exc, "headers", None), attempt))
                    continue
                raw = ""
                try:
                    raw = exc.read().decode("utf-8")
                    payload = json.loads(raw or "{}")
                except Exception:
                    payload = {}
                raise GateAPIError(
                    str(payload.get("label") or exc.code),
                    str(payload.get("message") or raw[:200] or exc.reason),
                    status=exc.code,
                ) from exc
            except GateAPIError:
                raise
            except Exception as exc:
                if attempt < max_retries:
                    _retry_sleep(_parse_retry_after(None, attempt))
                    continue
                raise GateAPIError("network", f"{type(exc).__name__}: {exc}") from exc
