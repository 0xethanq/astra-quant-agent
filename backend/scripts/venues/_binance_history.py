"""Binance USDⓈ-M order/fill/income/position history helpers (edition-scoped)."""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Mapping

from astra_backend.exchanges.binance import BinanceAPIError
from astra_backend.math_utils import safe_float

try:
    from scripts.okx_runtime import OKXEnvironment
except ImportError:  # pragma: no cover - scripts/ on sys.path
    from okx_runtime import OKXEnvironment


def _br():
    try:
        from scripts.venues import binance_rest as br
    except ImportError:
        from venues import binance_rest as br  # type: ignore[no-redef]
    return br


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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    symbols = [br._norm_inst(inst_id)] if inst_id else br._pool_symbols()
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
        except Exception as exc:
            if inst_id or "-1121" not in str(exc):
                raise
            continue
        for r in batch:
            if not isinstance(r, Mapping):
                continue
            norm = br._normalize_order_row(r)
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
    order_id: str | None = None,
    after: str | None = None,
    env: OKXEnvironment | None = None,
) -> list[dict[str, Any]]:
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    symbols = [br._norm_inst(inst_id)] if inst_id else br._pool_symbols()
    out: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym:
            continue
        try:
            batch = adapter.fetch_user_trades(symbol=sym, limit=int(limit or 100), env=selected,
                                              order_id=order_id, start_time=begin, end_time=end)
        except Exception as exc:
            if inst_id or "-1121" not in str(exc):
                raise
            continue
        for r in batch:
            out.append({
                "instId": str(r.get("symbol") or sym),
                "ordId": str(r.get("orderId") or ""),
                "tradeId": str(r["id"]) if r.get("id") is not None else "",
                "side": str(r.get("side") or "").lower(),
                "fillPx": str(r.get("price") or "0"),
                "fillSz": str(Decimal(str(r["qty"])).copy_abs()),
                "fee": str(Decimal(str(r["commission"])).copy_negate()) if r.get("commission") is not None else None,
                "feeCcy": r.get("commissionAsset"),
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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    target = br._norm_inst(inst_id) if inst_id else None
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


def _fetch_symbol_leverage_map(adapter: Any, selected: OKXEnvironment) -> dict[str, float]:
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
    """Reconstruct closed-position records from Binance ``/fapi/v1/userTrades`` fills."""
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    end_ms = int(after) if (after and str(after).isdigit()) else None

    if inst_id:
        symbols = [br._norm_inst(inst_id)]
    else:
        seen_syms: list[str] = []
        try:
            incomes = adapter.fetch_income(income_type="REALIZED_PNL", limit=100, env=selected)
            for inc in incomes:
                sym = str(inc.get("symbol") or "").strip().upper()
                if sym and sym not in seen_syms:
                    seen_syms.append(sym)
        except Exception as exc:
            logging.getLogger(__name__).debug("Binance income symbol discovery skipped: %s", exc)
        for sym in br._pool_symbols():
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
        except Exception as exc:
            if inst_id or "-1121" not in str(exc):
                raise
            continue

        sorted_trades = sorted(
            (t for t in (trades or []) if isinstance(t, Mapping)),
            key=lambda tr: (int(safe_float(tr.get("time"), 0.0)), int(safe_float(tr.get("id"), 0.0))),
        )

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
                direction = "long" if side_raw == "SELL" else "short"

            lot_queue = open_lots[direction]
            had_open_lots = bool(lot_queue)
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
            # Handle one-way position flips (e.g., selling 2 BTC against a +1 BTC long):
            # attribute only closed_qty to the closed bucket and open a new opposite-side lot for excess `need`.
            closed_qty = qty
            close_comm = comm_abs
            if pside_raw not in ("LONG", "SHORT") and had_open_lots and need > 1e-12 and qty > need + 1e-12:
                closed_qty = qty - need
                close_comm = comm_abs * (closed_qty / qty)
                flip_comm = max(0.0, comm_abs - close_comm)
                flip_dir = "short" if direction == "long" else "long"
                open_lots[flip_dir].append({
                    "qty": need,
                    "px": px,
                    "ts": ts_ms,
                    "fee_rem": flip_comm,
                })
            rem_after = sum(float(lot["qty"]) for lot in lot_queue)
            is_partial_now = rem_after > max(1e-8, closed_qty * 0.01)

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
            bucket["qty"] += closed_qty
            bucket["quote"] += closed_qty * px
            bucket["realized_pnl"] += rpnl
            bucket["open_fee"] += consumed_open_fee
            bucket["close_fee"] += close_comm
            bucket["is_partial_close"] = is_partial_now
            if consumed_open_ts > 0 and (bucket["lot_open_ts"] == 0 or consumed_open_ts < bucket["lot_open_ts"]):
                bucket["lot_open_ts"] = consumed_open_ts
            if ts_ms < bucket["min_ts"]:
                bucket["min_ts"] = ts_ms
            if ts_ms > bucket["max_ts"]:
                bucket["max_ts"] = ts_ms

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
            "lever": br._fmt_num(sym_lev) if sym_lev > 0 else "",
            "openAvgPx": br._fmt_num(round(open_px, 6)) if open_px > 0 else "0",
            "closeAvgPx": br._fmt_num(round(close_px, 6)) if close_px > 0 else "0",
            "closeTotalPos": br._fmt_num(qty),
            "realizedPnl": br._fmt_num(round(rpnl, 6)),
            "openFee": br._fmt_num(open_fee) if lot_open > 0 else "",
            "closeFee": br._fmt_num(close_fee),
            "fee": br._fmt_num(round(total_fee, 6)),
            "fundingFee": br._fmt_num(round(ff_val, 6)),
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
