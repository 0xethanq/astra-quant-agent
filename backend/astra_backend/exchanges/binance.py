"""Binance USDⓈ-M Perpetual Futures adapter (edition-scoped)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

_logger = logging.getLogger(__name__)
import time
from typing import Any, Dict, List, Mapping, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.config import is_testing_env
from astra_backend.editions import exchange_http_proxy
from ._binance_trading_mixin import (  # noqa: F401
    BinanceAPIError,
    POSITION_MODES,
    _BinanceTradingMixin,
    _fmt_decimal,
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
    "3m": "3m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1H": "1h",
    "2H": "2h",
    "4H": "4h",
    "6H": "6h",
    "8H": "8h",
    "12H": "12h",
    "1D": "1d",
    "3D": "3d",
    "1W": "1w",
    "1M": "1M",
}

VALID_DEPTH_LIMITS = (5, 10, 20, 50, 100, 500, 1000)


def _normalize_binance_ids(payload: Any) -> Any:
    """Stringify integer IDs (`orderId`, `algoId`, `id`, `tranId`) to guard int64 precision."""
    if isinstance(payload, list):
        return [_normalize_binance_ids(item) for item in payload]
    if isinstance(payload, dict):
        out = dict(payload)
        for key in ("orderId", "algoId", "id", "tranId", "tradeId"):
            val = out.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                out[key] = str(val)
            elif isinstance(val, float) and val.is_integer():
                out[key] = str(int(val))
        if isinstance(out.get("orders"), list):
            out["orders"] = [_normalize_binance_ids(item) for item in out["orders"]]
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


def _snap_depth_limit(depth: int) -> int:
    req = max(5, int(depth or 20))
    for limit in VALID_DEPTH_LIMITS:
        if limit >= req:
            return limit
    return 1000


class BinanceAdapter(_BinanceTradingMixin, BaseExchangeAdapter):
    base_url = "https://fapi.binance.com"
    live_url = "https://fapi.binance.com"
    demo_url = "https://demo-fapi.binance.com"
    test_url = "https://testnet.binancefuture.com"

    def _effective_live_url(self) -> str:
        if self.live_url != type(self).live_url:
            return self.live_url
        try:
            from astra_backend.exchanges import env_profiles

            override = env_profiles.base_url_override("binance", "live")
            if override:
                return override
            pinned = env_profiles.pinned_base_url("binance", "live")
            if pinned:
                return pinned
        except Exception as exc:
            _logger.debug("env_profiles lookup skipped for binance: %s", exc)
        return self.live_url
    capabilities = ExchangeCapabilities(
        venue="binance",
        display_name="Binance USDⓈ-M Perpetual",
        symbol_template="{base}USDT",
        quote="USDT",
        quantity_unit="base_asset",
        signed_size=False,
        adapter_execution_flag="ASTRA_BINANCE_EXECUTION",
        supports_attached_tp_sl=False,
        trigger_price_default="mark",
        max_candle_limit=1500,
        bar_case="lower",
        has_top_trader_ratio=True,
        has_taker_ratio=True,
        supports_account=True,
        supports_orders=True,
        mainland_ip_restricted=True,
        rate_limit_note="Weight-based 2400/min public; 1200/min orders",
        order_id_type="int64_precision_risk",
        native_amend=True,
        decimal_amount=False,
        position_modes=POSITION_MODES,
        entry_ready_position_modes=POSITION_MODES,
        conditional_family="algo_service",
        protection_semantics="Dedicated /fapi/v1/algoOrder CONDITIONAL triggers (STOP_MARKET / TAKE_PROFIT_MARKET) with MARK_PRICE and replace-then-cancel SL ratchet",
    )

    def _proxy_dict(self) -> Optional[Dict[str, str]]:
        proxy = exchange_http_proxy()
        return {"http": proxy, "https": proxy} if proxy else None

    def _interval(self, bar: str) -> str:
        raw = str(bar or "15m").strip()
        if raw in INTERVAL_MAP:
            return INTERVAL_MAP[raw]
        low = raw.lower()
        return INTERVAL_MAP.get(low, low)

    def _public_get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 4.0,
        *,
        use_live_host: bool = False,
    ) -> Any:
        host = (self._effective_live_url() if use_live_host else self.base_url).rstrip("/")
        url = f"{host}{path}"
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

    # ------------------------------------------------------------------
    # Public Market Data
    # ------------------------------------------------------------------
    def fetch_exchange_info(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        cached_info = getattr(self, "_exchange_info_cache", None)
        cached_ts = float(getattr(self, "_exchange_info_ts", 0.0) or 0.0)
        if not force_refresh and isinstance(cached_info, dict) and cached_info and (now - cached_ts) < 600.0:
            return cached_info
        data = self._public_get("/fapi/v1/exchangeInfo", timeout=6.0)
        if isinstance(data, dict) and data:
            self._exchange_info_cache = data
            self._exchange_info_ts = now
            self._exchange_info_by_sym = {
                str(row.get("symbol") or "").upper(): row
                for row in (data.get("symbols") or [])
                if isinstance(row, dict) and row.get("symbol")
            }
            return data
        return cached_info if isinstance(cached_info, dict) else {}

    def fetch_symbol_info(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.native_symbol(symbol)
        info = self.fetch_exchange_info()
        by_sym = getattr(self, "_exchange_info_by_sym", None)
        if isinstance(by_sym, dict) and by_sym:
            return by_sym.get(inst)
        symbols = info.get("symbols") if isinstance(info.get("symbols"), list) else []
        for row in symbols:
            if isinstance(row, dict) and str(row.get("symbol") or "").upper() == inst:
                return row
        return None

    def fetch_tickers(self) -> List[Dict[str, Any]]:
        data = self._public_get("/fapi/v1/ticker/24hr")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_premium_index(self, symbol: Optional[str] = None) -> Any:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        return self._public_get("/fapi/v1/premiumIndex", params=params)

    def fetch_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.native_symbol(symbol)
        t = self._public_get("/fapi/v1/ticker/24hr", {"symbol": inst})
        if not isinstance(t, dict) or not t.get("symbol"):
            return None
        prem = self.fetch_premium_index(inst)
        prem_dict = prem if isinstance(prem, dict) else {}
        book = self._public_get("/fapi/v1/ticker/bookTicker", {"symbol": inst})
        book_dict = book if isinstance(book, dict) else {}
        last = float(t.get("lastPrice") or 0) or None
        mark = float(prem_dict.get("markPrice") or 0) or None
        idx = float(prem_dict.get("indexPrice") or 0) or None
        fr = prem_dict.get("lastFundingRate")
        return {
            "venue": "binance",
            "inst_id": inst,
            "last": last,
            "bid": float(book_dict.get("bidPrice") or 0) or None,
            "ask": float(book_dict.get("askPrice") or 0) or None,
            "mark_price": mark,
            "index_price": idx,
            "open_24h": float(t.get("openPrice") or 0) or None,
            "high_24h": float(t.get("highPrice") or 0) or None,
            "low_24h": float(t.get("lowPrice") or 0) or None,
            "chg_24h_pct": float(t.get("priceChangePercent") or 0),
            "vol_24h_base": float(t.get("volume") or 0),
            "quote_vol_24h": float(t.get("quoteVolume") or 0),
            "funding_rate": float(fr) if fr not in (None, "") else None,
            "ts_ms": int(t.get("closeTime") or int(time.time() * 1000)),
            "raw": t,
        }

    def fetch_candles(
        self,
        symbol: str,
        bar: str = "15m",
        limit: int = 100,
    ) -> Optional[List[List[Any]]]:
        """Ascending ``[[open_time_ms, o, h, l, c, vol, quote_vol], ...]``."""
        rows = self._public_get(
            "/fapi/v1/klines",
            {
                "symbol": self.native_symbol(symbol),
                "interval": self._interval(bar),
                "limit": min(max(1, int(limit)), self.capabilities.max_candle_limit),
            },
        )
        if not isinstance(rows, list) or not rows:
            return None
        out: List[List[Any]] = []
        for k in rows:
            if not isinstance(k, (list, tuple)) or len(k) < 8:
                continue
            try:
                out.append([
                    int(k[0]),
                    str(k[1]),
                    str(k[2]),
                    str(k[3]),
                    str(k[4]),
                    str(k[5]),
                    str(k[7]),
                ])
            except (TypeError, ValueError, IndexError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                continue
        out.sort(key=lambda row: row[0])
        return out or None

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        prem = self.fetch_premium_index(symbol)
        if isinstance(prem, dict) and prem.get("lastFundingRate") not in (None, ""):
            try:
                return float(prem["lastFundingRate"])
            except (TypeError, ValueError):
                return None
        return None

    def fetch_orderbook(self, symbol: str, depth: int = 20) -> Optional[Dict[str, Any]]:
        data = self._public_get(
            "/fapi/v1/depth",
            {"symbol": self.native_symbol(symbol), "limit": _snap_depth_limit(depth)},
        )
        if not isinstance(data, dict):
            return None
        bids = data.get("bids") or []
        asks = data.get("asks") or []
        if not bids and not asks:
            return None
        return {
            "venue": "binance",
            "bids": [[str(lv[0]), str(lv[1])] for lv in bids if isinstance(lv, (list, tuple)) and len(lv) >= 2],
            "asks": [[str(lv[0]), str(lv[1])] for lv in asks if isinstance(lv, (list, tuple)) and len(lv) >= 2],
        }

    def fetch_top_trader_ratio(self, symbol: str) -> Optional[float]:
        rows = self._public_get(
            "/futures/data/topLongShortPositionRatio",
            {"symbol": self.native_symbol(symbol), "period": "1h", "limit": 1},
            use_live_host=True,
        )
        if isinstance(rows, list) and rows:
            try:
                val = rows[-1].get("longShortRatio")
                return float(val) if val not in (None, "") and float(val) > 0 else None
            except (TypeError, ValueError, AttributeError):
                return None
        return None

    def _load_spec(self, inst_id: str) -> Optional[InstrumentSpec]:
        raw = self.fetch_symbol_info(inst_id)
        if not isinstance(raw, dict):
            return None
        filters = {
            str(f.get("filterType") or ""): f
            for f in (raw.get("filters") or [])
            if isinstance(f, dict)
        }
        px_filter = filters.get("PRICE_FILTER") or {}
        lot_filter = filters.get("LOT_SIZE") or {}
        tick = float(px_filter.get("tickSize") or 0.1)
        step = float(lot_filter.get("stepSize") or 0.001)
        min_qty = float(lot_filter.get("minQty") or step or 0.001)
        status_raw = str(raw.get("status") or "").strip().upper()
        return InstrumentSpec(
            venue="binance",
            inst_id=inst_id,
            base=self.canonical(inst_id),
            tick_size=tick,
            step_size=step,
            ct_val=1.0,
            min_size=min_qty,
            max_leverage=0.0,
            status="trading" if status_raw == "TRADING" else status_raw.lower(),
            raw=raw,
        )

    # ------------------------------------------------------------------
    # Private Signing & HTTP
    # ------------------------------------------------------------------
    @staticmethod
    def sign_query(params: Optional[Mapping[str, Any]], secret: str) -> tuple[str, str]:
        """Build clean query string with ``timestamp``/``recvWindow`` and HMAC-SHA256 hex digest."""
        ordered: list[tuple[str, str]] = []
        has_ts = False
        has_recv = False
        for k, v in (params or {}).items():
            if v is None or v == "":
                continue
            key = str(k)
            if isinstance(v, bool):
                val = "true" if v else "false"
            else:
                val = str(v)
            if key == "timestamp":
                has_ts = True
            elif key == "recvWindow":
                has_recv = True
            ordered.append((key, val))
        if not has_recv:
            ordered.append(("recvWindow", "5000"))
        if not has_ts:
            ordered.append(("timestamp", str(int(time.time() * 1000))))
        query_str = urlencode(ordered)
        sig = hmac.new(secret.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return query_str, sig

    def _resolve_runtime_env(self, env: Any | None = None):
        if env is not None:
            return env
        from scripts.okx_runtime import current_environment

        cur = current_environment()
        if (
            getattr(cur, "venue", "okx") == "binance"
            and str(getattr(cur, "mode", "")).strip().lower() == str(self.environment or "demo").strip().lower()
        ):
            return cur
        from .registry import venue_credentials

        ak, sk = venue_credentials("binance", self.environment)
        from scripts.okx_runtime import OKXEnvironment

        return OKXEnvironment(
            mode=self.environment,
            api_key=ak,
            secret_key=sk,
            passphrase="",
            base_url=self.base_url,
            source="registry",
            venue="binance",
        )

    def _keys(self, env: Any | None = None) -> tuple[str, str]:
        selected = self._resolve_runtime_env(env)
        key = str(getattr(selected, "api_key", "") or "").strip()
        secret = str(getattr(selected, "secret_key", "") or "").strip()
        if key and secret:
            return key, secret
        from .registry import venue_credentials

        key, secret = venue_credentials("binance", self.environment)
        if not key or not secret:
            raise ExchangeCapabilityError(
                f"Binance ({self.environment}) 凭证未配置——请在后台「账户接入」录入 API Key / Secret Key"
            )
        return key, secret

    def signed_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        env: Any | None = None,
    ) -> Any:
        selected = self._resolve_runtime_env(env)
        key, secret = self._keys(selected)
        method_upper = method.upper()
        base = str(getattr(selected, "base_url", "") or self.base_url).rstrip("/")
        max_retries = _MAX_READ_RETRIES if method_upper == "GET" else 0

        data: Any = None
        for attempt in range(max_retries + 1):
            query_str, sig = self.sign_query(params, secret)
            full_signed_qs = f"{query_str}&signature={sig}"
            headers: Dict[str, str] = {
                "X-MBX-APIKEY": key,
                "Accept": "application/json",
            }
            if method_upper in ("POST", "PUT", "DELETE"):
                url = f"{base}{path}"
                body_bytes = full_signed_qs.encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                url = f"{base}{path}?{full_signed_qs}"
                body_bytes = None

            req = Request(url, data=body_bytes, headers=headers, method=method_upper)
            try:
                with _open_url(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw) if raw else None
                break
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
                err_code = payload.get("code") if isinstance(payload, dict) else exc.code
                err_msg = (payload.get("msg") if isinstance(payload, dict) else None) or raw[:200] or exc.reason
                raise BinanceAPIError(err_code, str(err_msg), status=exc.code) from exc
            except BinanceAPIError:
                raise
            except Exception as exc:
                if attempt < max_retries:
                    _retry_sleep(_parse_retry_after(None, attempt))
                    continue
                raise BinanceAPIError("network", f"{type(exc).__name__}: {exc}") from exc

        if isinstance(data, dict):
            code = data.get("code")
            if code is not None and str(code).lstrip("-").isdigit() and int(code) < 0:
                raise BinanceAPIError(code, str(data.get("msg") or "request failed"))
        return _normalize_binance_ids(data)
