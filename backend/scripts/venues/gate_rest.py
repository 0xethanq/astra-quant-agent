"""Gate V4 USDT perpetual normalized REST facade matching ``scripts/okx_rest.py``."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.base import canonical_base
from astra_backend.exchanges.gate import GateAPIError, GateAdapter, format_gate_order_text
from astra_backend.math_utils import safe_float

try:
    from scripts.okx_runtime import (
        OKXEnvironment,
        _LAST_BALANCE_EQUITY,
        current_environment,
        last_balance_equity,
        record_balance_equity as _record_balance_equity,
    )
except ImportError:  # pragma: no cover - scripts/ on sys.path
    from okx_runtime import (
        OKXEnvironment,
        _LAST_BALANCE_EQUITY,
        current_environment,
        last_balance_equity,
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


def _adapter_for(selected: OKXEnvironment) -> GateAdapter:
    return GateAdapter(environment=selected.mode)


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
    lever = safe_float(raw.get("leverage"), 1.0) or 1.0
    value_usd = abs(safe_float(raw.get("value"), 0.0))
    margin = safe_float(raw.get("margin") or raw.get("initial_margin"), 0.0)
    if margin <= 0 and value_usd > 0 and lever > 0:
        margin = value_usd / lever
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
    left_signed = safe_float(raw.get("left"), 0.0)
    filled = max(0.0, abs(size_signed) - abs(left_signed))
    status = str(raw.get("status") or "").strip().lower()
    finish_as = str(raw.get("finish_as") or "").strip().lower()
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


def orders_history(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    state: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    after: str | None = None,
    before: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    lim = max(1, int(limit or 100))
    end_ms = int(after) if (after and str(after).isdigit()) else None

    out: list[dict[str, Any]] = []
    if end_ms is None:
        rows = adapter.fetch_orders_history(symbol=target, limit=lim, env=selected)
        out = [_normalize_order_row(r) for r in rows]
    else:
        # Gate /futures/usdt/orders paginates by offset; advance until strictly older than `after` (uTime ms)
        offset = 0
        for _ in range(8):
            try:
                batch = adapter.fetch_orders_history(symbol=target, limit=lim, offset=offset, env=selected)
            except TypeError:
                batch = adapter.fetch_orders_history(symbol=target, limit=lim, env=selected) if offset == 0 else []
            if not batch:
                break
            for r in batch:
                norm = _normalize_order_row(r)
                u_ms = int(safe_float(norm.get("uTime") or norm.get("cTime"), 0.0))
                if u_ms > 0 and u_ms < end_ms:
                    out.append(norm)
            if len(out) >= lim or len(batch) < lim:
                break
            offset += len(batch)

    if state:
        out = [r for r in out if r.get("state") == state]
    return out[:lim]


def fills(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    rows = adapter.fetch_my_trades(symbol=target, limit=int(limit or 100), env=selected)
    out = []
    for r in rows:
        t_sec = safe_float(r.get("create_time_ms") or r.get("create_time"), 0.0)
        ts_ms = int(t_sec if t_sec > 1e12 else t_sec * 1000)
        sz_signed = safe_float(r.get("size"), 0.0)
        out.append({
            "instId": str(r.get("contract") or ""),
            "ordId": str(r.get("order_id") or ""),
            "tradeId": str(r.get("id") or ""),
            "side": "buy" if sz_signed > 0 else "sell",
            "fillPx": str(r.get("price") or "0"),
            "fillSz": _fmt_num(abs(sz_signed)),
            "fee": str(r.get("fee") or "0"),
            "ts": str(ts_ms),
            "venue": "gate",
        })
    return out


def bills(
    *,
    inst_type: str | None = None,
    inst_id: str | None = None,
    mgn_mode: str | None = None,
    type: str | None = None,
    ccy: str | None = None,
    begin: Any = None,
    end: Any = None,
    limit: int = 100,
    before: str | None = None,
    after: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    rows = adapter.fetch_account_book(limit=int(limit or 100), env=selected)
    out = []
    for r in rows:
        t_sec = safe_float(r.get("time"), 0.0)
        out.append({
            "billId": str(r.get("id") or int(t_sec * 1000)),
            "ccy": "USDT",
            "type": str(r.get("type") or ""),
            "balChg": str(r.get("change") or "0"),
            "bal": str(r.get("balance") or "0"),
            "ts": str(int(t_sec * 1000)) if t_sec > 0 else "0",
            "notes": str(r.get("text") or ""),
        })
    return out


def positions_history(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    limit: int = 100,
    after: str | None = None,
    before: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    to_ts = None
    if after and str(after).isdigit():
        raw_num = int(after)
        to_ts = raw_num // 1000 if raw_num > 10**12 else raw_num
    rows = adapter.fetch_position_close(
        symbol=target,
        limit=int(limit or 100),
        to_ts=to_ts,
        env=selected,
    )
    out = []
    for r in rows:
        side_raw = str(r.get("side") or "").lower()
        t_sec = safe_float(r.get("time"), 0.0)
        ts_ms = str(int(t_sec * 1000)) if t_sec > 0 else "0"
        open_sec = safe_float(r.get("first_open_time"), 0.0)
        if open_sec > 1e12:
            open_ms_val = int(open_sec)
        elif open_sec > 0:
            open_ms_val = int(open_sec * 1000)
        else:
            open_ms_val = int(t_sec * 1000) if t_sec > 0 else 0
        c_ms = str(open_ms_val) if open_ms_val > 0 else ts_ms
        lev_val = safe_float(r.get("leverage"), 0.0)
        out.append({
            "posId": str(r.get("id") or f"{r.get('contract')}_{ts_ms}"),
            "instId": str(r.get("contract") or ""),
            "direction": "long" if "long" in side_raw else "short",
            "posSide": "long" if "long" in side_raw else "short",
            "lever": _fmt_num(lev_val) if lev_val > 0 else "",
            "openAvgPx": str((r.get("long_price") if "long" in side_raw else r.get("short_price")) or "0"),
            "closeAvgPx": str((r.get("short_price") if "long" in side_raw else r.get("long_price")) or "0"),
            "closeTotalPos": _fmt_num(abs(safe_float(r.get("accum_size") or r.get("max_size"), 0.0))),
            "realizedPnl": str(r.get("pnl") or "0"),
            "fee": str(r.get("pnl_fee") or "0"),
            "fundingFee": str(r.get("pnl_fund") or "0"),
            "cTime": c_ms,
            "uTime": ts_ms,
            "text": str(r.get("text") or ""),
            "_raw": dict(r),
        })
    return out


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
    out_row = {
        "ordId": oid,
        "clOrdId": str(res.get("text") or cl_ord_id or ""),
        "instId": target,
        "sCode": "0",
        "sMsg": "",
        "status": str(res.get("status") or ""),
        "venue": "gate",
    }

    if has_protection and not native_protection and oid and res.get("left") is None:
        try:
            res = adapter.fetch_order(oid, env=selected) or res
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
    adapter.cancel_order(target, ord_id, env=selected)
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
    signed_sz: int | None = None
    if new_sz is not None:
        sz_int = int(round(safe_float(new_sz)))
        if sz_int > 0:
            try:
                existing = adapter.fetch_order(ord_id, env=selected)
                if isinstance(existing, Mapping) and safe_float(existing.get("size"), 0.0) < 0:
                    sz_int = -sz_int
            except Exception:
                pass
        signed_sz = sz_int
    adapter.amend_order(
        ord_id,
        price=str(new_px) if new_px is not None else None,
        size=signed_sz,
        env=selected,
    )
    return [{"ordId": str(ord_id), "sCode": "0", "sMsg": ""}]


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
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    pside = str(pos_side or ("long" if str(side).lower() == "sell" else "short")).lower()

    from scripts.trader.brackets import align_protection_price, instrument_price_tick

    tick = instrument_price_tick(target)
    tp_num = align_protection_price(safe_float(tp_trigger_px, 0.0), tick, is_long=pside == "long")
    sl_num = align_protection_price(safe_float(sl_trigger_px, 0.0), tick, is_long=pside == "long")
    if tp_num <= 0 and sl_num <= 0:
        raise ValueError("place_algo_oco requires tp_trigger_px and/or sl_trigger_px")

    # Determine partial sized leg vs full-position auto_size/close (fail-closed if lookup fails)
    req_sz = int(round(safe_float(size, 0.0)))
    partial_sz: int | None = None
    if req_sz > 0:
        try:
            matching_pos = [
                p for p in positions(inst_id=target, env=selected)
                if str(p.get("posSide") or "net").lower() in {pside, "net"}
            ]
        except Exception as exc:
            raise RuntimeError(
                f"Gate positions() lookup failed for {target} ({pside}) with requested size={req_sz}: {exc}"
            ) from exc
        if matching_pos:
            pos_contracts = int(round(safe_float(matching_pos[0].get("pos"), 0.0)))
            if 0 < req_sz < pos_contracts:
                partial_sz = req_sz

    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "single"
    placed = adapter.attach_protective_orders(
        target,
        pside,
        tp_px=tp_num if tp_num > 0 else None,
        sl_px=sl_num if sl_num > 0 else None,
        price_type=_price_type_code(trigger_px_type),
        position_mode=pmode,
        size=partial_sz,
        env=selected,
    )
    sl_id = str(placed.get("sl") or "")
    tp_id = str(placed.get("tp") or "")
    if tp_num > 0 and sl_num > 0 and not (sl_id and tp_id):
        stray_id = sl_id or tp_id
        if stray_id:
            try:
                cancel_algo_orders(stray_id, inst_id=target, env=selected)
            except Exception:
                pass
        raise RuntimeError(
            f"Gate OCO incomplete for {target} ({pside}): expected both SL and TP legs, got sl={sl_id!r}, tp={tp_id!r}"
        )
    if (tp_num > 0 and not tp_id) or (sl_num > 0 and not sl_id):
        raise RuntimeError(
            f"Gate protective leg missing for {target} ({pside}): sl={sl_id!r}, tp={tp_id!r}"
        )
    algo_id = f"{sl_id}|{tp_id}" if (sl_id and tp_id) else (sl_id or tp_id)
    return [{
        "algoId": algo_id,
        "slAlgoId": sl_id,
        "tpAlgoId": tp_id,
        "instId": target,
        "sCode": "0",
        "sMsg": "",
    }]


def _infer_leg_role_and_side(
    raw: Mapping[str, Any],
    pos_by_key: Mapping[tuple[str, str], float],
) -> tuple[str, str, float]:
    """Return ``(pos_side, kind['sl'|'tp'|'unknown'], covered_contracts)``."""
    initial = raw.get("initial") if isinstance(raw.get("initial"), Mapping) else {}
    trigger = raw.get("trigger") if isinstance(raw.get("trigger"), Mapping) else {}
    contract = str(initial.get("contract") or "")
    auto_sz = str(initial.get("auto_size") or "").strip().lower()
    order_type = str(raw.get("order_type") or "").strip().lower()
    raw_size = safe_float(initial.get("size"), 0.0)
    text = str(initial.get("text") or "").lower()
    rule = int(safe_float(trigger.get("rule"), 0))

    if auto_sz == "close_long" or order_type == "close-long-order":
        pos_side = "long"
    elif auto_sz == "close_short" or order_type == "close-short-order":
        pos_side = "short"
    elif raw_size < 0:
        pos_side = "long"
    elif raw_size > 0:
        pos_side = "short"
    else:
        long_sz = pos_by_key.get((contract, "long"), 0.0)
        short_sz = pos_by_key.get((contract, "short"), 0.0)
        if long_sz > 0 and short_sz <= 0:
            pos_side = "long"
        elif short_sz > 0 and long_sz <= 0:
            pos_side = "short"
        else:
            pos_side = "long" if "short" not in text else "short"

    covered = abs(raw_size) if abs(raw_size) > 0 else pos_by_key.get((contract, pos_side), 0.0)

    if "tp" in text and "sl" not in text:
        kind = "tp"
    elif "sl" in text and "tp" not in text:
        kind = "sl"
    elif rule == GateAdapter.trigger_rule(pos_side, "tp"):
        kind = "tp"
    elif rule == GateAdapter.trigger_rule(pos_side, "sl"):
        kind = "sl"
    else:
        kind = "unknown"

    return pos_side, kind, covered


def pending_algo_orders(
    inst_id: str | None = None,
    *,
    inst_type: str = "SWAP",
    ord_type: str = "oco",
    limit: int = 100,
    before: str | None = None,
    after: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    raw_rows = adapter.fetch_price_orders(target, status="open", limit=int(limit or 100), env=selected)
    if not raw_rows:
        return []

    pos_by_key: dict[tuple[str, str], float] = {}
    try:
        for p in positions(inst_id=target, env=selected):
            pos_by_key[(str(p.get("instId") or ""), str(p.get("posSide") or "").lower())] = safe_float(p.get("pos"), 0.0)
    except Exception:
        pass

    buckets: dict[tuple[str, str, float, str], dict[str, list[dict[str, Any]]]] = {}
    for row in raw_rows:
        initial = row.get("initial") if isinstance(row.get("initial"), Mapping) else {}
        trigger = row.get("trigger") if isinstance(row.get("trigger"), Mapping) else {}
        contract = str(initial.get("contract") or target or "")
        pos_side, kind, covered = _infer_leg_role_and_side(row, pos_by_key)
        text = str(initial.get("text") or "")
        owned = bool(re.fullmatch(r"t-astra(?:tp|sl)\d+", text))
        auto_close = str(initial.get("auto_size") or "") in {"close_long", "close_short"}
        native_close = row.get("order_type") in {"close-long-order", "close-short-order"}
        reducing = any(str(initial.get(k)).lower() in {"1", "true"} for k in ("close", "reduce_only"))
        if kind not in {"tp", "sl"} or not (owned or auto_close or native_close or reducing):
            continue
        oid = str(row.get("id_string") or row.get("id") or "")
        trig_px = str(trigger.get("price") or "")
        c_sec = safe_float(row.get("create_time"), 0.0)
        exp_ttl = safe_float(trigger.get("expiration") or row.get("expiration"), 0.0)
        exp_abs = safe_float(row.get("expire_time"), 0.0)
        expire_sec = exp_abs if exp_abs > 0 else ((c_sec + exp_ttl) if c_sec > 0 and exp_ttl > 0 else 0.0)
        entry = {
            "id": oid,
            "px": trig_px,
            "cTime": int(c_sec * 1000) if c_sec > 0 else 0,
            "expiration": int(exp_ttl) if exp_ttl > 0 else (int(exp_abs) if exp_abs > 0 else None),
            "expireTime": str(int(expire_sec * 1000)) if expire_sec > 0 else None,
            "price_type": _GATE_PRICE_TYPE_NAMES.get(int(safe_float(trigger.get("price_type"), -1))),
            "size": abs(safe_float(initial.get("size"), 0.0)) or None,
            "dual_close": auto_close,
            "owned": owned,
        }
        parent = str(row.get("me_order_id") or "") if row.get("order_type") in {
            "close-long-order", "close-short-order",
        } else ""
        group = buckets.setdefault((contract, pos_side, round(covered, 8), parent), {"sl": [], "tp": []})
        if kind == "tp":
            group["tp"].append(entry)
        elif kind == "sl":
            group["sl"].append(entry)
        else:
            group["sl"].append(entry)

    out: list[dict[str, Any]] = []
    for (contract, pos_side, covered, _parent), group in buckets.items():
        sl_legs = sorted(group["sl"], key=lambda r: (r["cTime"], r["id"]))
        tp_legs = sorted(group["tp"], key=lambda r: (r["cTime"], r["id"]))
        close_side = "sell" if pos_side == "long" else "buy"
        pair_count = min(len(sl_legs), len(tp_legs))
        for i in range(pair_count):
            sl_row = sl_legs[i]
            tp_row = tp_legs[i]
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            exp_candidates = [int(v) for v in (sl_row.get("expiration"), tp_row.get("expiration")) if v]
            exp_ts_candidates = [int(v) for v in (sl_row.get("expireTime"), tp_row.get("expireTime")) if v]
            oco_row: dict[str, Any] = {
                "algoId": f"{sl_row['id']}|{tp_row['id']}",
                "slAlgoId": sl_row["id"],
                "slOwned": sl_row["owned"],
                "slOrderSize": sl_row["size"],
                "slDualClose": sl_row["dual_close"],
                "tpAlgoId": tp_row["id"],
                "tpOwned": tp_row["owned"],
                "instId": contract,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "oco",
                "sz": sz_str,
                "actualSz": sz_str,
                "slTriggerPx": sl_row["px"],
                "tpTriggerPx": tp_row["px"],
                "slTriggerPxType": sl_row["price_type"],
                "tpTriggerPxType": tp_row["price_type"],
                "slOrdPx": "-1",
                "tpOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(min(sl_row["cTime"], tp_row["cTime"])),
                "venue": "gate",
            }
            if exp_candidates:
                oco_row["expiration"] = min(exp_candidates)
            if exp_ts_candidates:
                oco_row["expireTime"] = str(min(exp_ts_candidates))
            out.append(oco_row)
        for sl_row in sl_legs[pair_count:]:
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            sl_only_row: dict[str, Any] = {
                "algoId": sl_row["id"],
                "slAlgoId": sl_row["id"],
                "slOwned": sl_row["owned"],
                "slOrderSize": sl_row["size"],
                "slDualClose": sl_row["dual_close"],
                "instId": contract,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "conditional",
                "sz": sz_str,
                "actualSz": sz_str,
                "slTriggerPx": sl_row["px"],
                "slTriggerPxType": sl_row["price_type"],
                "slOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(sl_row["cTime"]),
                "venue": "gate",
            }
            if sl_row.get("expiration"):
                sl_only_row["expiration"] = sl_row["expiration"]
            if sl_row.get("expireTime"):
                sl_only_row["expireTime"] = sl_row["expireTime"]
            out.append(sl_only_row)
        for tp_row in tp_legs[pair_count:]:
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            tp_only_row: dict[str, Any] = {
                "algoId": tp_row["id"],
                "tpAlgoId": tp_row["id"],
                "tpOwned": tp_row["owned"],
                "instId": contract,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "conditional",
                "sz": sz_str,
                "actualSz": sz_str,
                "tpTriggerPx": tp_row["px"],
                "tpTriggerPxType": tp_row["price_type"],
                "tpOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(tp_row["cTime"]),
                "venue": "gate",
            }
            if tp_row.get("expiration"):
                tp_only_row["expiration"] = tp_row["expiration"]
            if tp_row.get("expireTime"):
                tp_only_row["expireTime"] = tp_row["expireTime"]
            out.append(tp_only_row)
    return out


def cancel_algo_orders(
    algo_ids: Sequence[str | Mapping[str, Any]] | str,
    *,
    inst_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    raw_items = [algo_ids] if isinstance(algo_ids, str) else list(algo_ids)
    results: list[dict[str, Any]] = []
    for item in raw_items:
        raw_id = str(item.get("algoId") if isinstance(item, Mapping) else item or "")
        for part_id in (p.strip() for p in raw_id.split("|") if p.strip()):
            adapter.cancel_price_order(part_id, env=selected)
        results.append({"algoId": raw_id, "sCode": "0", "sMsg": ""})
    return results


def amend_algo_sl(
    algo_id: str,
    new_sl_trigger_px: Any,
    *,
    inst_id: str | None = None,
    new_sl_ord_px: Any = "-1",
    new_tp_trigger_px: Any = None,
    new_tp_ord_px: Any = None,
    req_id: str | None = None,
    new_sl_trigger_px_type: str | None = None,
    new_tp_trigger_px_type: str | None = None,
    cxl_on_fail: bool | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    parts = [p.strip() for p in str(algo_id or "").split("|") if p.strip()]
    sl_id = parts[0] if parts else ""
    tp_id = parts[1] if len(parts) > 1 else ""

    new_sl_id = sl_id
    new_tp_id = tp_id

    if sl_id and new_sl_trigger_px not in (None, "", "0", 0):
        sl_px_type = _price_type_code(new_sl_trigger_px_type) if new_sl_trigger_px_type else None
        try:
            adapter.amend_price_order(
                sl_id,
                trigger_price=str(new_sl_trigger_px),
                price_type=sl_px_type,
                env=selected,
            )
        except GateAPIError as exc:
            logger.warning("Gate price_orders/amend failed on %s (%s); fallback to replace-then-cancel", sl_id, exc)
            pos_side = ""
            target = _norm_inst(inst_id)
            if target:
                try:
                    existing = [
                        r for r in pending_algo_orders(target, env=selected)
                        if str(r.get("algoId")) == str(algo_id) or str(r.get("slAlgoId")) == sl_id
                    ]
                    if existing:
                        pos_side = str(existing[0].get("posSide") or "")
                except Exception:
                    pass
                if pos_side not in {"long", "short"}:
                    raise
                old_leg = existing[0]
                old_type = old_leg.get("slTriggerPxType") or "mark"
                res = adapter.place_price_order(
                    target,
                    pos_side,
                    trigger_px=float(new_sl_trigger_px),
                    kind="sl",
                    price_type=sl_px_type if sl_px_type is not None else _price_type_code(old_type),
                    size=old_leg.get("slOrderSize"),
                    position_mode="dual" if old_leg.get("slDualClose") else None,
                    env=selected,
                )
                replaced_sl = str(res.get("id") or "")
                if replaced_sl:
                    new_sl_id = replaced_sl
                if replaced_sl and replaced_sl != sl_id:
                    try:
                        adapter.cancel_price_order(sl_id, env=selected)
                    except Exception as cancel_err:
                        logger.warning("Gate replaced protection %s but old leg %s remains: %s", replaced_sl, sl_id, cancel_err)
            else:
                raise

    if tp_id and new_tp_trigger_px not in (None, "", "0", 0):
        tp_px_type = _price_type_code(new_tp_trigger_px_type) if new_tp_trigger_px_type else None
        adapter.amend_price_order(
            tp_id,
            trigger_price=str(new_tp_trigger_px),
            price_type=tp_px_type,
            env=selected,
        )

    updated_algo_id = f"{new_sl_id}|{new_tp_id}" if (new_sl_id and new_tp_id) else (new_sl_id or new_tp_id)
    return [{"algoId": updated_algo_id, "sCode": "0", "sMsg": ""}]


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
        try:
            for ao in pending_algo_orders(target, env=selected):
                ao_side = str(ao.get("posSide") or "net").lower()
                if want_side in ("net", ao_side):
                    cancel_algo_orders(str(ao.get("algoId")), inst_id=target, env=selected)
        except Exception as exc:
            logger.warning("Gate close_position price-order sweep failed for %s: %s", target, exc)

    pos_rows = positions(inst_id=target, env=selected)
    if want_side in ("long", "short"):
        pos_rows = [p for p in pos_rows if str(p.get("posSide") or "net").lower() in {want_side, "net"}]
    if not pos_rows:
        return []

    results: list[dict[str, Any]] = []
    for p in pos_rows:
        raw = p.get("_raw") if isinstance(p.get("_raw"), Mapping) else {}
        pside = str(p.get("posSide") or "long").lower()
        pmode = "dual" if str(raw.get("mode") or "").startswith("dual") else (
            adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "single"
        )
        close_side = "sell" if pside == "long" else "buy"
        if pmode == "dual":
            res = adapter.place_order(
                target,
                close_side,
                0,
                price=None,
                tif="ioc",
                reduce_only=True,
                auto_size="close_long" if pside == "long" else "close_short",
                text=cl_ord_id or "",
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
                text=cl_ord_id or "",
                env=selected,
            )
        results.append({
            "instId": target,
            "posSide": pside,
            "ordId": str(res.get("id_string") or res.get("id") or ""),
            "sCode": "0",
            "sMsg": "",
        })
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
