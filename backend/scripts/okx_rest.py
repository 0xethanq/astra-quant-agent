"""OKX V5 signed REST client with explicit request contracts.

Official reference: https://www.okx.com/docs-v5/en/
- Credentials and environment resolve exclusively through ``scripts.okx_runtime.current_environment()``.
- Private calls fail closed with ``OKXNotConfigured`` before any network request if unconfigured.
- Requests sign ``timestamp + method + request_path + body`` via HMAC-SHA256 Base64 and set
  ``x-simulated-trading: 1`` in demo mode.
- Returns payload ``data`` list; non-zero envelope ``code`` or row ``sCode`` raises ``RuntimeError``.
- Public market data remains in ``scripts/market_data_service.py``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import ssl
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence

from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from astra_backend.okx_broker import effective_tag
from scripts.okx_runtime import (
    OKXEnvironment,
    _LAST_BALANCE_EQUITY,
    current_environment,
    last_balance_equity,
    record_balance_equity as _record_balance_equity,
)


def _venue_delegate():
    from astra_backend.editions import get_edition

    venue = get_edition().venue
    if venue == "gate":
        try:
            from scripts.venues import gate_rest
        except ImportError:
            from venues import gate_rest
        return gate_rest
    if venue == "binance":
        try:
            from scripts.venues import binance_rest
        except ImportError:
            from venues import binance_rest
        return binance_rest
    return None

__all__ = [
    "OKXNotConfigured",
    "request",
    "place_order", "cancel_order", "amend_order", "set_leverage", "close_position",
    "order_details", "pending_orders", "orders_history", "fills",
    "position", "positions", "balances", "bills", "positions_history", "ticker", "funding_rate",
    "place_algo_oco", "cancel_algo_orders", "amend_algo_sl", "pending_algo_orders",
    "last_balance_equity", "_record_balance_equity", "_LAST_BALANCE_EQUITY",
]

_ATTRIBUTED_ORDER_PATHS = frozenset({
    "/api/v5/trade/order",
    "/api/v5/trade/order-algo",
    "/api/v5/trade/close-position",
})
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 20

#: 只对**幂等 GET** 做网络重试。POST（下单/撤单/改单/平仓）绝不自动重试：
#: 网络中断时交易所可能已经受理了请求，盲重试会造成重复成交。
NETWORK_RETRY_ATTEMPTS = 3
NETWORK_RETRY_BACKOFF_SECONDS = 0.4


class OKXNotConfigured(RuntimeError):
    """No static V5 API Key for the selected LIVE/DEMO environment (fail-closed)."""


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _retryable_transport_error(exc: BaseException) -> bool:
    """判定一次失败是否值得对**幂等 GET** 重试。

    业务错误（401/403 等 4xx、OKX 返回码）不重试 —— 重试只会重复同一次拒绝。
    TLS EOF / 连接重置 / 超时 / 429 / 5xx 属于瞬时传输问题，重试有意义。
    """
    if isinstance(exc, HTTPError):
        return exc.code in {429, 500, 502, 503, 504}
    return isinstance(exc, (URLError, TimeoutError, ConnectionError, socket.timeout, ssl.SSLError))


def _open_url(http_request: Request, *, timeout: float):
    from astra_backend.editions import exchange_http_proxy

    proxy = exchange_http_proxy()
    if proxy:
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(http_request, timeout=timeout)
    return urlopen(http_request, timeout=timeout)


def _retry_delay(exc: BaseException, attempt: int) -> float:
    default = NETWORK_RETRY_BACKOFF_SECONDS * (attempt + 1)
    if isinstance(exc, HTTPError):
        headers = getattr(exc, "headers", None)
        raw = headers.get("Retry-After") if headers is not None and hasattr(headers, "get") else None
        if raw is not None:
            try:
                return max(0.0, min(5.0, float(str(raw).strip())))
            except (TypeError, ValueError):
                return default
    return default


def _fmt(value: Any) -> Any:
    """Preserve JSON booleans; render numeric String fields without rounding.

    Decimal.normalize() uses the ambient precision and can round long prices.
    Fixed-point formatting followed by fractional-zero removal is lossless.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (float, Decimal)):
        number = Decimal(repr(value)) if isinstance(value, float) else value
        if not number.is_finite():
            raise ValueError("OKX numeric parameters must be finite")
        text = format(number, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip().lower() in {
        "nan", "snan", "inf", "infinity", "+nan", "-nan", "+inf", "-inf",
        "+infinity", "-infinity",
    }:
        raise ValueError("OKX numeric parameters must be finite")
    return value


_BOOLEAN_FIELDS = {"reduceOnly", "cxlOnClosePos", "autoCxl", "cxlOnFail",
                   "banAmend", "prohibitSlippage"}
_PRICE_FIELDS = {"px", "newPx", "tpTriggerPx", "slTriggerPx", "tpOrdPx", "slOrdPx",
                 "newTpTriggerPx", "newSlTriggerPx", "newTpOrdPx", "newSlOrdPx",
                 "sz", "newSz", "closeFraction"}


def _validate_params(value: Any) -> None:
    """Validate field types/ranges before signing, including custom attached legs.

    V5 documents price/size as String, flags as Boolean. Zero for *new* TP/SL
    prices deletes the leg; -1 is valid only for a TP/SL execution price.
    This is not a substitute for instrument tick/lot-size or account risk checks.
    """
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_params(item)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if item is None or item == "":
                continue
            if key in _BOOLEAN_FIELDS and not isinstance(item, bool):
                raise ValueError(f"{key} must be a JSON Boolean")
            if key.endswith("TriggerPxType") and item not in {"last", "index", "mark"}:
                raise ValueError(f"{key} must be last, index or mark")
            if key in _PRICE_FIELDS:
                if isinstance(item, bool):
                    raise ValueError(f"{key} must be a finite decimal")
                try:
                    number = Decimal(str(item))
                except Exception as exc:
                    raise ValueError(f"{key} must be a finite decimal") from exc
                if not number.is_finite():
                    raise ValueError(f"{key} must be finite")
                deletion = key.startswith("new") and key not in {"newPx", "newSz"}
                market = key.endswith("OrdPx") and number == -1
                if not market and (number < 0 or (number == 0 and not deletion)):
                    raise ValueError(f"{key} is outside its V5 price/size range")
            _validate_params(item)
        if value.get("cxlOnClosePos") is True and value.get("reduceOnly") is not True:
            raise ValueError("cxlOnClosePos requires reduceOnly=true")


def _required(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


def _validate_attachments(legs: Any, *, amend: bool = False) -> None:
    if legs is None:
        return
    if not isinstance(legs, (list, tuple)):
        raise ValueError("attachAlgoOrds must be an array of objects")
    for leg in legs:
        if not isinstance(leg, Mapping) or not leg:
            raise ValueError("attached leg must be a nonempty object")
        if "tdMode" in leg:
            raise ValueError("tdMode belongs to the parent order, not attachAlgoOrds")
        prefix = "new" if amend else ""
        for side in ("Tp", "Sl"):
            stem = prefix + side if amend else side.lower()
            trigger, price = stem + "TriggerPx", stem + "OrdPx"
            if not amend and trigger in leg and price not in leg:
                raise ValueError(f"{trigger} requires {price}")
        _validate_params(leg)


def _clean(params: Mapping[str, Any] | Sequence[Any] | None) -> Any:
    """Recursively drop empty scalars and format nested values (attachAlgoOrds legs)."""
    if params is None:
        return None
    if isinstance(params, Mapping):
        cleaned = {}
        for key, value in params.items():
            if isinstance(value, (Mapping, list, tuple)):
                nested = _clean(value)
                if nested not in (None, {}, []):
                    cleaned[key] = nested
            elif value not in (None, ""):
                cleaned[key] = _fmt(value)
        return cleaned
    if isinstance(params, (list, tuple)):
        return [row for row in (_clean(item) for item in params) if row not in (None, {}, [])]
    return params


def request(
    method: str,
    path: str,
    params: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    env: OKXEnvironment | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """One signed V5 private request. GET params go into the query string and the
    prehash; POST/list bodies are compact JSON and the prehash. Never falls back
    to the removed CLI."""
    if (vd := _venue_delegate()) is not None:
        return vd.request(method, path, params, env=env, timeout=timeout)
    selected = env or current_environment()
    if not selected.configured:
        raise OKXNotConfigured(
            f"OKX {selected.mode.upper()} API Key 未配置：V5 直签是唯一私有通道（fail-closed，无 CLI 回退）"
        )
    method = method.upper()
    if method == "POST" and path in _ATTRIBUTED_ORDER_PATHS:
        if not isinstance(params, Mapping):
            raise ValueError("OKX order body must be a mapping")
        order = dict(params)
        order.pop("tag", None)
        broker_tag = effective_tag(selected)
        if broker_tag is not None:
            order["tag"] = broker_tag
        params = order
    _validate_params(params)
    payload = _clean(params) or {}
    if method == "GET":
        query = urllib.parse.urlencode({k: str(v).lower() if isinstance(v, bool) else v
                                         for k, v in payload.items()}) if payload else ""
        request_path = path + (f"?{query}" if query else "")
        body_text = ""
    else:
        request_path = path
        body_text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    # 重试只对幂等 GET 生效；POST 的签名与请求各只发一次（见上方常量注释）。
    attempts = NETWORK_RETRY_ATTEMPTS if method == "GET" else 1
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        # 每次尝试重新签名：重试时时间戳必须仍然落在 OKX 的有效窗口内。
        timestamp = _timestamp()
        prehash = timestamp + method + request_path + body_text
        signature = base64.b64encode(
            hmac.new(selected.secret_key.encode(), prehash.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "OK-ACCESS-KEY": selected.api_key,
            "OK-ACCESS-SIGN": signature,
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": selected.passphrase,
        }
        if selected.simulated:
            headers["x-simulated-trading"] = "1"
        http_request = Request(
            selected.base_url + request_path,
            data=body_text.encode("utf-8") if body_text else None,
            headers=headers,
            method=method,
        )
        try:
            with _open_url(http_request, timeout=timeout) as response:
                payload_json = json.loads(response.read().decode("utf-8") or "{}")
            break
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts and _retryable_transport_error(exc):
                time.sleep(_retry_delay(exc, attempt))
                continue
            body_detail = ""
            if isinstance(exc, HTTPError):
                try:
                    raw_err = exc.read().decode("utf-8", errors="replace").strip()
                    if raw_err:
                        body_detail = f" body={raw_err[:240]}"
                except Exception as read_exc:
                    import logging as _logging

                    _logging.getLogger(__name__).debug("Failed to read OKX HTTPError body: %s", read_exc)
            raise RuntimeError(f"OKX V5 网络请求失败：{type(exc).__name__}: {exc}{body_detail}") from exc
    else:  # pragma: no cover - 最后一次尝试必然 break 或 raise
        raise RuntimeError(
            f"OKX V5 网络请求失败：{type(last_exc).__name__}: {last_exc}"
        ) from last_exc
    if not isinstance(payload_json, dict):
        raise RuntimeError("OKX V5 invalid response envelope")
    data = payload_json.get("data") or []
    if not isinstance(data, list):
        data = [data]
    rows = [row for row in data if isinstance(row, dict)]
    failures = [row for row in rows if str(row.get("sCode", "0")) != "0"]
    if failures:
        raise RuntimeError(
            f"OKX {failures[0].get('sCode')}: {failures[0].get('sMsg') or '业务请求失败'}"
        )
    if str(payload_json.get("code", "0")) != "0":
        raise RuntimeError(f"OKX {payload_json.get('code')}: {payload_json.get('msg') or '请求失败'}")
    return rows


# ---------------------------------------------------------------------------
# Trade — regular orders (historical note: replaces the removed CLI "okx swap place/cancel/amend/close")
# ---------------------------------------------------------------------------

def place_order(
    inst_id: str,
    side: str,
    size: Any,
    *,
    pos_side: str | None = None,
    td_mode: str = "cross",
    ord_type: str = "limit",
    px: Any = None,
    cl_ord_id: str | None = None,
    reduce_only: bool | None = None,
    target_adj: Any = None,
    attach_tp: Any = None,
    attach_sl: Any = None,
    attach_tp_ord_px: Any = "-1",
    attach_sl_ord_px: Any = "-1",
    attach_trigger_px_type: str = "mark",
    attach_algo_ords: Sequence[Mapping[str, Any]] | None = None,
    extra: Mapping[str, Any] | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """POST /api/v5/trade/order. ``attach_tp``/``attach_sl`` build the V5
    ``attachAlgoOrds`` array (market execution via px=-1 by default, matching the
    old ``--tpTriggerPx X --tpOrdPx=-1 --slTriggerPx Y --slOrdPx=-1`` CLI flags).
    Callers needing full control pass ``attach_algo_ords``/``extra`` verbatim.
    Result rows carry ``ordId``/``clOrdId``; row ``sCode`` non-zero raises."""
    if (vd := _venue_delegate()) is not None:
        return vd.place_order(
            inst_id, side, size,
            pos_side=pos_side, td_mode=td_mode, ord_type=ord_type, px=px,
            cl_ord_id=cl_ord_id, reduce_only=reduce_only, target_adj=target_adj,
            attach_tp=attach_tp, attach_sl=attach_sl,
            attach_tp_ord_px=attach_tp_ord_px, attach_sl_ord_px=attach_sl_ord_px,
            attach_trigger_px_type=attach_trigger_px_type,
            attach_algo_ords=attach_algo_ords, extra=extra, env=env,
        )
    params: dict[str, Any] = {
        "instId": inst_id,
        "tdMode": td_mode,
        "side": side,
        "ordType": ord_type,
        "sz": size,
    }
    if pos_side:
        params["posSide"] = pos_side
    if px is not None:
        params["px"] = px
    if cl_ord_id:
        params["clOrdId"] = cl_ord_id
    if reduce_only is not None:
        params["reduceOnly"] = reduce_only
    if target_adj is not None:
        params["targetAdj"] = target_adj
    legs = list(attach_algo_ords or [])
    if attach_tp is not None or attach_sl is not None:
        # 触发价类型**显式发送**。
        # 被一根插针打掉"）。`mark` 比"最新成交价"抗插针；要 `last`/`index` 可显式传
        # （`_validate_payload` 校验取值域）。修正路径 `amend_algo_sl(new_*_trigger_px_type=...)`
        # 仍可改类型 —— 那会**改变触发语义**，改的人要清楚。
        leg: dict[str, Any] = {}
        if attach_tp is not None:
            leg["tpTriggerPx"] = attach_tp
            leg["tpOrdPx"] = attach_tp_ord_px
            leg["tpTriggerPxType"] = attach_trigger_px_type
        if attach_sl is not None:
            leg["slTriggerPx"] = attach_sl
            leg["slOrdPx"] = attach_sl_ord_px
            leg["slTriggerPxType"] = attach_trigger_px_type
        legs.append(leg)
    if legs:
        params["attachAlgoOrds"] = legs
    if extra:
        params.update(extra)
    _required(inst_id, "instId")
    _validate_attachments(params.get("attachAlgoOrds"))
    return request("POST", "/api/v5/trade/order", params, env=env)


def cancel_order(inst_id: str, ord_id: str, *, cl_ord_id: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    if (vd := _venue_delegate()) is not None:
        return vd.cancel_order(inst_id, ord_id, cl_ord_id=cl_ord_id, env=env)
    return request("POST", "/api/v5/trade/cancel-order", {"instId": inst_id, "ordId": ord_id, "clOrdId": cl_ord_id}, env=env)


def set_leverage(inst_id: str, lever: Any, *, mgn_mode: str = "cross",
                 pos_side: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    """POST /api/v5/account/set-leverage。

    V5 语义如实：杠杆是**账户级、按 instId+tdMode（双向另分 posSide）**的持久档位，
    不是逐单参数——下单前必须把 AI 裁决的杠杆真正落到档位上，否则保证金占用与
    强平价按账户旧档计算，风险模型与实况脱节。posSide 省略时该 instId 全模式生效
    （官方行为）；返回 data 行含 lever，sCode 非 0 由 request() 统一抛错。
    """
    if (vd := _venue_delegate()) is not None and hasattr(vd, "set_leverage"):
        return vd.set_leverage(inst_id, lever, mgn_mode=mgn_mode, pos_side=pos_side, env=env)
    params: dict[str, Any] = {"instId": inst_id, "lever": str(lever), "mgnMode": mgn_mode}
    if pos_side:
        params["posSide"] = pos_side
    return request("POST", "/api/v5/account/set-leverage", params, env=env)


def amend_order(
    inst_id: str, ord_id: str, *, new_px: Any = None, new_sz: Any = None,
    req_id: str | None = None, req_tx_id: str | None = None,
    attach_algo_ords: Sequence[Mapping[str, Any]] | None = None,
    cxl_on_fail: bool | None = None, env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """V5 amend-order: reqId and attachAlgoOrds (not standalone algo IDs).

    req_tx_id remains a Python compatibility alias only; it is never a wire key.
    Acceptance sCode=0 is not final confirmation: consumers must query status.
    """
    if (vd := _venue_delegate()) is not None:
        if not hasattr(vd, "amend_order"):
            raise RuntimeError("active venue delegate does not support amend_order")
        return vd.amend_order(
            inst_id, ord_id, new_px=new_px, new_sz=new_sz,
            req_id=req_id, req_tx_id=req_tx_id,
            attach_algo_ords=attach_algo_ords, cxl_on_fail=cxl_on_fail, env=env,
        )
    _required(inst_id, "instId")
    _required(ord_id, "ordId")
    if req_id is not None and req_tx_id is not None and req_id != req_tx_id:
        raise ValueError("conflicting reqId aliases")
    _validate_attachments(attach_algo_ords, amend=True)
    return request("POST", "/api/v5/trade/amend-order", {
        "instId": inst_id, "ordId": ord_id, "newPx": new_px, "newSz": new_sz,
        "reqId": req_id if req_id is not None else req_tx_id,
        "attachAlgoOrds": attach_algo_ords, "cxlOnFail": cxl_on_fail,
    }, env=env)


def close_position(
    inst_id: str,
    pos_side: str = "net",
    *,
    td_mode: str = "cross",
    auto_cxl: bool = True,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """Market close of the whole position."""
    if (vd := _venue_delegate()) is not None:
        return vd.close_position(
            inst_id, pos_side=pos_side, td_mode=td_mode,
            auto_cxl=auto_cxl, cl_ord_id=cl_ord_id, env=env,
        )
    return request("POST", "/api/v5/trade/close-position", {
        "instId": inst_id, "mgnMode": td_mode, "posSide": pos_side, "autoCxl": auto_cxl, "clOrdId": cl_ord_id,
    }, env=env)


# ---------------------------------------------------------------------------
# Trade — order queries (historical note: replaces the removed CLI "okx swap orders [--history]")
# ---------------------------------------------------------------------------

def order_details(
    inst_id: str,
    ord_id: str = "",
    *,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> dict[str, Any] | None:
    """Read the actual fill of an acknowledged order by exchange ID or client order ID."""
    if (vd := _venue_delegate()) is not None:
        return vd.order_details(inst_id, ord_id, cl_ord_id=cl_ord_id, env=env)
    params: dict[str, Any] = {"instId": _required(inst_id, "instId")}
    if ord_id:
        params["ordId"] = str(ord_id)
    elif cl_ord_id:
        params["clOrdId"] = str(cl_ord_id)
    else:
        _required(ord_id, "ordId")
    rows = request("GET", "/api/v5/trade/order", params, env=env)
    return rows[0] if rows else None


def pending_orders(inst_id: str | None = None, *, inst_type: str = "SWAP", ord_type: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    if (vd := _venue_delegate()) is not None:
        return vd.pending_orders(inst_id=inst_id, inst_type=inst_type, ord_type=ord_type, env=env)
    return request("GET", "/api/v5/trade/orders-pending", {"instType": inst_type, "instId": inst_id, "ordType": ord_type}, env=env)


def orders_history(*, inst_type: str = "SWAP", inst_id: str | None = None, state: str | None = None,
                   begin: Any = None, end: Any = None, limit: int = 100,
                   after: str | None = None, before: str | None = None,
                   env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    """Last-month filled/partially_filled orders. V5 defaults instType to SPOT,
    hence the explicit SWAP default; for >1 month ranges use orders-history-archive.

    after=更早游标、before=更新游标，均为毫秒时间戳（bills 使用 billId）。
    """
    if (vd := _venue_delegate()) is not None:
        return vd.orders_history(
            inst_type=inst_type, inst_id=inst_id, state=state, begin=begin,
            end=end, limit=limit, after=after, before=before, env=env,
        )
    return request("GET", "/api/v5/trade/orders-history", {
        "instType": inst_type, "instId": inst_id, "state": state, "begin": begin, "end": end,
        "limit": limit, "after": after, "before": before,
    }, env=env)


def fills(*, inst_type: str = "SWAP", inst_id: str | None = None, begin: Any = None, end: Any = None,
          limit: int = 100, env: OKXEnvironment | None = None, order_id: str | None = None,
          after: str | None = None) -> list[dict[str, Any]]:
    """Recent trade fills (V5 keeps ~3 days here; older history via fills-history)."""
    if (vd := _venue_delegate()) is not None:
        return vd.fills(inst_type=inst_type, inst_id=inst_id, begin=begin, end=end, limit=limit, env=env,
                        order_id=order_id, after=after)
    if order_id:
        return request("GET", "/api/v5/trade/fills-history", {
            "instType": inst_type, "instId": inst_id, "ordId": order_id, "after": after, "limit": limit,
        }, env=env)
    return request("GET", "/api/v5/trade/fills", {
        "instType": inst_type, "instId": inst_id, "begin": begin, "end": end, "limit": limit,
    }, env=env)


# ---------------------------------------------------------------------------
# Account (historical note: replaces the removed CLI "okx account positions/balance/bills/positions-history")
# ---------------------------------------------------------------------------

def positions(*, inst_type: str = "SWAP", inst_id: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    if (vd := _venue_delegate()) is not None:
        return vd.positions(inst_type=inst_type, inst_id=inst_id, env=env)
    return request("GET", "/api/v5/account/positions", {"instType": inst_type, "instId": inst_id}, env=env)


def position(inst_id: str, *, inst_type: str = "SWAP", env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    """Single instrument position row (or None). Convenience over ``positions``."""
    if (vd := _venue_delegate()) is not None:
        return vd.position(inst_id, inst_type=inst_type, env=env)
    rows = [row for row in positions(inst_type=inst_type, inst_id=inst_id, env=env) if abs(float(row.get("pos") or 0.0)) > 1e-12]
    return rows[0] if rows else None


def balances(ccy: str | None = None, *, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    if (vd := _venue_delegate()) is not None:
        res = vd.balances(ccy=ccy, env=env)
        _record_balance_equity(res)
        return res
    res = request("GET", "/api/v5/account/balance", {"ccy": ccy}, env=env)
    _record_balance_equity(res)
    return res


def bills(*, inst_type: str | None = None, inst_id: str | None = None, mgn_mode: str | None = None,
          type: str | None = None, ccy: str | None = None, begin: Any = None, end: Any = None,
          limit: int = 100, before: str | None = None, after: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    """Last-7-days bills, one page. after=older billId; before=newer billId.

    These are billId cursors, NOT timestamps; begin/end remain time filters.
    Consumers must paginate/deduplicate and use bills-archive for older ranges.
    """
    if (vd := _venue_delegate()) is not None:
        return vd.bills(
            inst_type=inst_type, inst_id=inst_id, mgn_mode=mgn_mode, type=type,
            ccy=ccy, begin=begin, end=end, limit=limit, before=before, after=after, env=env,
        )
    if not 1 <= limit <= 100:
        raise ValueError("bills limit must be 1..100")
    return request("GET", "/api/v5/account/bills", {
        "instType": inst_type, "instId": inst_id, "mgnMode": mgn_mode, "type": type,
        "ccy": ccy, "begin": begin, "end": end, "limit": limit,
        "before": before, "after": after,
    }, env=env)


def positions_history(*, inst_type: str = "SWAP", inst_id: str | None = None, limit: int = 100,
                      after: str | None = None, before: str | None = None,
                      env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    """查询平仓历史。分页游标 after/before 须传入毫秒时间戳；消费端需按边界重叠分页去重。"""
    if (vd := _venue_delegate()) is not None:
        return vd.positions_history(
            inst_type=inst_type, inst_id=inst_id, limit=limit,
            after=after, before=before, env=env,
        )
    return request("GET", "/api/v5/account/positions-history", {
        "instType": inst_type, "instId": inst_id, "limit": limit,
        "after": after, "before": before,
    }, env=env)


# ---------------------------------------------------------------------------
# Trade — algo / cloud OCO protection (historical note: replaces the removed CLI "okx swap algo place|orders|amend|cancel")
# ---------------------------------------------------------------------------

def place_algo_oco(
    inst_id: str,
    side: str,
    size: Any,
    *,
    pos_side: str,
    td_mode: str = "cross",
    tp_trigger_px: Any,
    sl_trigger_px: Any,
    tp_ord_px: Any = "-1",
    sl_ord_px: Any = "-1",
    reduce_only: bool = True,
    cxl_on_close_pos: bool = True,
    trigger_px_type: str = "mark",
    extra: Mapping[str, Any] | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """POST /api/v5/trade/order-algo with ordType=oco — the cloud TP/SL pair the
    engine ratchets (old ``okx swap algo place --ordType oco --reduceOnly --cxlOnClosePos``)."""
    if (vd := _venue_delegate()) is not None:
        return vd.place_algo_oco(
            inst_id, side, size, pos_side=pos_side, td_mode=td_mode,
            tp_trigger_px=tp_trigger_px, sl_trigger_px=sl_trigger_px,
            tp_ord_px=tp_ord_px, sl_ord_px=sl_ord_px,
            reduce_only=reduce_only, cxl_on_close_pos=cxl_on_close_pos,
            trigger_px_type=trigger_px_type, extra=extra, env=env,
        )
    no_tp = tp_trigger_px in (None, "", 0, "0")
    no_sl = sl_trigger_px in (None, "", 0, "0")
    if no_tp and no_sl:
        raise ValueError("place_algo_oco requires at least one trigger price")
    ord_type = "conditional" if no_tp or no_sl else "oco"
    params: dict[str, Any] = {
        "instId": inst_id, "tdMode": td_mode, "side": side, "posSide": pos_side,
        "ordType": ord_type, "sz": size,
        "tpTriggerPx": tp_trigger_px, "tpOrdPx": tp_ord_px,
        # 与入场附着腿同口径：云端棘轮腿也按标记价触发，
        # 否则"入场腿按 mark、云端腿按交易所默认"会让同一条保护在不同阶段表现不一致。
        "tpTriggerPxType": trigger_px_type,
        "slTriggerPx": sl_trigger_px, "slOrdPx": sl_ord_px,
        "slTriggerPxType": trigger_px_type,
        "reduceOnly": reduce_only, "cxlOnClosePos": cxl_on_close_pos,
    }
    for prefix, missing in (("tp", no_tp), ("sl", no_sl)):
        if missing:
            for suffix in ("TriggerPx", "OrdPx", "TriggerPxType"):
                params.pop(prefix + suffix)
    if extra:
        params.update(extra)
    _required(params.get("instId"), "instId")
    if params.get("ordType") != ord_type:
        raise ValueError(f"place_algo_oco requires ordType={ord_type}")
    return request("POST", "/api/v5/trade/order-algo", params, env=env)


def cancel_algo_orders(
    algo_ids: Sequence[str | Mapping[str, Any]] | str, *, inst_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """V5 cancel-algos: ARRAY of 1..10 {instId, algoId|algoClOrdId} objects.

    Bare IDs require inst_id. Never guess a product from instType or silently
    split batches (partial success needs explicit caller reconciliation).
    """
    if (vd := _venue_delegate()) is not None:
        return vd.cancel_algo_orders(algo_ids, inst_id=inst_id, env=env)
    ids = [algo_ids] if isinstance(algo_ids, str) else list(algo_ids)
    if not 1 <= len(ids) <= 10:
        raise ValueError("cancel-algos requires 1..10 orders per request")
    body = []
    for item in ids:
        if isinstance(item, Mapping):
            row = {k: item[k] for k in ("instId", "algoId", "algoClOrdId") if k in item}
            if inst_id and row.get("instId", inst_id) != inst_id:
                raise ValueError("conflicting instId")
            row.setdefault("instId", inst_id)
        else:
            row = {"instId": inst_id, "algoId": item}
        _required(row.get("instId"), "instId")
        _required(row.get("algoId") or row.get("algoClOrdId"), "algoId/algoClOrdId")
        body.append(row)
    return request("POST", "/api/v5/trade/cancel-algos", body, env=env)


def amend_algo_sl(
    algo_id: str, new_sl_trigger_px: Any, *, inst_id: str | None = None,
    new_sl_ord_px: Any = "-1", new_tp_trigger_px: Any = None,
    new_tp_ord_px: Any = None, req_id: str | None = None,
    new_sl_trigger_px_type: str | None = None,
    new_tp_trigger_px_type: str | None = None,
    cxl_on_fail: bool | None = None, env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """V5 amend-algos takes ONE object, with instId and algoId (not an array).

    Zero trigger/execution price deletes that TP/SL leg. -1 is market execution.
    """
    if (vd := _venue_delegate()) is not None:
        return vd.amend_algo_sl(
            algo_id, new_sl_trigger_px, inst_id=inst_id,
            new_sl_ord_px=new_sl_ord_px, new_tp_trigger_px=new_tp_trigger_px,
            new_tp_ord_px=new_tp_ord_px, req_id=req_id,
            new_sl_trigger_px_type=new_sl_trigger_px_type,
            new_tp_trigger_px_type=new_tp_trigger_px_type,
            cxl_on_fail=cxl_on_fail, env=env,
        )
    _required(inst_id, "instId")
    _required(algo_id, "algoId")
    if new_tp_trigger_px is not None and new_tp_ord_px is None:
        raise ValueError("newTpTriggerPx requires newTpOrdPx")
    return request("POST", "/api/v5/trade/amend-algos", {
        "instId": inst_id, "algoId": algo_id, "newSlTriggerPx": new_sl_trigger_px,
        "newSlOrdPx": new_sl_ord_px, "newTpTriggerPx": new_tp_trigger_px,
        "newTpOrdPx": new_tp_ord_px, "reqId": req_id, "cxlOnFail": cxl_on_fail,
        "newSlTriggerPxType": new_sl_trigger_px_type,
        "newTpTriggerPxType": new_tp_trigger_px_type,
    }, env=env)


def pending_algo_orders(inst_id: str | None = None, *, inst_type: str = "SWAP", ord_type: str = "oco",
                        limit: int = 100, before: str | None = None, after: str | None = None, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    """GET /api/v5/trade/orders-algo-pending. ``instId`` is sent to the API and
    additionally filtered locally — older deployments ignored the query filter."""
    if (vd := _venue_delegate()) is not None:
        return vd.pending_algo_orders(
            inst_id=inst_id, inst_type=inst_type, ord_type=ord_type,
            limit=limit, before=before, after=after, env=env,
        )
    if not 1 <= limit <= 100:
        raise ValueError("algo pending limit must be 1..100")
    if "," in ord_type and set(ord_type.split(",")) != {"conditional", "oco"}:
        raise ValueError("only conditional,oco may be combined")
    rows = request("GET", "/api/v5/trade/orders-algo-pending", {
        "instType": inst_type, "instId": inst_id, "ordType": ord_type, "limit": limit,
        "before": before, "after": after,
    }, env=env)
    if inst_id:
        rows = [row for row in rows if str(row.get("instId") or "") == inst_id]
    return rows


def ticker(inst_id: str, *, env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    """GET /api/v5/market/ticker in the active execution environment (carries
    ``x-simulated-trading: 1`` automatically when ``env.simulated`` is True).
    """
    if (vd := _venue_delegate()) is not None:
        return vd.ticker(inst_id, env=env)
    _required(inst_id, "instId")
    rows = request("GET", "/api/v5/market/ticker", {"instId": inst_id}, env=env)
    return rows[0] if rows else None


def funding_rate(inst_id: str, *, env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    """GET /api/v5/public/funding-rate in the active execution environment (carries
    ``x-simulated-trading: 1`` automatically when ``env.simulated`` is True so DEMO
    funding spikes are never masked by mainnet quotes).
    """
    if (vd := _venue_delegate()) is not None:
        return vd.funding_rate(inst_id, env=env)
    _required(inst_id, "instId")
    rows = request("GET", "/api/v5/public/funding-rate", {"instId": inst_id}, env=env)
    return rows[0] if rows else None
