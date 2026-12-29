"""Binance USDⓈ-M perpetual normalized REST facade matching ``scripts/okx_rest.py``."""
from __future__ import annotations

import logging
import time
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.base import canonical_base
from astra_backend.exchanges.binance import BinanceAPIError, BinanceAdapter  # noqa: F401
from astra_backend.math_utils import safe_float
from scripts.venues._binance_history import (  # noqa: F401
    _fetch_symbol_leverage_map,
    bills,
    fills,
    orders_history,
    positions_history,
)
from scripts.venues._binance_protection import (  # noqa: F401
    _infer_algo_role_and_side,
    _protection_position_quantity,
    amend_algo_sl,
    cancel_algo_orders,
    pending_algo_orders,
    place_algo_oco,
)

try:
    from scripts.okx_runtime import (
        OKXEnvironment,
        _LAST_BALANCE_EQUITY,  # noqa: F401
        current_environment,
        last_balance_equity,  # noqa: F401
        record_balance_equity as _record_balance_equity,
    )
except ImportError:  # pragma: no cover - scripts/ on sys.path
    from okx_runtime import (
        OKXEnvironment,
        current_environment,
        record_balance_equity as _record_balance_equity,
    )

logger = logging.getLogger("binance_rest")

_WORKING_TYPE_MAP = {
    "last": "CONTRACT_PRICE",
    "mark": "MARK_PRICE",
    "index": "MARK_PRICE",
}


def _not_configured_exc(msg: str):
    try:
        from scripts.okx_rest import OKXNotConfigured
    except ImportError:
        from okx_rest import OKXNotConfigured
    return OKXNotConfigured(msg)


def _norm_inst(inst_id: str | None) -> str:
    if not inst_id:
        return ""
    base = canonical_base(inst_id)
    return f"{base}USDT" if base else str(inst_id).strip().upper()


def _resolve_env(env: OKXEnvironment | None = None) -> OKXEnvironment:
    selected = env or current_environment()
    if not selected.configured:
        raise _not_configured_exc(
            f"Binance {selected.mode.upper()} API Key 未配置：Binance USDⓈ-M 直签是唯一私有通道（fail-closed）"
        )
    return selected


_ADAPTER_POOL: dict[tuple[str, str, str, str], BinanceAdapter] = {}
_ADAPTER_POOL_LOCK = __import__("threading").Lock()


def clear_adapter_pool() -> None:
    """Evict cached BinanceAdapter instances on credential or environment rotation."""
    with _ADAPTER_POOL_LOCK:
        _ADAPTER_POOL.clear()


try:
    from astra_backend.exchanges.registry import register_clear_hook as _reg_clear_hook
    _reg_clear_hook(clear_adapter_pool)
except Exception:
    _reg_clear_hook = None


def _adapter_for(selected: OKXEnvironment) -> BinanceAdapter:
    key = (
        str(getattr(selected, "mode", "demo") or "demo").strip().lower(),
        str(getattr(selected, "identity", "") or ""),
        str(getattr(selected, "base_url", "") or ""),
        str(getattr(selected, "fingerprint", "") or ""),
    )
    with _ADAPTER_POOL_LOCK:
        adapter = _ADAPTER_POOL.get(key)
        if adapter is None:
            adapter = BinanceAdapter(environment=selected.mode)
            _ADAPTER_POOL[key] = adapter
        return adapter


def _working_type(trigger_px_type: str | None) -> str:
    key = str(trigger_px_type or "mark").strip().lower()
    return _WORKING_TYPE_MAP.get(key, "MARK_PRICE")


def _fmt_num(val: Any) -> str:
    if val in (None, ""):
        return ""
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    txt = f"{f:.12f}".rstrip("0").rstrip(".")
    return txt or "0"


def _normalize_pos_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    symbol = str(raw.get("symbol") or "")
    amt = safe_float(raw.get("positionAmt"), 0.0)
    pside_raw = str(raw.get("positionSide") or "BOTH").strip().upper()
    if pside_raw in ("LONG", "SHORT"):
        pos_side = pside_raw.lower()
    else:
        pos_side = "long" if amt >= 0 else "short"
    pos_abs = abs(amt)
    entry_px = safe_float(raw.get("entryPrice"), 0.0)
    mark_px = safe_float(raw.get("markPrice"), 0.0)
    upl = safe_float(raw.get("unRealizedProfit"), 0.0)
    lever = safe_float(raw.get("leverage"), 1.0) or 1.0
    notional = abs(safe_float(raw.get("notional"), 0.0))
    if notional <= 0 and pos_abs > 0 and mark_px > 0:
        notional = pos_abs * mark_px
    margin = safe_float(
        raw.get("positionInitialMargin") or raw.get("initialMargin") or raw.get("isolatedMargin"),
        0.0,
    )
    if margin <= 0 and notional > 0 and lever > 0:
        margin = notional / lever
    upl_ratio = (upl / margin) if margin > 0 else 0.0
    mgn_mode = "isolated" if "isolat" in str(raw.get("marginType") or "").lower() else "cross"
    u_ms = int(safe_float(raw.get("updateTime"), 0.0))
    return {
        "instId": symbol,
        "instType": "SWAP",
        "posId": f"{symbol}_{pos_side}",
        "posSide": pos_side,
        "pos": _fmt_num(pos_abs),
        "availPos": _fmt_num(pos_abs),
        "avgPx": _fmt_num(entry_px) if entry_px else "0",
        "markPx": _fmt_num(mark_px) if mark_px else "0",
        "upl": _fmt_num(upl),
        "uplRatio": _fmt_num(round(upl_ratio, 6)),
        "lever": _fmt_num(lever),
        "margin": _fmt_num(round(margin, 4)),
        "imr": _fmt_num(round(margin, 4)),
        "notionalUsd": _fmt_num(round(notional, 4)),
        "mgnMode": mgn_mode,
        "liqPx": _fmt_num(raw.get("liquidationPrice")) if safe_float(raw.get("liquidationPrice"), 0.0) > 0 else "",
        "cTime": str(u_ms),
        "uTime": str(u_ms),
        "venue": "binance",
        "_raw": dict(raw),
    }


def _normalize_order_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    symbol = str(raw.get("symbol") or "")
    orig_qty = safe_float(raw.get("origQty"), 0.0)
    exec_qty = safe_float(raw.get("executedQty"), 0.0)
    status = str(raw.get("status") or "").strip().upper()
    if status == "NEW":
        okx_state = "live"
    elif status == "PARTIALLY_FILLED":
        okx_state = "partially_filled"
    elif status == "FILLED":
        okx_state = "filled"
    elif status in ("CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
        okx_state = "canceled"
    else:
        okx_state = status.lower() or "live"

    otype_raw = str(raw.get("type") or raw.get("origType") or "LIMIT").strip().upper()
    tif = str(raw.get("timeInForce") or "").strip().upper()
    if otype_raw == "MARKET":
        ord_type = "market"
    elif tif == "GTX":
        ord_type = "post_only"
    elif tif == "IOC":
        ord_type = "ioc"
    else:
        ord_type = otype_raw.lower()

    side = str(raw.get("side") or "BUY").strip().lower()
    pside_raw = str(raw.get("positionSide") or "BOTH").strip().upper()
    is_hedge_close = (pside_raw == "LONG" and side == "sell") or (pside_raw == "SHORT" and side == "buy")
    is_reduce = bool(raw.get("reduceOnly")) or bool(raw.get("closePosition")) or is_hedge_close
    if pside_raw in ("LONG", "SHORT"):
        pos_side = pside_raw.lower()
    elif is_reduce:
        pos_side = "short" if side == "buy" else "long"
    else:
        pos_side = "long" if side == "buy" else "short"

    c_ms = int(safe_float(raw.get("time") or raw.get("createTime"), 0.0))
    u_ms = int(safe_float(raw.get("updateTime") or c_ms, 0.0))
    return {
        "instId": symbol,
        "instType": "SWAP",
        "ordId": str(raw.get("orderId") or ""),
        "clOrdId": str(raw.get("clientOrderId") or ""),
        "side": side,
        "posSide": pos_side,
        "ordType": ord_type,
        "sz": _fmt_num(orig_qty),
        "accFillSz": _fmt_num(exec_qty),
        "px": str(raw.get("price") or "0"),
        "avgPx": str(raw.get("avgPrice") or "0"),
        "reduceOnly": "true" if is_reduce else "false",
        "state": okx_state,
        "cTime": str(c_ms),
        "uTime": str(u_ms),
        "fee": "0",
        "pnl": "0",
        "sCode": "0",
        "sMsg": "",
        "venue": "binance",
    }


def balances(ccy: str | None = None, *, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    snap = adapter.account_snapshot(env=selected)
    raw = snap.get("raw") if isinstance(snap.get("raw"), dict) else {}
    wallet = safe_float(raw.get("totalWalletBalance"), snap.get("wallet_usdt", 0.0))
    upl = safe_float(raw.get("totalUnrealizedProfit"), snap.get("unrealized_pnl", 0.0))
    equity = safe_float(raw.get("totalMarginBalance"), snap.get("equity_usdt", wallet + upl))
    avail = safe_float(raw.get("availableBalance"), snap.get("available_usdt", 0.0))
    eq_s = _fmt_num(equity) or "0"
    wallet_s = _fmt_num(wallet) or "0"
    avail_s = _fmt_num(avail) or "0"
    upl_s = _fmt_num(upl) or "0"
    res = [{
        "totalEq": eq_s,
        "details": [{
            "ccy": "USDT",
            "eq": eq_s,
            "cashBal": wallet_s,
            "availEq": avail_s,
            "availBal": avail_s,
            "upl": upl_s,
        }],
    }]
    _record_balance_equity(res)
    return res


def positions(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    params = {"symbol": target} if target else None
    try:
        raw_rows = adapter.signed_request("GET", "/fapi/v3/positionRisk", params=params, env=selected)
    except BinanceAPIError as exc:
        if exc.status == 404:
            raw_rows = adapter.signed_request("GET", "/fapi/v2/positionRisk", params=params, env=selected)
        else:
            raise
    out: list[dict[str, Any]] = []
    for row in raw_rows if isinstance(raw_rows, list) else []:
        if not isinstance(row, dict):
            continue
        if abs(safe_float(row.get("positionAmt"), 0.0)) < 1e-12:
            continue
        norm = _normalize_pos_row(row)
        if target and norm["instId"] != target:
            continue
        out.append(norm)
    return out


def position(
    inst_id: str,
    *,
    inst_type: str = "SWAP",
    env: OKXEnvironment | None = None,
) -> dict[str, Any] | None:
    rows = positions(inst_type=inst_type, inst_id=inst_id, env=env)
    return rows[0] if rows else None


def pending_orders(
    inst_id: str | None = None,
    *,
    inst_type: str = "SWAP",
    ord_type: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    rows = adapter.open_orders(symbol=target, env=selected) if hasattr(adapter, "open_orders") else []
    normalized = [_normalize_order_row(r) for r in rows]
    if ord_type:
        want = str(ord_type).strip().lower()
        normalized = [r for r in normalized if r.get("ordType") == want]
    return normalized


def _pool_symbols() -> list[str]:
    try:
        from scripts.instrument_pool import BINANCE_DEFAULT_INSTRUMENTS, load_instruments

        pool = load_instruments()
        syms = [
            _norm_inst(item.get("instId") or item.get("name"))
            for item in pool
            if isinstance(item, Mapping)
        ]
        if syms:
            return list(dict.fromkeys(s for s in syms if s))
        return [str(x["instId"]) for x in BINANCE_DEFAULT_INSTRUMENTS]
    except Exception:
        return ["BTCUSDT", "ETHUSDT"]


def set_leverage(
    inst_id: str,
    lever: Any,
    *,
    mgn_mode: str = "cross",
    pos_side: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    res = (
        adapter.set_leverage(target, float(lever), margin_mode=mgn_mode, env=selected)
        if hasattr(adapter, "set_leverage")
        else {}
    )
    return [res] if isinstance(res, dict) else (list(res) if isinstance(res, list) else [])


def ticker(inst_id: str, *, env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    data = adapter.fetch_ticker(target)
    if not data:
        return None
    last = safe_float(data.get("last"), 0.0)
    return {
        "instId": target,
        "last": _fmt_num(last) if last else "0",
        "bidPx": _fmt_num(data.get("bid")) if data.get("bid") else "",
        "askPx": _fmt_num(data.get("ask")) if data.get("ask") else "",
        "open24h": _fmt_num(data.get("open_24h")) if data.get("open_24h") else "",
        "high24h": _fmt_num(data.get("high_24h")) if data.get("high_24h") else "",
        "low24h": _fmt_num(data.get("low_24h")) if data.get("low_24h") else "",
        "ts": str(data.get("ts_ms") or int(time.time() * 1000)),
        "venue": "binance",
    }


def funding_rate(inst_id: str, *, env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    prem = adapter.fetch_premium_index(target)
    if not isinstance(prem, dict):
        return None
    fr = prem.get("lastFundingRate")
    return {
        "instId": target,
        "fundingRate": str(fr if fr is not None else "0"),
        "nextFundingRate": str(fr if fr is not None else "0"),
        "fundingTime": str(int(safe_float(prem.get("nextFundingTime"), 0.0))),
        "venue": "binance",
    }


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
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    otype = str(ord_type or "limit").strip().lower()
    if otype == "market":
        b_otype, b_tif, price_val = "MARKET", "GTC", None
    elif otype == "post_only":
        b_otype, b_tif, price_val = "LIMIT", "GTX", float(px) if px not in (None, "") else None
    elif otype == "ioc":
        b_otype, b_tif, price_val = "LIMIT", "IOC", float(px) if px not in (None, "") else None
    else:
        b_otype, b_tif, price_val = "LIMIT", "GTC", float(px) if px not in (None, "") else None

    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"
    explicit_pside: str | None = None
    if pmode == "hedge":
        if pos_side and str(pos_side).strip().lower() in ("long", "short"):
            explicit_pside = str(pos_side).strip().upper()
        else:
            if reduce_only:
                explicit_pside = "SHORT" if str(side).lower() in ("buy", "long") else "LONG"
            else:
                explicit_pside = "LONG" if str(side).lower() in ("buy", "long") else "SHORT"

    tp_val, sl_val = attach_tp, attach_sl
    if tp_val is None and sl_val is None and attach_algo_ords:
        leg0 = attach_algo_ords[0]
        tp_val, sl_val = leg0.get("tpTriggerPx"), leg0.get("slTriggerPx")

    has_protection = not reduce_only and any(safe_float(v, 0.0) > 0 for v in (tp_val, sl_val))
    qty_val = safe_float(size, 0.0)
    want_result_resp = otype in {"market", "ioc", "limit", "post_only"}
    res = adapter.place_order(
        target,
        side=side,
        quantity=qty_val,
        price=price_val,
        order_type=b_otype,
        tif=b_tif,
        position_side=explicit_pside,
        reduce_only=bool(reduce_only),
        client_order_id=cl_ord_id or "",
        result_response=want_result_resp,
        env=selected,
    )
    oid = str(res.get("orderId") or "")
    norm_res = _normalize_order_row(res)
    out_row = {
        "ordId": oid,
        "clOrdId": str(res.get("clientOrderId") or cl_ord_id or ""),
        "instId": target,
        "sCode": "0",
        "sMsg": "",
        "status": str(res.get("status") or ""),
        "state": norm_res.get("state") or "",
        "accFillSz": norm_res.get("accFillSz") or "0",
        "avgPx": norm_res.get("avgPx") or "",
        "venue": "binance",
    }

    if has_protection and oid and otype in {"market", "ioc", "limit"} and res.get("executedQty") is None:
        try:
            res = adapter.fetch_order(target, oid, env=selected) or res
            norm_res = _normalize_order_row(res)
            out_row["status"] = str(res.get("status") or out_row["status"])
            out_row["state"] = norm_res.get("state") or out_row["state"]
            out_row["accFillSz"] = norm_res.get("accFillSz") or out_row["accFillSz"]
            if norm_res.get("avgPx"):
                out_row["avgPx"] = norm_res["avgPx"]
        except Exception as exc:
            out_row.update(protectionStatus="unverified", protectionError=f"成交数量未确认: {exc}")
            return [out_row]
    if has_protection and otype in {"market", "ioc"} and res.get("executedQty") is None:
        out_row.update(protectionStatus="unverified", protectionError="交易所尚未返回成交数量")
        return [out_row]
    filled_qty = safe_float(res.get("executedQty"), 0.0)
    out_row["accFillSz"] = str(filled_qty)
    if has_protection:
        out_row.update(protectionStatus="pending_fill", filledSize=filled_qty)
    if has_protection and filled_qty > 0:
        inferred_pos_side = str(pos_side or ("long" if str(side).lower() in ("buy", "long") else "short")).lower()
        close_side = "sell" if inferred_pos_side == "long" else "buy"
        try:
            place_algo_oco(
                target,
                close_side,
                filled_qty,
                pos_side=inferred_pos_side,
                td_mode=td_mode,
                tp_trigger_px=tp_val or 0,
                sl_trigger_px=sl_val or 0,
                trigger_px_type=attach_trigger_px_type,
                env=selected,
            )
            out_row["protectionStatus"] = "submitted"
        except Exception as exc:
            known_rejection = (isinstance(exc, BinanceAPIError) and str(exc.code).startswith("-")
                               and str(exc.code) not in {"-1006", "-1007"})
            out_row.update(protectionStatus="failed" if known_rejection else "unverified", protectionError=str(exc))
            logger.warning("Binance post-fill immediate protection failed for %s: %s", target, exc)

    return [out_row]


def order_details(
    inst_id: str,
    ord_id: str = "",
    *,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> dict[str, Any] | None:
    """Read order state/fill from Binance by orderId or clientOrderId."""
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    if not ord_id and not cl_ord_id:
        raise ValueError("Binance order_details requires ord_id or cl_ord_id")
    formatted_cid: str | None = None
    if cl_ord_id:
        try:
            from astra_backend import broker_attribution
            formatted_cid = broker_attribution.format_binance_client_id(str(cl_ord_id), selected)
        except Exception:
            formatted_cid = str(cl_ord_id)
    row = adapter.fetch_order(
        target,
        order_id=str(ord_id) if ord_id else None,
        client_order_id=formatted_cid if (not ord_id and formatted_cid) else None,
        env=selected,
    )
    return _normalize_order_row(row) if isinstance(row, Mapping) else None


def cancel_order(
    inst_id: str,
    ord_id: str,
    *,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    formatted_cid: str | None = None
    if cl_ord_id:
        try:
            from astra_backend import broker_attribution
            formatted_cid = broker_attribution.format_binance_client_id(str(cl_ord_id), selected)
        except Exception:
            formatted_cid = str(cl_ord_id)
    adapter.cancel_order(target, ord_id, client_order_id=formatted_cid, env=selected)
    return [{"ordId": str(ord_id), "clOrdId": cl_ord_id or "", "sCode": "0", "sMsg": ""}]


def amend_order(
    inst_id: str,
    ord_id: str,
    *,
    new_px: Any = None,
    new_sz: Any = None,
    req_id: str | None = None,
    req_tx_id: str | None = None,
    attach_algo_ords: Sequence[Mapping[str, Any]] | None = None,
    cxl_on_fail: bool | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    existing = adapter.fetch_order(target, ord_id, env=selected) or {}
    side = str(existing.get("side") or "BUY").upper()
    qty = new_sz if new_sz is not None else existing.get("origQty")
    px = new_px if new_px is not None else existing.get("price")
    if qty in (None, "") or px in (None, ""):
        raise ValueError("Binance PUT /fapi/v1/order requires both price and quantity")
    if not hasattr(adapter, "amend_order"):
        raise RuntimeError("Binance adapter does not support amend_order")
    adapter.amend_order(target, ord_id, side=side, quantity=qty, price=px, env=selected)
    return [{"ordId": str(ord_id), "sCode": "0", "sMsg": ""}]


def close_position(
    inst_id: str,
    pos_side: str = "net",
    *,
    td_mode: str = "cross",
    auto_cxl: bool = True,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    want_side = str(pos_side or "net").strip().lower()

    if auto_cxl:
        try:
            for ord_row in pending_orders(target, env=selected):
                o_side = str(ord_row.get("posSide") or "net").lower()
                if want_side in ("net", o_side):
                    adapter.cancel_order(target, str(ord_row.get("ordId")), env=selected)
        except Exception as exc:
            logger.warning("Binance close_position open-order sweep failed for %s: %s", target, exc)

    pos_rows = positions(inst_id=target, env=selected)
    if want_side in ("long", "short"):
        pos_rows = [p for p in pos_rows if str(p.get("posSide") or "net").lower() in {want_side, "net"}]
    if not pos_rows:
        if auto_cxl:
            try:
                for ao in pending_algo_orders(target, env=selected):
                    ao_side = str(ao.get("posSide") or "net").lower()
                    if want_side in ("net", ao_side):
                        cancel_algo_orders(str(ao.get("algoId")), inst_id=target, env=selected)
            except Exception as exc:
                logger.warning("Binance close_position flat algo-order sweep failed for %s: %s", target, exc)
        return []

    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"
    results: list[dict[str, Any]] = []
    multi_leg_close = len(pos_rows) > 1
    for p in pos_rows:
        raw = p.get("_raw") if isinstance(p.get("_raw"), Mapping) else {}
        pside = str(p.get("posSide") or "long").lower()
        qty = abs(safe_float(raw.get("positionAmt"), safe_float(p.get("pos"), 0.0)))
        if qty <= 0:
            continue
        close_side = "sell" if pside == "long" else "buy"
        raw_ps = str(raw.get("positionSide") or "BOTH").upper()
        use_hedge = pmode == "hedge" or raw_ps in ("LONG", "SHORT")
        leg_cid = (f"{cl_ord_id}_{pside[:1]}" if (cl_ord_id and multi_leg_close) else (cl_ord_id or ""))
        res = adapter.place_order(
            target,
            side=close_side,
            quantity=qty,
            price=None,
            order_type="MARKET",
            position_side=("LONG" if pside == "long" else "SHORT") if use_hedge else None,
            reduce_only=not use_hedge,
            client_order_id=leg_cid,
            result_response=True,
            env=selected,
        )
        results.append({
            "instId": target,
            "posSide": pside,
            "ordId": str(res.get("orderId") or ""),
            "status": str(res.get("status") or ""),
            "executedQty": res.get("executedQty"),
            "requestedQty": qty,
            "sCode": "0",
            "sMsg": "",
        })

    # Sweep protective algo orders ONLY after close order succeeds (and was not rejected/partially-filled) so failed/partial closes never leave naked exposure.
    if auto_cxl and results:
        try:
            def _is_fully_closed(row: dict[str, Any]) -> bool:
                st = str(row.get("status") or "").upper()
                if st in ("NEW", "PARTIALLY_FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"):
                    return False
                if row.get("executedQty") is not None:
                    return safe_float(row.get("executedQty"), 0.0) >= safe_float(row.get("requestedQty"), 0.0) - 1e-9
                return bool(row.get("ordId"))

            if all(_is_fully_closed(r) for r in results):
                for ao in pending_algo_orders(target, env=selected):
                    ao_side = str(ao.get("posSide") or "net").lower()
                    if want_side in ("net", ao_side):
                        cancel_algo_orders(str(ao.get("algoId")), inst_id=target, env=selected)
        except Exception as exc:
            logger.warning("Binance close_position post-close algo-order sweep failed for %s: %s", target, exc)
    return results


def request(
    method: str,
    path: str,
    params: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    env: OKXEnvironment | None = None,
    timeout: float = 20,
) -> list[dict[str, Any]]:
    """Normalized compatibility dispatcher for legacy callers of ``okx_rest.request``."""
    selected = _resolve_env(env)
    m = str(method or "GET").upper()
    p = dict(params) if isinstance(params, Mapping) else {}
    inst = p.get("instId") or p.get("symbol")
    if m == "GET":
        if path == "/api/v5/account/balance":
            return balances(ccy=p.get("ccy"), env=selected)
        if path == "/api/v5/account/positions":
            return positions(inst_id=inst, env=selected)
        if path == "/api/v5/trade/orders-pending":
            return pending_orders(inst_id=inst, env=selected)
        if path == "/api/v5/trade/orders-history":
            return orders_history(inst_id=inst, limit=int(p.get("limit") or 100), env=selected)
        if path == "/api/v5/trade/orders-algo-pending":
            return pending_algo_orders(inst_id=inst, env=selected)
        if path == "/api/v5/market/ticker" and inst:
            t = ticker(str(inst), env=selected)
            return [t] if t else []
        if path == "/api/v5/public/funding-rate" and inst:
            f = funding_rate(str(inst), env=selected)
            return [f] if f else []
    adapter = _adapter_for(selected)
    raw = adapter.signed_request(m, path, params=p or None, timeout=timeout, env=selected)
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []
