"""Binance USDⓈ-M Perpetual Futures adapter (edition-scoped)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend import broker_attribution
from astra_backend.editions import exchange_http_proxy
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

POSITION_MODES = ("one_way", "hedge")
VALID_DEPTH_LIMITS = (5, 10, 20, 50, 100, 500, 1000)


class BinanceAPIError(RuntimeError):
    """Binance USDⓈ-M private API business or HTTP error."""

    def __init__(self, code: Any, message: str, status: int = 0):
        super().__init__(f"Binance {code if code not in (None, '') else '--'}: {message or 'request failed'}")
        self.code = code
        self.status = status


def interpret_position_mode(payload: Any) -> str:
    """Resolve Binance USDⓈ-M position mode from ``/fapi/v1/positionSide/dual`` payload."""
    if not isinstance(payload, Mapping):
        return "unknown"
    dual = payload.get("dualSidePosition")
    if isinstance(dual, bool):
        return "hedge" if dual else "one_way"
    if isinstance(dual, str) and dual.strip().lower() in ("true", "false"):
        return "hedge" if dual.strip().lower() == "true" else "one_way"
    return "unknown"


def _fmt_decimal(value: Any) -> str:
    """Lossless fixed-point decimal string formatting without scientific notation."""
    if isinstance(value, bool) or value in (None, ""):
        raise ExchangeCapabilityError("numeric value is required")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ExchangeCapabilityError(f"invalid decimal value: {value!r}") from exc
    if not dec.is_finite():
        raise ExchangeCapabilityError(f"non-finite decimal value: {value!r}")
    text = format(dec, "f")
    return text.rstrip("0").rstrip(".") if "." in text else (text or "0")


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
    if os.environ.get("ASTRA_TESTING") == "1" or delay <= 0:
        return
    time.sleep(delay)


def _snap_depth_limit(depth: int) -> int:
    req = max(5, int(depth or 20))
    for limit in VALID_DEPTH_LIMITS:
        if limit >= req:
            return limit
    return 1000


class BinanceAdapter(BaseExchangeAdapter):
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
        except Exception:
            pass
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
    def fetch_exchange_info(self) -> Dict[str, Any]:
        data = self._public_get("/fapi/v1/exchangeInfo", timeout=6.0)
        return data if isinstance(data, dict) else {}

    def fetch_symbol_info(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.native_symbol(symbol)
        info = self.fetch_exchange_info()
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
            except (TypeError, ValueError, IndexError):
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
        if getattr(cur, "venue", "okx") == "binance":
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

    # ------------------------------------------------------------------
    # Position Mode (Read-Only)
    # ------------------------------------------------------------------
    def detect_position_mode(self, env: Any | None = None) -> str:
        """Read-only probe of ``/fapi/v1/positionSide/dual`` (``one_way`` / ``hedge`` / ``unknown``)."""
        try:
            data = self.signed_request("GET", "/fapi/v1/positionSide/dual", env=env)
        except Exception:
            return "unknown"
        return interpret_position_mode(data)

    # ------------------------------------------------------------------
    # Private Account, Positions & Leverage
    # ------------------------------------------------------------------
    def account_snapshot(self, env: Any | None = None) -> Dict[str, Any]:
        try:
            data = self.signed_request("GET", "/fapi/v3/account", env=env)
        except BinanceAPIError as exc:
            if exc.status == 404:
                data = self.signed_request("GET", "/fapi/v2/account", env=env)
            else:
                raise
        if not isinstance(data, dict):
            raise BinanceAPIError("bad_response", "account returned unexpected structure")
        wallet_usdt = float(data.get("totalWalletBalance") or 0.0)
        upl = float(data.get("totalUnrealizedProfit") or 0.0)
        margin_bal = float(data.get("totalMarginBalance") or (wallet_usdt + upl))
        avail_usdt = float(data.get("availableBalance") or 0.0)
        return {
            "venue": "binance",
            "currency": "USDT",
            "equity_usdt": margin_bal,
            "wallet_usdt": wallet_usdt,
            "available_usdt": avail_usdt,
            "unrealized_pnl": upl,
            "raw": data,
        }

    def positions(self, env: Any | None = None, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        try:
            data = self.signed_request("GET", "/fapi/v3/positionRisk", params=params, env=env)
        except BinanceAPIError as exc:
            if exc.status == 404:
                data = self.signed_request("GET", "/fapi/v2/positionRisk", params=params, env=env)
            else:
                raise
        rows = data if isinstance(data, list) else []
        out: List[Dict[str, Any]] = []
        for p in rows:
            if not isinstance(p, dict):
                continue
            amt = float(p.get("positionAmt") or 0.0)
            if abs(amt) < 1e-12:
                continue
            pside_raw = str(p.get("positionSide") or "BOTH").strip().upper()
            if pside_raw in ("LONG", "SHORT"):
                side = pside_raw.lower()
            else:
                side = "long" if amt > 0 else "short"
            sym = str(p.get("symbol") or "")
            margin = float(p.get("positionInitialMargin") or p.get("initialMargin") or p.get("isolatedMargin") or 0.0)
            notional = abs(float(p.get("notional") or 0.0))
            if notional <= 0:
                mark = float(p.get("markPrice") or 0.0)
                notional = abs(amt) * mark
            out.append({
                "venue": "binance",
                "inst_id": sym,
                "base": self.canonical(sym),
                "side": side,
                "position_side": pside_raw,
                "size_signed": amt,
                "amount": abs(amt),
                "entry_price": float(p.get("entryPrice") or 0.0),
                "mark_price": float(p.get("markPrice") or 0.0),
                "leverage": float(p.get("leverage") or 1.0),
                "margin": margin,
                "notional": notional,
                "margin_mode": str(p.get("marginType") or "cross").lower(),
                "unrealized_pnl": float(p.get("unRealizedProfit") or 0.0),
                "liq_price": float(p.get("liquidationPrice") or 0.0) or None,
                "raw": p,
            })
        return out

    def set_leverage(
        self,
        symbol: str,
        leverage: float,
        margin_mode: str = "cross",
        *,
        env: Any | None = None,
    ) -> Any:
        inst = self.native_symbol(symbol)
        target_margin = "ISOLATED" if "isolat" in str(margin_mode or "").lower() else "CROSSED"
        try:
            self.signed_request(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": inst, "marginType": target_margin},
                env=env,
            )
        except BinanceAPIError as exc:
            # -4046: No need to change margin type; -4047: Open orders block mode switch
            if str(exc.code) not in ("-4046", "-4047"):
                raise
        return self.signed_request(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": inst, "leverage": int(leverage)},
            env=env,
        )

    # ------------------------------------------------------------------
    # Private Regular Orders (/fapi/v1/order)
    # ------------------------------------------------------------------
    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: Any,
        price: Optional[float] = None,
        order_type: str = "LIMIT",
        tif: str = "GTC",
        position_side: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id: str = "",
        *,
        result_response: bool = False,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        selected = self._resolve_runtime_env(env)
        inst = self.native_symbol(symbol)
        side_up = "BUY" if str(side).lower() in ("buy", "long", "b") else "SELL"
        otype_up = str(order_type or ("LIMIT" if price is not None else "MARKET")).strip().upper()
        qty_dec = Decimal(str(quantity or 0))
        if qty_dec <= 0:
            raise ExchangeCapabilityError("Binance quantity must be positive")
        raw_cid = str(client_order_id or f"astra{int(time.time() * 1000) % 1000000000}")
        attributed_cid = broker_attribution.format_binance_client_id(raw_cid, selected)

        params: Dict[str, Any] = {
            "symbol": inst,
            "side": side_up,
            "type": otype_up,
            "quantity": _fmt_decimal(qty_dec),
            "newClientOrderId": attributed_cid,
        }
        if result_response:
            params["newOrderRespType"] = "RESULT"
        ps_up = str(position_side or "").strip().upper()
        if ps_up in ("LONG", "SHORT"):
            # Hedge mode uses explicit positionSide and must NOT include reduceOnly
            params["positionSide"] = ps_up
        elif reduce_only:
            params["reduceOnly"] = "true"

        if otype_up != "MARKET":
            if price is None:
                raise ExchangeCapabilityError(f"Binance {otype_up} order requires price")
            params["price"] = _fmt_decimal(price)
            params["timeInForce"] = str(tif or "GTC").strip().upper()

        data = self.signed_request("POST", "/fapi/v1/order", params=params, env=selected)
        if not isinstance(data, dict) or not (data.get("orderId") or data.get("clientOrderId")):
            raise BinanceAPIError("bad_response", f"unexpected order response: {str(data)[:160]}")
        return data

    def amend_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        side: str,
        quantity: Any,
        price: Any,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        inst = self.native_symbol(symbol)
        params: Dict[str, Any] = {
            "symbol": inst,
            "orderId": str(order_id),
            "side": "BUY" if str(side).lower() in ("buy", "long", "b") else "SELL",
            "quantity": _fmt_decimal(quantity),
            "price": _fmt_decimal(price),
        }
        data = self.signed_request("PUT", "/fapi/v1/order", params=params, env=env)
        if not isinstance(data, dict):
            raise BinanceAPIError("bad_response", f"unexpected amend response: {str(data)[:160]}")
        return data

    def cancel_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        client_order_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Any:
        inst = self.native_symbol(symbol)
        if (not order_id or str(order_id).lower() in ("all", "*")) and not client_order_id:
            return self.signed_request("DELETE", "/fapi/v1/allOpenOrders", params={"symbol": inst}, env=env)
        params: Dict[str, Any] = {"symbol": inst}
        if order_id:
            params["orderId"] = str(order_id)
        elif client_order_id:
            params["origClientOrderId"] = str(client_order_id)
        return self.signed_request("DELETE", "/fapi/v1/order", params=params, env=env)

    def fetch_order(
        self,
        symbol: str,
        order_id: Any,
        *,
        client_order_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Optional[Dict[str, Any]]:
        params: Dict[str, Any] = {"symbol": self.native_symbol(symbol)}
        if order_id:
            params["orderId"] = str(order_id)
        elif client_order_id:
            params["origClientOrderId"] = str(client_order_id)
        data = self.signed_request("GET", "/fapi/v1/order", params=params, env=env)
        return data if isinstance(data, dict) else None

    def open_orders(self, *, symbol: Optional[str] = None, env: Any | None = None) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        data = self.signed_request("GET", "/fapi/v1/openOrders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_orders_history(
        self,
        *,
        symbol: str,
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "symbol": self.native_symbol(symbol),
            "limit": min(max(1, int(limit)), 1000),
        }
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/allOrders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_user_trades(
        self,
        *,
        symbol: str,
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "symbol": self.native_symbol(symbol),
            "limit": min(max(1, int(limit)), 1000),
        }
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/userTrades", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_income(
        self,
        *,
        symbol: Optional[str] = None,
        income_type: Optional[str] = None,
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": min(max(1, int(limit)), 1000)}
        if symbol:
            params["symbol"] = self.native_symbol(symbol)
        if income_type:
            params["incomeType"] = str(income_type)
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self.signed_request("GET", "/fapi/v1/income", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    # ------------------------------------------------------------------
    # Private Algo Conditional Orders (/fapi/v1/algoOrder)
    # ------------------------------------------------------------------
    def place_algo_order(
        self,
        symbol: str,
        pos_side: str,
        *,
        trigger_px: float,
        kind: str,
        working_type: str = "MARK_PRICE",
        quantity: Optional[Any] = None,
        position_mode: Optional[str] = None,
        client_algo_id: str = "",
        env: Any | None = None,
    ) -> Dict[str, Any]:
        selected = self._resolve_runtime_env(env)
        inst = self.native_symbol(symbol)
        is_long = str(pos_side).lower().startswith("l")
        close_side = "SELL" if is_long else "BUY"
        order_type = "TAKE_PROFIT_MARKET" if str(kind).lower() == "tp" else "STOP_MARKET"
        raw_cid = str(client_algo_id or f"astra{kind}{int(time.time() * 1000) % 100000000}")
        attributed_cid = broker_attribution.format_binance_client_id(raw_cid, selected)

        params: Dict[str, Any] = {
            "algoType": "CONDITIONAL",
            "symbol": inst,
            "side": close_side,
            "type": order_type,
            "triggerPrice": _fmt_decimal(trigger_px),
            "workingType": str(working_type or "MARK_PRICE").upper(),
            "clientAlgoId": attributed_cid,
        }
        pmode = str(position_mode or "").strip().lower()
        is_hedge = pmode == "hedge"
        if is_hedge:
            params["positionSide"] = "LONG" if is_long else "SHORT"

        if quantity is not None and float(quantity) > 0:
            params["quantity"] = _fmt_decimal(quantity)
            if not is_hedge:
                params["reduceOnly"] = "true"
        else:
            # Full-position protection uses closePosition=true (must NOT combine with quantity or reduceOnly)
            params["closePosition"] = "true"

        data = self.signed_request("POST", "/fapi/v1/algoOrder", params=params, env=selected)
        if not isinstance(data, dict) or not (data.get("algoId") or data.get("clientAlgoId")):
            raise BinanceAPIError("bad_response", f"{kind} algoOrder missing algoId: {str(data)[:120]}")
        return data

    def fetch_open_algo_orders(
        self,
        symbol: Optional[str] = None,
        *,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params = {"symbol": self.native_symbol(symbol)} if symbol else None
        data = self.signed_request("GET", "/fapi/v1/openAlgoOrders", params=params, env=env)
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict) and isinstance(data.get("orders"), list):
            return [row for row in data["orders"] if isinstance(row, dict)]
        return []

    def cancel_algo_order(
        self,
        algo_id: Any,
        *,
        symbol: Optional[str] = None,
        client_algo_id: Optional[str] = None,
        env: Any | None = None,
    ) -> Any:
        params: Dict[str, Any] = {}
        if symbol:
            params["symbol"] = self.native_symbol(symbol)
        if algo_id:
            params["algoId"] = str(algo_id)
        elif client_algo_id:
            params["clientAlgoId"] = str(client_algo_id)
        return self.signed_request("DELETE", "/fapi/v1/algoOrder", params=params, env=env)

    def attach_protective_orders(
        self,
        symbol: str,
        pos_side: str,
        tp_px: Optional[float] = None,
        sl_px: Optional[float] = None,
        working_type: str = "MARK_PRICE",
        position_mode: Optional[str] = None,
        quantity: Optional[Any] = None,
        env: Any | None = None,
    ) -> Dict[str, str]:
        placed: Dict[str, str] = {}
        legs = []
        if tp_px:
            legs.append(("tp", float(tp_px)))
        if sl_px:
            legs.append(("sl", float(sl_px)))
        if not legs:
            raise ExchangeCapabilityError("TP/SL requires at least one leg")
        try:
            for kind, px in legs:
                data = self.place_algo_order(
                    symbol,
                    pos_side,
                    trigger_px=px,
                    kind=kind,
                    working_type=working_type,
                    quantity=quantity,
                    position_mode=position_mode,
                    env=env,
                )
                placed[kind] = str(data.get("algoId") or data.get("clientAlgoId") or "")
        except Exception:
            for aid in placed.values():
                if not aid:
                    continue
                try:
                    self.cancel_algo_order(aid, symbol=symbol, env=env)
                except Exception:
                    pass
            raise
        return placed
