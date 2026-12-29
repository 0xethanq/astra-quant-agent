"""Gate V4 USDT perpetual normalized REST facade matching ``scripts/okx_rest.py``."""
from __future__ import annotations

import logging
import time
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.base import canonical_base
from astra_backend.exchanges.gate import GateAPIError, GateAdapter, format_gate_order_text  # noqa: F401
from astra_backend.math_utils import safe_float
from scripts.venues._gate_history import (  # noqa: F401
    bills,
    fills,
    orders_history,
    positions_history,
)
from scripts.venues._gate_protection import (  # noqa: F401
    _infer_leg_role_and_side,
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

logger = logging.getLogger("gate_rest")

_GATE_PRICE_TYPE_MAP = {
    "last": 0,
    "mark": 1,
    "index": 2,
}
_GATE_PRICE_TYPE_NAMES = {code: name for name, code in _GATE_PRICE_TYPE_MAP.items()}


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
    return f"{base}_USDT" if base else str(inst_id).strip().upper()


def _resolve_env(env: OKXEnvironment | None = None) -> OKXEnvironment:
    selected = env or current_environment()
    if not selected.configured:
        raise _not_configured_exc(
            f"Gate {selected.mode.upper()} API Key 未配置：Gate V4 直签是唯一私有通道（fail-closed，无 CLI 回退）"
        )
    return selected


_ADAPTER_POOL: dict[tuple[str, str, str, str], GateAdapter] = {}
_ADAPTER_POOL_LOCK = __import__("threading").Lock()


def clear_adapter_pool() -> None:
    """Evict cached GateAdapter instances on credential or environment rotation."""
    with _ADAPTER_POOL_LOCK:
        _ADAPTER_POOL.clear()


try:
    from astra_backend.exchanges.registry import register_clear_hook as _reg_clear_hook
    _reg_clear_hook(clear_adapter_pool)
except Exception:
    _reg_clear_hook = None


def _adapter_for(selected: OKXEnvironment) -> GateAdapter:
    key = (
        str(getattr(selected, "mode", "demo") or "demo").strip().lower(),
        str(getattr(selected, "identity", "") or ""),
        str(getattr(selected, "base_url", "") or ""),
        str(getattr(selected, "fingerprint", "") or ""),
    )
    with _ADAPTER_POOL_LOCK:
        adapter = _ADAPTER_POOL.get(key)
        if adapter is None:
            adapter = GateAdapter(environment=selected.mode)
            _ADAPTER_POOL[key] = adapter
        return adapter


def _price_type_code(trigger_px_type: str | None) -> int:
    key = str(trigger_px_type or "last").strip().lower()
    return _GATE_PRICE_TYPE_MAP.get(key, 0)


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
    contract = str(raw.get("contract") or "")
    size_signed = safe_float(raw.get("size"), 0.0)
    mode = str(raw.get("mode") or "").strip().lower()
    if mode == "dual_long":
        pos_side = "long"
    elif mode == "dual_short":
        pos_side = "short"
    else:
        pos_side = "long" if size_signed >= 0 else "short"
    pos_abs = abs(size_signed)
    entry_px = safe_float(raw.get("entry_price"), 0.0)
    mark_px = safe_float(raw.get("mark_price"), 0.0)
    upl = safe_float(raw.get("unrealised_pnl"), 0.0)
    lever = safe_float(raw.get("leverage"), 0.0) or safe_float(raw.get("cross_leverage_limit"), 0.0) or 1.0
    value_usd = abs(safe_float(raw.get("value"), 0.0))
    margin = safe_float(raw.get("margin") or raw.get("initial_margin"), 0.0)
    if margin <= 0 and value_usd > 0 and lever > 0:
        margin = value_usd / lever
    upl_ratio = (upl / margin) if margin > 0 else 0.0
    mgn_mode = "isolated" if "isolat" in str(raw.get("margin_mode") or mode).lower() else "cross"
    open_sec = safe_float(raw.get("open_time"), 0.0)
    update_sec = safe_float(raw.get("update_time"), 0.0)
    return {
        "instId": contract,
        "instType": "SWAP",
        "posId": f"{contract}_{pos_side}",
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
        "notionalUsd": _fmt_num(value_usd),
        "mgnMode": mgn_mode,
        "liqPx": _fmt_num(raw.get("liq_price")) if raw.get("liq_price") else "",
        "cTime": str(int(open_sec * 1000)) if open_sec > 0 else "0",
        "uTime": str(int(update_sec * 1000)) if update_sec > 0 else "0",
        "venue": "gate",
        "_raw": dict(raw),
    }


def _normalize_order_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    contract = str(raw.get("contract") or "")
    size_signed = safe_float(
        raw.get("size_signed") if raw.get("size_signed") is not None else raw.get("size"),
        0.0,
    )
    raw_left = raw.get("left")
    status = str(raw.get("status") or "").strip().lower()
    finish_as = str(raw.get("finish_as") or "").strip().lower()
    if raw_left is None:
        left_signed = 0.0 if finish_as == "filled" else abs(size_signed)
    else:
        left_signed = safe_float(raw_left, 0.0)
    filled = max(0.0, abs(size_signed) - abs(left_signed))
    if status == "open":
        okx_state = "partially_filled" if filled > 0 else "live"
    elif status == "finished":
        fully_filled = finish_as == "filled" or (
            not finish_as and abs(size_signed) > 0 and raw.get("left") is not None and left_signed == 0
        )
        okx_state = "filled" if fully_filled else "canceled"
    else:
        okx_state = status or "live"
    tif = str(raw.get("tif") or "").strip().lower()
    px = str(raw.get("price") or "0")
    if px == "0" or tif in ("ioc", "fok"):
        ord_type = "market" if px == "0" else "ioc"
    elif tif == "poc":
        ord_type = "post_only"
    else:
        ord_type = "limit"
    is_close = bool(raw.get("is_close") or raw.get("is_reduce_only") or raw.get("reduce_only"))
    raw_side = str(raw.get("side") or "").strip().lower()
    if raw_side in ("buy", "sell"):
        side = raw_side
    else:
        side = "buy" if size_signed > 0 else "sell"
    pos_side = ("short" if side == "buy" else "long") if is_close else ("long" if side == "buy" else "short")
    c_sec = safe_float(raw.get("create_time_ms") or raw.get("create_time"), 0.0)
    u_sec = safe_float(raw.get("finish_time_ms") or raw.get("finish_time") or c_sec, 0.0)
    c_ms = int(c_sec if c_sec > 1e12 else c_sec * 1000)
    u_ms = int(u_sec if u_sec > 1e12 else u_sec * 1000)
    return {
        "instId": contract,
        "instType": "SWAP",
        "ordId": str(raw.get("id_string") or raw.get("id") or ""),
        "clOrdId": str(raw.get("text") or ""),
        "side": side,
        "posSide": pos_side,
        "ordType": ord_type,
        "sz": _fmt_num(abs(size_signed)),
        "accFillSz": _fmt_num(filled),
        "px": px,
        "avgPx": str(raw.get("fill_price") or "0"),
        "reduceOnly": "true" if is_close else "false",
        "state": okx_state,
        "cTime": str(c_ms),
        "uTime": str(u_ms),
        "fee": "0",
        "pnl": "0",
        "sCode": "0",
        "sMsg": "",
        "venue": "gate",
    }


def balances(ccy: str | None = None, *, env: OKXEnvironment | None = None) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    snap = adapter.account_snapshot(env=selected)
    raw = snap.get("raw") if isinstance(snap.get("raw"), dict) else {}
    total_wallet = safe_float(raw.get("total"), snap.get("equity_usdt", 0.0))
    upl = safe_float(raw.get("unrealised_pnl"), snap.get("unrealized_pnl", 0.0))
    equity = total_wallet + upl if raw.get("total") is not None else snap.get("equity_usdt", 0.0)
    avail = safe_float(raw.get("available"), snap.get("available_usdt", 0.0))
    eq_s = _fmt_num(equity) or "0"
    wallet_s = _fmt_num(total_wallet) or "0"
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
    target = _norm_inst(inst_id) if inst_id else ""
    raw_rows = adapter.signed_request(
        "GET",
        "/api/v4/futures/usdt/positions",
        {"holding": "true"},
        env=selected,
    )
    out: list[dict[str, Any]] = []
    for row in raw_rows if isinstance(raw_rows, list) else []:
        if not isinstance(row, dict):
            continue
        if abs(safe_float(row.get("size"), 0.0)) < 1e-12:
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
    res = adapter.set_leverage(target, float(lever), margin_mode=mgn_mode, env=selected) if hasattr(adapter, "set_leverage") else {}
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
        "venue": "gate",
    }


def funding_rate(inst_id: str, *, env: OKXEnvironment | None = None) -> dict[str, Any] | None:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    c = adapter.fetch_contract(target)
    if not c:
        return None
    return {
        "instId": target,
        "fundingRate": str(c.get("funding_rate") or "0"),
        "nextFundingRate": str(c.get("funding_rate_indicative") or c.get("funding_rate") or "0"),
        "fundingTime": str(int(safe_float(c.get("funding_next_apply"), 0.0) * 1000)),
        "venue": "gate",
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
        tif = "ioc"
        price_val = None
    elif otype == "post_only":
        tif = "poc"
        price_val = float(px) if px not in (None, "") else None
    elif otype == "ioc":
        tif = "ioc"
        price_val = float(px) if px not in (None, "") else None
    else:
        tif = "gtc"
        price_val = float(px) if px not in (None, "") else None

    tp_val, sl_val = attach_tp, attach_sl
    if tp_val is None and sl_val is None and attach_algo_ords:
        leg0 = attach_algo_ords[0]
        tp_val, sl_val = leg0.get("tpTriggerPx"), leg0.get("slTriggerPx")

    has_protection = not reduce_only and any(safe_float(v, 0.0) > 0 for v in (tp_val, sl_val))
    # Gate activates order-level protection on fill using the latest trade price.
    # Market and IOC fills keep the explicitly selected trigger price type below.
    native_protection = {}
    if tif in {"gtc", "poc"} and price_val is not None and has_protection:
        if safe_float(tp_val, 0.0) > 0:
            native_protection["tp_trigger_price"] = _fmt_num(tp_val)
        if safe_float(sl_val, 0.0) > 0:
            native_protection["sl_trigger_price"] = _fmt_num(sl_val)

    contracts = safe_float(size, 0.0)
    res = adapter.place_order(
        target,
        side=side,
        contracts=contracts,
        price=price_val,
        tif=tif,
        text=cl_ord_id or "",
        reduce_only=bool(reduce_only),
        env=selected,
        **native_protection,
    )
    oid = str(res.get("id_string") or res.get("id") or "")
    norm_res = _normalize_order_row(res)
    filled_contracts = safe_float(norm_res["accFillSz"], 0.0) if res.get("left") is not None else 0.0
    finish_as = str(res.get("finish_as") or "").strip().lower()
    if str(res.get("status") or "").strip().lower() == "finished" and filled_contracts <= 0 and finish_as in ("poc", "ioc", "fok", "cancelled", "canceled"):
        raise GateAPIError(
            "poc_unfilled" if finish_as == "poc" else f"{finish_as}_unfilled",
            f"Gate {tif.upper()} order {oid} finished unfilled ({finish_as})",
        )
    out_row = {
        "ordId": oid,
        "clOrdId": str(res.get("text") or cl_ord_id or ""),
        "instId": target,
        "sCode": "0",
        "sMsg": "",
        "status": str(res.get("status") or ""),
        "state": norm_res.get("state") or "",
        "accFillSz": norm_res.get("accFillSz") or "0",
        "avgPx": norm_res.get("avgPx") or "",
        "venue": "gate",
    }

    if has_protection and not native_protection and oid and res.get("left") is None:
        try:
            res = adapter.fetch_order(oid, env=selected) or res
            norm_res = _normalize_order_row(res)
            out_row["status"] = str(res.get("status") or out_row["status"])
            out_row["state"] = norm_res.get("state") or out_row["state"]
            out_row["accFillSz"] = norm_res.get("accFillSz") or out_row["accFillSz"]
            if norm_res.get("avgPx"):
                out_row["avgPx"] = norm_res["avgPx"]
        except Exception as exc:
            out_row.update(protectionStatus="unverified", protectionError=f"成交数量未确认: {exc}")
            return [out_row]
    if has_protection and not native_protection and res.get("left") is None:
        out_row.update(protectionStatus="unverified", protectionError="交易所尚未返回成交数量")
        return [out_row]
    filled_contracts = safe_float(_normalize_order_row(res)["accFillSz"], 0.0) if res.get("left") is not None else 0.0
    if has_protection:
        out_row.update(protectionStatus="exchange_attached" if native_protection else "pending_fill",
                       filledSize=filled_contracts)
    if has_protection and not native_protection and filled_contracts > 0:
        inferred_pos_side = str(pos_side or ("long" if str(side).lower() in ("buy", "long") else "short")).lower()
        close_side = "sell" if inferred_pos_side == "long" else "buy"
        try:
            place_algo_oco(
                target,
                close_side,
                filled_contracts,
                pos_side=inferred_pos_side,
                td_mode=td_mode,
                tp_trigger_px=tp_val or 0,
                sl_trigger_px=sl_val or 0,
                trigger_px_type=attach_trigger_px_type,
                env=selected,
            )
            out_row["protectionStatus"] = "submitted"
        except Exception as exc:
            known_rejection = isinstance(exc, GateAPIError) and 400 <= exc.status < 500 and exc.status != 429
            out_row.update(protectionStatus="failed" if known_rejection else "unverified", protectionError=str(exc))
            logger.warning("Gate post-fill immediate protection failed for %s: %s", target, exc)

    return [out_row]


def order_details(
    inst_id: str,
    ord_id: str = "",
    *,
    cl_ord_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> dict[str, Any] | None:
    """Read order state/fill from Gate by orderId or text/clOrdId."""
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    if not ord_id and not cl_ord_id:
        raise ValueError("Gate order_details requires ord_id or cl_ord_id")
    row = None
    lookup_key = str(ord_id) if ord_id else format_gate_order_text(str(cl_ord_id))
    try:
        raw = adapter.fetch_order(lookup_key, env=selected)
        if isinstance(raw, Mapping):
            row = _normalize_order_row(raw)
    except Exception:
        row = None
    if row is not None:
        return row
    if cl_ord_id:
        cid = format_gate_order_text(str(cl_ord_id))
        for item in pending_orders(inst_id=target, env=selected):
            if str(item.get("clOrdId") or "") == cid:
                return item
        for item in orders_history(inst_id=target, limit=30, env=selected):
            if str(item.get("clOrdId") or "") == cid:
                return item
    return None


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
    oid = str(ord_id or "").strip()
    if not oid and cl_ord_id:
        oid = format_gate_order_text(cl_ord_id)
    if not oid:
        raise ValueError("Gate cancel_order requires ord_id or cl_ord_id")
    adapter.cancel_order(target, oid, env=selected)
    return [{"ordId": str(ord_id or ""), "clOrdId": cl_ord_id or "", "sCode": "0", "sMsg": ""}]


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
    signed_sz: int | None = None
    if new_sz is not None:
        sz_int = int(round(safe_float(new_sz)))
        if sz_int > 0:
            try:
                existing = adapter.fetch_order(ord_id, env=selected)
            except Exception as exc:
                raise RuntimeError(f"Gate amend_order 无法确认原单方向({ord_id})，拒绝盲改数量: {exc}") from exc
            if not isinstance(existing, Mapping) or safe_float(existing.get("size"), 0.0) == 0.0:
                raise RuntimeError(f"Gate amend_order 原单方向缺失({ord_id})，拒绝盲改数量")
            if safe_float(existing.get("size"), 0.0) < 0:
                sz_int = -sz_int
        signed_sz = sz_int
    if not hasattr(adapter, "amend_order"):
        raise RuntimeError("Gate adapter does not support amend_order")
    from astra_backend.execution.sizing import format_decimal_plain

    adapter.amend_order(
        ord_id,
        price=format_decimal_plain(new_px) if new_px is not None else None,
        size=signed_sz,
        env=selected,
    )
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
            logger.warning("Gate close_position open-order sweep failed for %s: %s", target, exc)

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
                logger.warning("Gate close_position flat price-order sweep failed for %s: %s", target, exc)
        return []

    results: list[dict[str, Any]] = []
    multi_leg_close = len(pos_rows) > 1
    for p in pos_rows:
        raw = p.get("_raw") if isinstance(p.get("_raw"), Mapping) else {}
        pside = str(p.get("posSide") or "long").lower()
        pmode = "dual" if str(raw.get("mode") or "").startswith("dual") else (
            adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "single"
        )
        close_side = "sell" if pside == "long" else "buy"
        leg_cid = (f"{cl_ord_id}_{pside[:1]}" if (cl_ord_id and multi_leg_close) else (cl_ord_id or ""))
        if pmode == "dual":
            res = adapter.place_order(
                target,
                close_side,
                0,
                price=None,
                tif="ioc",
                reduce_only=True,
                auto_size="close_long" if pside == "long" else "close_short",
                text=leg_cid,
                env=selected,
            )
        else:
            signed_sz = safe_float(raw.get("size"), 0.0) or (
                safe_float(p.get("pos"), 0.0) if pside == "long" else -safe_float(p.get("pos"), 0.0)
            )
            res = adapter.place_order(
                target,
                close_side,
                abs(signed_sz),
                price=None,
                tif="ioc",
                reduce_only=True,
                close=False,
                text=leg_cid,
                env=selected,
            )
        results.append({
            "instId": target,
            "posSide": pside,
            "ordId": str(res.get("id_string") or res.get("id") or ""),
            "sCode": "0",
            "sMsg": "",
        })

    # Sweep protective price orders ONLY after confirming the position is flat so failed/partial IOC closes never leave naked exposure.
    if auto_cxl and results:
        try:
            rem_rows = positions(inst_id=target, env=selected)
            if want_side in ("long", "short"):
                rem_rows = [r for r in rem_rows if str(r.get("posSide") or "net").lower() in {want_side, "net"}]
            rem_sz = sum(abs(safe_float(r.get("pos"), 0.0)) for r in rem_rows)
            if rem_sz <= 1e-12:
                for ao in pending_algo_orders(target, env=selected):
                    ao_side = str(ao.get("posSide") or "net").lower()
                    if want_side in ("net", ao_side):
                        cancel_algo_orders(str(ao.get("algoId")), inst_id=target, env=selected)
        except Exception as exc:
            logger.warning("Gate close_position post-close price-order sweep failed for %s: %s", target, exc)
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
    inst = p.get("instId")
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
    raw = adapter.signed_request(m, path, params=p if m == "GET" else None, body=None if m == "GET" else params, timeout=timeout, env=selected)
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []
