"""Binance USDⓈ-M perpetual normalized REST facade matching ``scripts/okx_rest.py``."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.base import canonical_base
from astra_backend.exchanges.binance import BinanceAPIError, BinanceAdapter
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


def _adapter_for(selected: OKXEnvironment) -> BinanceAdapter:
    return BinanceAdapter(environment=selected.mode)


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
    symbols = [_norm_inst(inst_id)] if inst_id else _pool_symbols()
    lim = max(1, int(limit or 100))
    per_sym_limit = max(20, lim) if inst_id else min(50, lim)
    end_ms = int(after) if (after and str(after).isdigit()) else None
    rows: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym:
            continue
        try:
            kwargs: dict[str, Any] = {"symbol": sym, "limit": per_sym_limit, "env": selected}
            if end_ms is not None:
                kwargs["end_time"] = end_ms - 1
            batch = adapter.fetch_orders_history(**kwargs)
        except TypeError:
            batch = adapter.fetch_orders_history(symbol=sym, limit=per_sym_limit, env=selected)
        except Exception:
            if inst_id:
                raise
            continue
        for r in batch:
            if not isinstance(r, Mapping):
                continue
            norm = _normalize_order_row(r)
            if end_ms is not None:
                u_ms = int(safe_float(norm.get("uTime") or norm.get("cTime"), 0.0))
                if u_ms >= end_ms:
                    continue
            rows.append(norm)
    if state:
        rows = [r for r in rows if r.get("state") == state]
    rows.sort(key=lambda r: int(r.get("uTime") or 0), reverse=True)
    return rows[:lim]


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
    symbols = [_norm_inst(inst_id)] if inst_id else _pool_symbols()
    out: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym:
            continue
        try:
            batch = adapter.fetch_user_trades(symbol=sym, limit=int(limit or 100), env=selected)
        except Exception:
            if inst_id:
                raise
            continue
        for r in batch:
            out.append({
                "instId": str(r.get("symbol") or sym),
                "ordId": str(r.get("orderId") or ""),
                "tradeId": str(r.get("id") or ""),
                "side": str(r.get("side") or "").lower(),
                "fillPx": str(r.get("price") or "0"),
                "fillSz": _fmt_num(abs(safe_float(r.get("qty"), 0.0))),
                "fee": _fmt_num(-abs(safe_float(r.get("commission"), 0.0))),
                "ts": str(int(safe_float(r.get("time"), 0.0))),
                "venue": "binance",
            })
    out.sort(key=lambda r: int(r.get("ts") or 0), reverse=True)
    return out[: int(limit or 100)]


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
    target = _norm_inst(inst_id) if inst_id else None
    rows = adapter.fetch_income(symbol=target, limit=int(limit or 100), env=selected)
    out = []
    for r in rows:
        t_ms = int(safe_float(r.get("time"), 0.0))
        out.append({
            "billId": str(r.get("tranId") or f"{t_ms}_{r.get('incomeType')}"),
            "ccy": str(r.get("asset") or "USDT"),
            "type": str(r.get("incomeType") or ""),
            "balChg": str(r.get("income") or "0"),
            "bal": "0",
            "ts": str(t_ms),
            "notes": str(r.get("info") or r.get("symbol") or ""),
        })
    return out


def _fetch_symbol_leverage_map(adapter: BinanceAdapter, selected: OKXEnvironment) -> dict[str, float]:
    """Best-effort fetch of configured symbol leverage from /fapi/v2/positionRisk (returns all symbols including flat)."""
    if not hasattr(adapter, "signed_request"):
        return {}
    try:
        try:
            raw_rows = adapter.signed_request("GET", "/fapi/v2/positionRisk", env=selected)
        except BinanceAPIError as exc:
            if exc.status == 404:
                raw_rows = adapter.signed_request("GET", "/fapi/v3/positionRisk", env=selected)
            else:
                return {}
    except Exception:
        return {}
    lev_map: dict[str, float] = {}
    for row in raw_rows if isinstance(raw_rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        lev = safe_float(row.get("leverage"), 0.0)
        if sym and lev > 0:
            lev_map[sym] = lev
    return lev_map


def positions_history(
    *,
    inst_type: str = "SWAP",
    inst_id: str | None = None,
    limit: int = 100,
    after: str | None = None,
    before: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    """Reconstruct closed-position records from Binance ``/fapi/v1/userTrades`` fills.

    Uses chronological FIFO lot reconstruction across BOTH opening (realizedPnl == 0)
    and closing fills so each closed record gets its real ``cTime`` (open timestamp),
    real ``open_fee`` + ``close_fee``, partial-close flag, and merges simultaneous
    multi-leg protective closes within a 3-second window into a single exit event.
    """
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    end_ms = int(after) if (after and str(after).isdigit()) else None

    if inst_id:
        symbols = [_norm_inst(inst_id)]
    else:
        seen_syms: list[str] = []
        try:
            incomes = adapter.fetch_income(income_type="REALIZED_PNL", limit=100, env=selected)
            for inc in incomes:
                sym = str(inc.get("symbol") or "").strip().upper()
                if sym and sym not in seen_syms:
                    seen_syms.append(sym)
        except Exception:
            pass
        for sym in _pool_symbols():
            if sym and sym not in seen_syms:
                seen_syms.append(sym)
        symbols = seen_syms

    leverage_by_symbol = _fetch_symbol_leverage_map(adapter, selected)

    events: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym:
            continue
        try:
            page_limit = min(1000, max(int(limit or 100) * 5, 500))
            trades: list[dict[str, Any]] = []
            seen_trade_keys: set[tuple[Any, ...]] = set()
            cursor_end = (end_ms - 1) if end_ms else None
            for _page in range(3):
                batch = adapter.fetch_user_trades(
                    symbol=sym,
                    limit=page_limit,
                    end_time=cursor_end,
                    env=selected,
                )
                if not isinstance(batch, list) or not batch:
                    break
                earliest_ts = None
                for row in batch:
                    if not isinstance(row, Mapping):
                        continue
                    t_key = (row.get("id"), row.get("orderId"), row.get("time"))
                    if t_key in seen_trade_keys:
                        continue
                    seen_trade_keys.add(t_key)
                    trades.append(dict(row))
                    r_ts = int(safe_float(row.get("time"), 0.0))
                    if r_ts > 0 and (earliest_ts is None or r_ts < earliest_ts):
                        earliest_ts = r_ts
                if len(batch) < page_limit or earliest_ts is None or (cursor_end is not None and earliest_ts >= cursor_end):
                    break
                cursor_end = earliest_ts - 1
        except Exception:
            if inst_id:
                raise
            continue

        # Sort chronologically so FIFO opening lots precede their closing fills.
        sorted_trades = sorted(
            (t for t in (trades or []) if isinstance(t, Mapping)),
            key=lambda tr: (int(safe_float(tr.get("time"), 0.0)), int(safe_float(tr.get("id"), 0.0))),
        )

        # FIFO open lots per direction ("long" / "short")
        open_lots: dict[str, list[dict[str, Any]]] = {"long": [], "short": []}
        order_buckets: dict[tuple[str, str], dict[str, Any]] = {}
        order_sequence: list[tuple[str, str]] = []

        for tr in sorted_trades:
            ts_ms = int(safe_float(tr.get("time"), 0.0))
            qty = abs(safe_float(tr.get("qty"), 0.0))
            px = safe_float(tr.get("price"), 0.0)
            rpnl = safe_float(tr.get("realizedPnl"), 0.0)
            comm_abs = abs(safe_float(tr.get("commission"), 0.0))
            pside_raw = str(tr.get("positionSide") or "BOTH").strip().upper()
            side_raw = str(tr.get("side") or "").strip().upper()
            symbol = str(tr.get("symbol") or sym).strip().upper()

            if pside_raw in ("LONG", "SHORT"):
                is_closing = (
                    (pside_raw == "LONG" and side_raw == "SELL")
                    or (pside_raw == "SHORT" and side_raw == "BUY")
                    or abs(rpnl) > 1e-12
                )
            else:
                opp_dir = "long" if side_raw == "SELL" else "short"
                same_dir = "long" if side_raw == "BUY" else "short"
                is_closing = (
                    abs(rpnl) > 1e-12
                    or bool(tr.get("reduceOnly"))
                    or (bool(open_lots[opp_dir]) and not open_lots[same_dir])
                )

            if not is_closing:
                # Opening fill: track in FIFO lot queue for real cTime & open_fee attribution.
                if qty > 1e-12:
                    if pside_raw in ("LONG", "SHORT"):
                        open_dir = pside_raw.lower()
                    else:
                        open_dir = "long" if side_raw == "BUY" else "short"
                    open_lots[open_dir].append({
                        "qty": qty,
                        "px": px,
                        "ts": ts_ms,
                        "fee_rem": comm_abs,
                    })
                continue

            if end_ms is not None and ts_ms >= end_ms:
                continue

            if pside_raw in ("LONG", "SHORT"):
                direction = pside_raw.lower()
            else:
                # One-Way mode: closing a long sells; closing a short buys
                direction = "long" if side_raw == "SELL" else "short"

            # Consume FIFO lots to recover true open timestamp & pro-rata open commission.
            lot_queue = open_lots[direction]
            need = qty
            consumed_open_ts = 0
            consumed_open_fee = 0.0
            while need > 1e-12 and lot_queue:
                lot = lot_queue[0]
                if consumed_open_ts == 0 and lot["ts"] > 0:
                    consumed_open_ts = int(lot["ts"])
                lot_q = float(lot["qty"])
                if lot_q <= need + 1e-12:
                    consumed_open_fee += float(lot["fee_rem"])
                    need = max(0.0, need - lot_q)
                    lot_queue.pop(0)
                else:
                    frac = need / lot_q
                    fee_part = float(lot["fee_rem"]) * frac
                    consumed_open_fee += fee_part
                    lot["fee_rem"] = max(0.0, float(lot["fee_rem"]) - fee_part)
                    lot["qty"] = lot_q - need
                    need = 0.0
            rem_after = sum(float(l["qty"]) for l in lot_queue)
            is_partial_now = rem_after > max(1e-8, qty * 0.01)

            oid = str(tr.get("orderId") or tr.get("id") or ts_ms)
            bkey = (direction, oid)
            if bkey not in order_buckets:
                order_buckets[bkey] = {
                    "symbol": symbol,
                    "order_id": oid,
                    "order_ids": [oid],
                    "direction": direction,
                    "qty": 0.0,
                    "quote": 0.0,
                    "realized_pnl": 0.0,
                    "open_fee": 0.0,
                    "close_fee": 0.0,
                    "lot_open_ts": consumed_open_ts,
                    "min_ts": ts_ms,
                    "max_ts": ts_ms,
                    "is_partial_close": is_partial_now,
                }
                order_sequence.append(bkey)
            bucket = order_buckets[bkey]
            bucket["qty"] += qty
            bucket["quote"] += qty * px
            bucket["realized_pnl"] += rpnl
            bucket["open_fee"] += consumed_open_fee
            bucket["close_fee"] += comm_abs
            bucket["is_partial_close"] = is_partial_now
            if consumed_open_ts > 0 and (bucket["lot_open_ts"] == 0 or consumed_open_ts < bucket["lot_open_ts"]):
                bucket["lot_open_ts"] = consumed_open_ts
            if ts_ms < bucket["min_ts"]:
                bucket["min_ts"] = ts_ms
            if ts_ms > bucket["max_ts"]:
                bucket["max_ts"] = ts_ms

        # Merge simultaneous multi-leg close orders of the same position within <= 3s window
        sym_events = sorted(order_buckets.values(), key=lambda it: (str(it["direction"]), int(it["min_ts"])))
        merged_sym: list[dict[str, Any]] = []
        for ev in sym_events:
            if merged_sym:
                prev = merged_sym[-1]
                same_dir = prev["direction"] == ev["direction"]
                prev_open = int(prev["lot_open_ts"] or 0)
                ev_open = int(ev["lot_open_ts"] or 0)
                same_lot = (
                    prev_open == ev_open
                    or prev_open == 0
                    or ev_open == 0
                    or (
                        abs(prev_open - ev_open) <= 300_000
                        and max(prev_open, ev_open) <= min(int(prev["min_ts"]), int(ev["min_ts"]))
                    )
                )
                near_ts = abs(int(ev["min_ts"]) - int(prev["max_ts"])) <= 3000
                if same_dir and same_lot and near_ts:
                    prev["qty"] += ev["qty"]
                    prev["quote"] += ev["quote"]
                    prev["realized_pnl"] += ev["realized_pnl"]
                    prev["open_fee"] += ev["open_fee"]
                    prev["close_fee"] += ev["close_fee"]
                    if ev["lot_open_ts"] > 0 and (prev["lot_open_ts"] == 0 or ev["lot_open_ts"] < prev["lot_open_ts"]):
                        prev["lot_open_ts"] = ev["lot_open_ts"]
                    prev["min_ts"] = min(prev["min_ts"], ev["min_ts"])
                    prev["max_ts"] = max(prev["max_ts"], ev["max_ts"])
                    prev["is_partial_close"] = ev["is_partial_close"]
                    for oid in ev["order_ids"]:
                        if oid not in prev["order_ids"]:
                            prev["order_ids"].append(oid)
                    continue
            merged_sym.append(ev)
        events.extend(merged_sym)

    funding_by_symbol: dict[str, list[tuple[int, float]]] = {}
    try:
        ff_rows = adapter.fetch_income(income_type="FUNDING_FEE", limit=200, env=selected)
        for inc in ff_rows if isinstance(ff_rows, list) else []:
            if not isinstance(inc, Mapping):
                continue
            if str(inc.get("incomeType") or "FUNDING_FEE").strip().upper() != "FUNDING_FEE":
                continue
            sym = str(inc.get("symbol") or "").strip().upper()
            t_ms = int(safe_float(inc.get("time"), 0.0))
            amt = safe_float(inc.get("income"), 0.0)
            if sym and t_ms > 0:
                funding_by_symbol.setdefault(sym, []).append((t_ms, amt))
    except Exception:
        funding_by_symbol = {}

    events.sort(key=lambda it: (str(it["symbol"]), int(it["max_ts"])))
    funding_by_key: dict[tuple[str, str], float] = {}
    prev_close_by_sym: dict[str, int] = {}
    for item in events:
        sym = str(item["symbol"]).upper()
        u_ms = int(item["max_ts"])
        lot_open = int(item.get("lot_open_ts") or 0)
        fallback_start = prev_close_by_sym.get(sym, int(item["min_ts"]) - 8 * 3600 * 1000)
        win_start = max(lot_open, prev_close_by_sym.get(sym, 0)) if lot_open > 0 else fallback_start
        ff_sum = sum(
            amt
            for f_ts, amt in funding_by_symbol.get(sym, ())
            if win_start < f_ts <= u_ms
        )
        funding_by_key[(sym, str(item["order_id"]))] = ff_sum
        prev_close_by_sym[sym] = u_ms

    out: list[dict[str, Any]] = []
    for item in events:
        qty = item["qty"]
        close_px = (item["quote"] / qty) if qty > 0 else 0.0
        rpnl = item["realized_pnl"]
        if qty > 0 and close_px > 0:
            if item["direction"] == "long":
                open_px = max(0.0, close_px - (rpnl / qty))
            else:
                open_px = max(0.0, close_px + (rpnl / qty))
        else:
            open_px = 0.0
        u_ms = int(item["max_ts"])
        lot_open = int(item.get("lot_open_ts") or 0)
        c_ms = lot_open if lot_open > 0 else int(item["min_ts"])
        open_fee = round(float(item["open_fee"]), 6)
        close_fee = round(float(item["close_fee"]), 6)
        total_fee = -(open_fee + close_fee)
        ff_val = funding_by_key.get((str(item["symbol"]).upper(), str(item["order_id"])), 0.0)
        sym_lev = leverage_by_symbol.get(str(item["symbol"]).upper(), 0.0)
        out.append({
            "posId": f"{item['symbol']}_{item['order_id']}_{u_ms}",
            "instId": item["symbol"],
            "direction": item["direction"],
            "posSide": item["direction"],
            "lever": _fmt_num(sym_lev) if sym_lev > 0 else "",
            "openAvgPx": _fmt_num(round(open_px, 6)) if open_px > 0 else "0",
            "closeAvgPx": _fmt_num(round(close_px, 6)) if close_px > 0 else "0",
            "closeTotalPos": _fmt_num(qty),
            "realizedPnl": _fmt_num(round(rpnl, 6)),
            "openFee": _fmt_num(open_fee) if lot_open > 0 else "",
            "closeFee": _fmt_num(close_fee),
            "fee": _fmt_num(round(total_fee, 6)),
            "fundingFee": _fmt_num(round(ff_val, 6)),
            "cTime": str(c_ms),
            "uTime": str(u_ms),
            "isPartialClose": bool(item.get("is_partial_close")),
            "_raw": {
                "orderId": item["order_id"],
                "orderIds": list(item["order_ids"]),
                "symbol": item["symbol"],
                "qty": qty,
                "realizedPnl": rpnl,
                "openFee": open_fee if lot_open > 0 else None,
                "closeFee": close_fee,
                "commission": total_fee,
                "openTimeEstimated": lot_open <= 0,
                "isPartialClose": bool(item.get("is_partial_close")),
            },
        })
    out.sort(key=lambda r: int(r.get("uTime") or 0), reverse=True)
    return out[: int(limit or 100)]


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
        result_response=has_protection and otype in {"market", "ioc"},
        env=selected,
    )
    oid = str(res.get("orderId") or "")
    out_row = {
        "ordId": oid,
        "clOrdId": str(res.get("clientOrderId") or cl_ord_id or ""),
        "instId": target,
        "sCode": "0",
        "sMsg": "",
        "status": str(res.get("status") or ""),
        "venue": "binance",
    }

    if has_protection and oid and otype in {"market", "ioc"} and res.get("executedQty") is None:
        try:
            res = adapter.fetch_order(target, oid, env=selected) or res
        except Exception as exc:
            out_row.update(protectionStatus="unverified", protectionError=f"成交数量未确认: {exc}")
            return [out_row]
    if has_protection and otype in {"market", "ioc"} and res.get("executedQty") is None:
        out_row.update(protectionStatus="unverified", protectionError="交易所尚未返回成交数量")
        return [out_row]
    filled_qty = safe_float(res.get("executedQty"), 0.0)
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
    adapter.cancel_order(target, ord_id, client_order_id=cl_ord_id, env=selected)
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
    adapter.amend_order(target, ord_id, side=side, quantity=qty, price=px, env=selected)
    return [{"ordId": str(ord_id), "sCode": "0", "sMsg": ""}]


def _protection_position_quantity(target: str, pos_side: str, *, env: OKXEnvironment) -> float:
    for row in positions(inst_id=target, env=env):
        quantity = safe_float(row.get("pos"), 0.0)
        reported_direction = str(row.get("posSide") or "net").lower()
        if reported_direction == "net":
            reported_direction = "long" if quantity > 0 else "short"
        if reported_direction == pos_side and abs(quantity) > 0:
            return abs(quantity)
    raise LookupError(f"Binance {target} has no confirmed {pos_side} position for protection")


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

    req_sz = safe_float(size, 0.0)
    if req_sz <= 0:
        raise ValueError("Binance protection requires a positive position size")
    pos_qty = _protection_position_quantity(target, pside, env=selected)
    partial_qty = req_sz if req_sz < pos_qty - 1e-12 else None

    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"
    placed = adapter.attach_protective_orders(
        target,
        pside,
        tp_px=tp_num if tp_num > 0 else None,
        sl_px=sl_num if sl_num > 0 else None,
        working_type=_working_type(trigger_px_type),
        position_mode=pmode,
        quantity=partial_qty,
        env=selected,
    )
    sl_id = str(placed.get("sl") or "")
    tp_id = str(placed.get("tp") or "")
    if (sl_num > 0 and not sl_id) or (tp_num > 0 and not tp_id):
        raise RuntimeError(f"Binance {target} did not confirm all requested protection legs")
    algo_id = f"{sl_id}|{tp_id}" if (sl_id and tp_id) else (sl_id or tp_id)
    return [{
        "algoId": algo_id,
        "slAlgoId": sl_id,
        "tpAlgoId": tp_id,
        "instId": target,
        "sCode": "0",
        "sMsg": "",
    }]


def _infer_algo_role_and_side(
    raw: Mapping[str, Any],
    pos_by_key: Mapping[tuple[str, str], float],
) -> tuple[str, str, float]:
    symbol = str(raw.get("symbol") or "")
    pside_raw = str(raw.get("positionSide") or "BOTH").strip().upper()
    side_raw = str(raw.get("side") or "").strip().upper()
    otype_raw = str(raw.get("orderType") or raw.get("type") or "").strip().upper()

    if pside_raw in ("LONG", "SHORT"):
        pos_side = pside_raw.lower()
    elif side_raw == "SELL":
        pos_side = "long"
    elif side_raw == "BUY":
        pos_side = "short"
    else:
        pos_side = "long"

    qty_val = safe_float(raw.get("quantity"), 0.0)
    covered = abs(qty_val) if qty_val > 0 else pos_by_key.get((symbol, pos_side), 0.0)

    if "TAKE_PROFIT" in otype_raw:
        kind = "tp"
    elif "STOP" in otype_raw or "TRAILING" in otype_raw:
        kind = "sl"
    else:
        kind = "sl"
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
    raw_rows = adapter.fetch_open_algo_orders(target, env=selected)
    if not raw_rows:
        return []

    pos_by_key: dict[tuple[str, str], float] = {}
    try:
        for p in positions(inst_id=target, env=selected):
            pos_by_key[(str(p.get("instId") or ""), str(p.get("posSide") or "net").lower())] = safe_float(p.get("pos"), 0.0)
    except Exception:
        pass

    buckets: dict[tuple[str, str, float], dict[str, list[dict[str, Any]]]] = {}
    for row in raw_rows:
        symbol = str(row.get("symbol") or target or "")
        position_side = str(row.get("positionSide") or "BOTH").upper()
        side = str(row.get("side") or "").upper()
        order_type = str(row.get("orderType") or row.get("type") or "").upper()
        reducing = (position_side == "LONG" and side == "SELL") or (position_side == "SHORT" and side == "BUY")
        reducing = reducing or any(str(row.get(k)).lower() in {"1", "true"} for k in ("reduceOnly", "closePosition"))
        if not reducing or order_type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT"}:
            continue
        pos_side, kind, covered = _infer_algo_role_and_side(row, pos_by_key)
        aid = str(row.get("algoId") or row.get("clientAlgoId") or "")
        trig_px = str(row.get("triggerPrice") or "")
        c_ms = int(safe_float(row.get("createTime"), 0.0))
        entry = {
            "id": aid,
            "px": trig_px,
            "cTime": c_ms,
            "symbol": symbol,
            "qty": safe_float(row.get("quantity"), 0.0),
            "close_pos": bool(row.get("closePosition")),
            "owned": bool(re.search(r"(?:^|-)astra(?:tp|sl)\d+$", str(row.get("clientAlgoId") or ""))),
            "price_type": str(row.get("workingType") or "").lower(),
        }
        group = buckets.setdefault((symbol, pos_side, round(covered, 8)), {"sl": [], "tp": []})
        if kind == "tp":
            group["tp"].append(entry)
        else:
            group["sl"].append(entry)

    out: list[dict[str, Any]] = []
    for (symbol, pos_side, covered), group in buckets.items():
        sl_legs = sorted(group["sl"], key=lambda r: (r["cTime"], r["id"]))
        tp_legs = sorted(group["tp"], key=lambda r: (r["cTime"], r["id"]))
        close_side = "sell" if pos_side == "long" else "buy"
        pair_count = min(len(sl_legs), len(tp_legs))
        for i in range(pair_count):
            sl_row = sl_legs[i]
            tp_row = tp_legs[i]
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            out.append({
                "algoId": f"{sl_row['id']}|{tp_row['id']}",
                "slAlgoId": sl_row["id"],
                "slOwned": sl_row["owned"],
                "tpAlgoId": tp_row["id"],
                "tpOwned": tp_row["owned"],
                "instId": symbol,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "oco",
                "sz": sz_str,
                "actualSz": sz_str,
                "slTriggerPx": sl_row["px"],
                "tpTriggerPx": tp_row["px"],
                "slOrdPx": "-1",
                "tpOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(min(sl_row["cTime"], tp_row["cTime"])),
                "venue": "binance",
            })
        for sl_row in sl_legs[pair_count:]:
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            out.append({
                "algoId": sl_row["id"],
                "slAlgoId": sl_row["id"],
                "slOwned": sl_row["owned"],
                "instId": symbol,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "conditional",
                "sz": sz_str,
                "actualSz": sz_str,
                "slTriggerPx": sl_row["px"],
                "slOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(sl_row["cTime"]),
                "venue": "binance",
            })
        for tp_row in tp_legs[pair_count:]:
            sz_str = _fmt_num(covered) if covered > 0 else "0"
            out.append({
                "algoId": tp_row["id"],
                "tpAlgoId": tp_row["id"],
                "tpOwned": tp_row["owned"],
                "instId": symbol,
                "posSide": pos_side,
                "side": close_side,
                "ordType": "conditional",
                "sz": sz_str,
                "actualSz": sz_str,
                "tpTriggerPx": tp_row["px"],
                "tpOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(tp_row["cTime"]),
                "venue": "binance",
            })
    return out


def cancel_algo_orders(
    algo_ids: Sequence[str | Mapping[str, Any]] | str,
    *,
    inst_id: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id) if inst_id else None
    raw_items = [algo_ids] if isinstance(algo_ids, str) else list(algo_ids)
    results: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            raw_id = str(item.get("algoId") or "")
            item_inst = _norm_inst(item.get("instId")) if item.get("instId") else target
        else:
            raw_id = str(item or "")
            item_inst = target
        for part_id in (p.strip() for p in raw_id.split("|") if p.strip()):
            adapter.cancel_algo_order(part_id, symbol=item_inst, env=selected)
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
    """Replace-then-cancel ratchet on ``/fapi/v1/algoOrder`` so protection never drops."""
    selected = _resolve_env(env)
    adapter = _adapter_for(selected)
    target = _norm_inst(inst_id)
    if not target:
        raise ValueError("Binance amend_algo_sl requires inst_id")
    parts = [p.strip() for p in str(algo_id or "").split("|") if p.strip()]
    sl_id = parts[0] if parts else ""
    tp_id = parts[1] if len(parts) > 1 else ""

    open_algos = adapter.fetch_open_algo_orders(target, env=selected)
    by_id = {str(r.get("algoId") or r.get("clientAlgoId") or ""): r for r in open_algos}
    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"

    def _infer_side_and_qty(old_id: str) -> tuple[str, Any, str]:
        row = by_id.get(old_id)
        if row:
            ps_raw = str(row.get("positionSide") or "BOTH").upper()
            if ps_raw in ("LONG", "SHORT"):
                inferred_side = ps_raw.lower()
            else:
                inferred_side = "long" if str(row.get("side") or "").upper() == "SELL" else "short"
            full_close = str(row.get("closePosition")).lower() in {"1", "true"}
            qty = safe_float(row.get("quantity"), 0.0)
            if not full_close and qty <= 0:
                raise ValueError(f"Binance protection leg {old_id} has no confirmed quantity")
            return inferred_side, None if full_close else qty, str(row.get("workingType") or "MARK_PRICE")
        raise LookupError(f"Binance protection leg {old_id} is no longer open")

    def _replace_leg(old_id: str, new_px: Any, kind: str, px_type: str | None) -> str:
        pside, qty_override, working_type = _infer_side_and_qty(old_id)
        price_type = _working_type(px_type) if px_type else working_type
        try:
            placed = adapter.place_algo_order(
                target, pside, trigger_px=float(new_px), kind=kind,
                working_type=price_type, quantity=qty_override, position_mode=pmode, env=selected,
            )
        except BinanceAPIError as exc:
            if str(exc.code) != "-4130" or qty_override is not None:
                raise
            # Binance accepts only one closePosition order in the same trigger direction.
            # Install a quantity-based reduction before removing the existing close-all leg.
            quantity = _protection_position_quantity(target, pside, env=selected)
            placed = adapter.place_algo_order(
                target, pside, trigger_px=float(new_px), kind=kind,
                working_type=price_type, quantity=quantity, position_mode=pmode, env=selected,
            )
        new_id = str(placed.get("algoId") or placed.get("clientAlgoId") or "")
        if not new_id:
            raise RuntimeError("Binance protection replacement returned no order ID")
        if new_id and new_id != old_id:
            try:
                adapter.cancel_algo_order(old_id, symbol=target, env=selected)
            except Exception as exc:
                logger.warning("Binance replaced protection %s but old leg %s remains: %s", new_id, old_id, exc)
        return new_id

    new_sl_id = sl_id
    if sl_id and new_sl_trigger_px not in (None, "", "0", 0):
        replaced = _replace_leg(sl_id, new_sl_trigger_px, "sl", new_sl_trigger_px_type)
        if replaced:
            new_sl_id = replaced

    new_tp_id = tp_id
    if tp_id and new_tp_trigger_px not in (None, "", "0", 0):
        replaced_tp = _replace_leg(tp_id, new_tp_trigger_px, "tp", new_tp_trigger_px_type)
        if replaced_tp:
            new_tp_id = replaced_tp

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
            logger.warning("Binance close_position open-order sweep failed for %s: %s", target, exc)
        try:
            for ao in pending_algo_orders(target, env=selected):
                ao_side = str(ao.get("posSide") or "net").lower()
                if want_side in ("net", ao_side):
                    cancel_algo_orders(str(ao.get("algoId")), inst_id=target, env=selected)
        except Exception as exc:
            logger.warning("Binance close_position algo-order sweep failed for %s: %s", target, exc)

    pos_rows = positions(inst_id=target, env=selected)
    if want_side in ("long", "short"):
        pos_rows = [p for p in pos_rows if str(p.get("posSide") or "net").lower() in {want_side, "net"}]
    if not pos_rows:
        return []

    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"
    results: list[dict[str, Any]] = []
    for p in pos_rows:
        raw = p.get("_raw") if isinstance(p.get("_raw"), Mapping) else {}
        pside = str(p.get("posSide") or "long").lower()
        qty = abs(safe_float(raw.get("positionAmt"), safe_float(p.get("pos"), 0.0)))
        if qty <= 0:
            continue
        close_side = "sell" if pside == "long" else "buy"
        raw_ps = str(raw.get("positionSide") or "BOTH").upper()
        use_hedge = pmode == "hedge" or raw_ps in ("LONG", "SHORT")
        res = adapter.place_order(
            target,
            side=close_side,
            quantity=qty,
            price=None,
            order_type="MARKET",
            position_side=("LONG" if pside == "long" else "SHORT") if use_hedge else None,
            reduce_only=not use_hedge,
            client_order_id=cl_ord_id or "",
            env=selected,
        )
        results.append({
            "instId": target,
            "posSide": pside,
            "ordId": str(res.get("orderId") or ""),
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
