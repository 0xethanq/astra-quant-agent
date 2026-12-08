"""Gate.io V4 USDT-settled perpetual futures adapter (edition-scoped)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional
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
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1H": "1h",
    "4H": "4h",
    "8H": "8h",
    "1D": "1d",
    "1W": "7d",
}

# Gate price_order rule: 1 = price >= trigger, 2 = price <= trigger
RULE_ABOVE, RULE_BELOW = 1, 2

AUTO_SIZE_CLOSE_LONG = "close_long"
AUTO_SIZE_CLOSE_SHORT = "close_short"
POSITION_MODES = ("single", "dual", "dual_plus")


def interpret_position_mode(account_payload: Any) -> str:
    """Resolve Gate futures position mode from read-only account payload."""
    if not isinstance(account_payload, dict):
        return "unknown"
    raw = account_payload.get("raw") if isinstance(account_payload.get("raw"), dict) else account_payload
    explicit = str(raw.get("position_mode") or "").strip().lower()
    if explicit in POSITION_MODES:
        return explicit
    dual = raw.get("in_dual_mode", raw.get("enable_new_dual_mode"))
    if isinstance(dual, bool):
        return "dual" if dual else "single"
    if isinstance(dual, str) and dual.strip().lower() in ("true", "false"):
        return "dual" if dual.strip().lower() == "true" else "single"
    return "unknown"


class GateAPIError(RuntimeError):
    """Gate V4 private API business error."""

    def __init__(self, label: str, message: str, status: int = 0):
        super().__init__(f"Gate {label or '--'}: {message or 'request failed'}")
        self.label = str(label or "")
        self.status = status


def format_gate_order_text(value: str) -> str:
    """Keep valid IDs stable and encode other IDs deterministically for Gate."""
    suffix = value.removeprefix("t-")
    if re.fullmatch(r"[0-9A-Za-z_.-]{1,28}", suffix):
        return f"t-{suffix}"
    prefix = re.sub(r"[^0-9A-Za-z_.-]", "", suffix)[:11]
    digest = hashlib.sha256(value.encode()).hexdigest()[:16]
    return f"t-{prefix}-{digest}"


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
    if os.environ.get("ASTRA_TESTING") == "1" or delay <= 0:
        return
    time.sleep(delay)


class GateAdapter(BaseExchangeAdapter):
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
            except (KeyError, ValueError, TypeError):
                continue
        out.sort(key=lambda r: r[0])
        return out or None

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        c = self.fetch_contract(symbol)
        if c and c.get("funding_rate_indicative") is not None:
            try:
                return float(c["funding_rate_indicative"])
            except (TypeError, ValueError):
                pass
        if c and c.get("funding_rate") is not None:
            try:
                return float(c["funding_rate"])
            except (TypeError, ValueError):
                pass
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
                        except (KeyError, TypeError):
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
        return InstrumentSpec(
            venue="gate",
            inst_id=inst_id,
            base=self.canonical(inst_id),
            tick_size=tick,
            step_size=mult,
            ct_val=mult,
            min_size=float(raw.get("order_size_min") or 1),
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
        if getattr(cur, "venue", "okx") == "gate":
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

    # ------------------------------------------------------------------
    # Private Account & Positions
    # ------------------------------------------------------------------
    def account_snapshot(self, env: Any | None = None) -> Dict[str, Any]:
        data = self.signed_request("GET", "/api/v4/futures/usdt/accounts", env=env)
        if not isinstance(data, dict):
            raise GateAPIError("bad_response", "accounts returned unexpected structure")
        return {
            "venue": "gate",
            "currency": str(data.get("currency") or "USDT"),
            "equity_usdt": float(data.get("total") or 0),
            "available_usdt": float(data.get("available") or 0),
            "position_margin": float(data.get("position_margin") or 0),
            "order_margin": float(data.get("order_margin") or 0),
            "unrealized_pnl": float(data.get("unrealised_pnl") or 0),
            "in_dual_mode": bool(data.get("in_dual_mode")),
            "raw": data,
        }

    def positions(self, env: Any | None = None) -> List[Dict[str, Any]]:
        data = self.signed_request(
            "GET",
            "/api/v4/futures/usdt/positions",
            {"holding": "true"},
            env=env,
        )
        rows = data if isinstance(data, list) else []
        out = []
        for p in rows:
            if not isinstance(p, dict):
                continue
            size = float(p.get("size") or 0)
            if abs(size) < 1e-12:
                continue
            mode = str(p.get("mode") or "").strip().lower()
            side = "long" if mode == "dual_long" else ("short" if mode == "dual_short" else ("long" if size > 0 else "short"))
            _gate_ct_val = float(p.get("quanto_multiplier") or p.get("ct_val") or 0.0)
            _gate_row = {
                "venue": "gate",
                "inst_id": str(p.get("contract") or ""),
                "base": self.canonical(str(p.get("contract") or "")),
                "side": side,
                "size_signed": size,
                "entry_price": float(p.get("entry_price") or 0),
                "mark_price": float(p.get("mark_price") or 0),
                "leverage": float(p.get("leverage") or 0),
                "margin": float(p.get("margin") or p.get("initial_margin") or 0),
                "notional": abs(float(p.get("value") or 0)),
                "margin_mode": str(p.get("margin_mode") or ""),
                "unrealized_pnl": float(p.get("unrealised_pnl") or 0),
                "liq_price": float(p.get("liq_price") or 0) or None,
                "raw": p,
            }
            if _gate_ct_val > 0:
                _gate_row["ct_val"] = _gate_ct_val
            out.append(_gate_row)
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
        return self.signed_request(
            "POST",
            f"/api/v4/futures/usdt/positions/{inst}/leverage",
            params={"leverage": str(int(leverage)), "margin_mode": margin_mode},
            env=env,
        )

    # ------------------------------------------------------------------
    # Private Orders
    # ------------------------------------------------------------------
    def _decimal_amount_allowed(self, symbol: str) -> bool:
        try:
            if not self.capabilities.decimal_amount:
                return False
            spec = self.fetch_instrument_spec(symbol)
            if spec is None:
                return False
            raw_min = (spec.raw or {}).get("order_size_min")
            if raw_min is None:
                return False
            return Decimal(str(raw_min)) < Decimal(1)
        except Exception:
            return False

    def place_order(
        self,
        symbol: str,
        side: str,
        contracts: float,
        price: Optional[float] = None,
        tif: str = "gtc",
        text: str = "",
        amount: Optional[str] = None,
        reduce_only: bool = False,
        *,
        auto_size: Optional[str] = None,
        close: bool = False,
        tp_trigger_price: Optional[str] = None,
        sl_trigger_price: Optional[str] = None,
        env: Any | None = None,
    ) -> Dict[str, Any]:
        inst = self.native_symbol(symbol)
        long_side = str(side).lower() in ("long", "buy", "b")
        order: Dict[str, Any] = {
            "contract": inst,
            "price": "0" if price is None else str(price),
            "tif": "ioc" if price is None else tif,
            "text": format_gate_order_text(text) if text else f"t-astra{int(time.time() * 1000) % 100000000}",
        }
        if reduce_only:
            order["reduce_only"] = True
        if close:
            order["close"] = True
        if auto_size:
            order["auto_size"] = auto_size
        if not close and not auto_size:
            if amount is not None and str(amount).strip() != "":
                amt = Decimal(str(amount).strip())
                if amt <= 0:
                    raise ExchangeCapabilityError("amount must be positive")
                if not self._decimal_amount_allowed(symbol):
                    raise ExchangeCapabilityError(
                        f"Gate {inst} decimal amount is not allowed for this contract spec"
                    )
                order["amount"] = str(amt if long_side else -amt)
            else:
                n = int(round(abs(contracts)))
                if n <= 0:
                    raise ExchangeCapabilityError("contracts must be a positive integer")
                order["size"] = n if long_side else -n
        elif "size" not in order and (close or auto_size):
            order["size"] = 0

        if not (reduce_only or close or auto_size):
            if tp_trigger_price:
                order["tpsl_tp_trigger_price"] = tp_trigger_price
            if sl_trigger_price:
                order["tpsl_sl_trigger_price"] = sl_trigger_price

        data = self.signed_request(
            "POST",
            "/api/v4/futures/usdt/orders",
            body=order,
            env=env,
            attribute_channel=True,
        )
        if not isinstance(data, dict) or not (data.get("id") or data.get("text")):
            raise GateAPIError("bad_response", f"unexpected order response: {str(data)[:160]}")
        return data

    def amend_order(
        self,
        order_id: Any,
        *,
        price: Optional[str] = None,
        size: Optional[int] = None,
        env: Any | None = None,
    ) -> Any:
        body: Dict[str, Any] = {}
        if price is not None:
            body["price"] = str(price)
        if size is not None:
            body["size"] = int(size)
        return self.signed_request(
            "PUT",
            f"/api/v4/futures/usdt/orders/{order_id}",
            body=body,
            env=env,
            attribute_channel=True,
        )

    def cancel_order(self, symbol: str, order_id: Any, *, env: Any | None = None) -> Any:
        inst = self.native_symbol(symbol)
        if str(order_id).lower() in ("all", "*") or not order_id:
            return self.signed_request(
                "DELETE",
                "/api/v4/futures/usdt/orders",
                params={"contract": inst},
                env=env,
            )
        return self.signed_request(
            "DELETE",
            f"/api/v4/futures/usdt/orders/{order_id}",
            env=env,
        )

    def fetch_order(self, order_id: Any, *, env: Any | None = None) -> Optional[Dict[str, Any]]:
        data = self.signed_request("GET", f"/api/v4/futures/usdt/orders/{order_id}", env=env)
        return data if isinstance(data, dict) else None

    def _normalize_order_item(self, o: Dict[str, Any], default_symbol: str = "") -> Dict[str, Any]:
        item = dict(o)
        sz_val = 0.0
        for k in ("size", "amount"):
            v = o.get(k)
            if v is not None:
                try:
                    sz_val = float(v)
                    if sz_val != 0:
                        break
                except (TypeError, ValueError):
                    pass
        side = "buy" if sz_val > 0 else ("sell" if sz_val < 0 else "")
        contract = str(o.get("contract") or default_symbol or "")
        base = self.canonical(contract) if contract else default_symbol
        item.setdefault("venue", "gate")
        item.setdefault("order_id", str(o.get("id") or ""))
        item.setdefault("side", side)
        item.setdefault("base", base)
        item.setdefault("reduce_only", bool(o.get("is_reduce_only") or o.get("is_close")))
        item["size_signed"] = sz_val
        item["size"] = abs(sz_val)
        return item

    def open_orders(self, *, symbol: Optional[str] = None, env: Any | None = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": "open", "limit": "100"}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        data = self.signed_request("GET", "/api/v4/futures/usdt/orders", params=params, env=env)
        if not isinstance(data, list):
            return []
        return [self._normalize_order_item(o, default_symbol=symbol or "") for o in data if isinstance(o, dict)]

    def fetch_orders_history(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": "finished", "limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        data = self.signed_request("GET", "/api/v4/futures/usdt/orders", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_my_trades(
        self,
        *,
        symbol: Optional[str] = None,
        order_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        if order_id:
            params["order"] = str(order_id)
        data = self.signed_request("GET", "/api/v4/futures/usdt/my_trades", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_position_close(
        self,
        *,
        symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        data = self.signed_request("GET", "/api/v4/futures/usdt/position_close", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def fetch_account_book(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        from_ts: Optional[int] = None,
        to_ts: Optional[int] = None,
        entry_type: Optional[str] = None,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
        if from_ts is not None:
            params["from"] = int(from_ts)
        if to_ts is not None:
            params["to"] = int(to_ts)
        if entry_type:
            params["type"] = entry_type
        data = self.signed_request("GET", "/api/v4/futures/usdt/account_book", params=params, env=env)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    # ------------------------------------------------------------------
    # Price-Triggered Orders (TP/SL)
    # ------------------------------------------------------------------
    @staticmethod
    def trigger_rule(pos_side: str, kind: str) -> int:
        is_long = str(pos_side).lower().startswith("l")
        if kind == "tp":
            return RULE_ABOVE if is_long else RULE_BELOW
        return RULE_BELOW if is_long else RULE_ABOVE

    def detect_position_mode(self, env: Any | None = None) -> str:
        try:
            snap = self.account_snapshot(env=env)
        except Exception:
            return "unknown"
        return interpret_position_mode(snap)

    def fetch_price_orders(
        self,
        symbol: Optional[str] = None,
        *,
        status: str = "open",
        limit: int = 100,
        env: Any | None = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"status": status, "limit": str(limit)}
        if symbol:
            params["contract"] = self.native_symbol(symbol)
        try:
            data = self.signed_request("GET", "/api/v4/futures/usdt/price_orders", params=params, env=env)
            return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
        except GateAPIError as err:
            if "CONTRACT_NOT_FOUND" in str(err) or "not found" in str(err).lower():
                return []
            raise

    def place_price_order(
        self,
        symbol: str,
        pos_side: str,
        *,
        trigger_px: float,
        kind: str,
        expiration: int = 604800,
        price_type: int = 0,
        size: Optional[int] = None,
        position_mode: Optional[str] = None,
        text: str = "",
        env: Any | None = None,
    ) -> Dict[str, Any]:
        inst = self.native_symbol(symbol)
        is_long = str(pos_side).lower().startswith("l")
        rule = self.trigger_rule(pos_side, kind)
        initial: Dict[str, Any] = {
            "contract": inst,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
            "text": text or f"t-astra{kind}{int(time.time() * 1000) % 100000000}",
        }
        if size is not None and int(size) > 0:
            n = int(size)
            initial["size"] = -n if is_long else n
        elif str(position_mode or "").strip().lower() == "dual":
            initial["auto_size"] = AUTO_SIZE_CLOSE_LONG if is_long else AUTO_SIZE_CLOSE_SHORT
        else:
            initial["size"] = 0
            initial["close"] = True

        payload = {
            "initial": initial,
            "trigger": {
                "strategy_type": 0,
                "price_type": int(price_type),
                "price": str(trigger_px),
                "rule": int(rule),
                "expiration": int(expiration),
            },
        }
        try:
            data = self.signed_request(
                "POST",
                "/api/v4/futures/usdt/price_orders",
                body=payload,
                env=env,
                attribute_channel=True,
            )
        except GateAPIError as gerr:
            if (size is None or int(size) <= 0) and (
                "AUTO_INVALID_PARAM_CLOSE" in gerr.label or "dual mode" in str(gerr).lower()
            ):
                initial.pop("close", None)
                initial.pop("size", None)
                initial["auto_size"] = AUTO_SIZE_CLOSE_LONG if is_long else AUTO_SIZE_CLOSE_SHORT
                data = self.signed_request(
                    "POST",
                    "/api/v4/futures/usdt/price_orders",
                    body=payload,
                    env=env,
                    attribute_channel=True,
                )
            else:
                raise
        if not isinstance(data, dict) or not data.get("id"):
            raise GateAPIError("bad_response", f"{kind} price_order missing id: {str(data)[:120]}")
        return data

    def amend_price_order(
        self,
        order_id: Any,
        *,
        trigger_price: Optional[str] = None,
        price_type: Optional[int] = None,
        size: Optional[int] = None,
        amount: Optional[str] = None,
        auto_size: Optional[str] = None,
        close: Optional[bool] = None,
        env: Any | None = None,
    ) -> Any:
        if order_id in (None, ""):
            raise ExchangeCapabilityError("amend_price_order requires order_id")
        if auto_size is not None and auto_size not in (AUTO_SIZE_CLOSE_LONG, AUTO_SIZE_CLOSE_SHORT):
            raise ExchangeCapabilityError(f"invalid auto_size={auto_size!r}")
        body: Dict[str, Any] = {"order_id": str(order_id)}
        if trigger_price is not None:
            body["trigger_price"] = str(Decimal(str(trigger_price)))
        if price_type is not None:
            body["price_type"] = int(price_type)
        if amount is not None and str(amount).strip() != "":
            body["amount"] = str(Decimal(str(amount)))
        elif size is not None:
            body["size"] = int(size)
        if auto_size is not None:
            body["auto_size"] = auto_size
        if close is not None:
            body["close"] = bool(close)
        return self.signed_request(
            "PUT",
            "/api/v4/futures/usdt/price_orders/amend",
            body=body,
            env=env,
            attribute_channel=True,
        )

    def cancel_price_order(self, order_id: Any, *, env: Any | None = None) -> Any:
        return self.signed_request(
            "DELETE",
            f"/api/v4/futures/usdt/price_orders/{order_id}",
            env=env,
        )

    def attach_protective_orders(
        self,
        symbol: str,
        pos_side: str,
        tp_px: Optional[float] = None,
        sl_px: Optional[float] = None,
        expiration: int = 604800,
        price_type: int = 0,
        position_mode: Optional[str] = None,
        size: Optional[int] = None,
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
                data = self.place_price_order(
                    symbol,
                    pos_side,
                    trigger_px=px,
                    kind=kind,
                    expiration=expiration,
                    price_type=price_type,
                    size=size,
                    position_mode=position_mode,
                    env=env,
                )
                placed[kind] = str(data["id"])
        except Exception:
            for oid in placed.values():
                try:
                    self.cancel_price_order(oid, env=env)
                except Exception:
                    pass
            raise
        return placed
