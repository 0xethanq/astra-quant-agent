"""Binance USDⓈ-M protective algo OCO placement, listing, cancellation, and ratcheting."""
from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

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


def _protection_position_quantity(target: str, pos_side: str, *, env: OKXEnvironment) -> float:
    br = _br()
    for row in br.positions(inst_id=target, env=env):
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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    target = br._norm_inst(inst_id)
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
        working_type=br._working_type(trigger_px_type),
        position_mode=pmode,
        quantity=partial_qty,
        fallback_quantity=(pos_qty if pos_qty > 0 else req_sz),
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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    target = br._norm_inst(inst_id) if inst_id else None
    raw_rows = adapter.fetch_open_algo_orders(target, env=selected)
    if not raw_rows:
        return []

    pos_by_key: dict[tuple[str, str], float] = {}
    positions_err: Exception | None = None
    try:
        for p in br.positions(inst_id=target, env=selected):
            pos_by_key[(str(p.get("instId") or ""), str(p.get("posSide") or "net").lower())] = safe_float(p.get("pos"), 0.0)
    except Exception as exc:
        positions_err = exc
        logging.getLogger(__name__).warning("Binance positions lookup failed in algo order grouping: %s", exc)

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
        raw_qty = safe_float(row.get("quantity") or row.get("origQty"), 0.0)
        if raw_qty <= 0 and positions_err is not None:
            raise RuntimeError(
                f"Binance positions lookup failed while resolving full-position algo order coverage: {positions_err}"
            ) from positions_err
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
            sz_str = br._fmt_num(covered) if covered > 0 else "0"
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
                "slTriggerPxType": sl_row.get("price_type") or "",
                "tpTriggerPx": tp_row["px"],
                "tpTriggerPxType": tp_row.get("price_type") or "",
                "slOrdPx": "-1",
                "tpOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(min(sl_row["cTime"], tp_row["cTime"])),
                "venue": "binance",
            })
        for sl_row in sl_legs[pair_count:]:
            sz_str = br._fmt_num(covered) if covered > 0 else "0"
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
                "slTriggerPxType": sl_row.get("price_type") or "",
                "slOrdPx": "-1",
                "reduceOnly": "true",
                "state": "live",
                "cTime": str(sl_row["cTime"]),
                "venue": "binance",
            })
        for tp_row in tp_legs[pair_count:]:
            sz_str = br._fmt_num(covered) if covered > 0 else "0"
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
                "tpTriggerPxType": tp_row.get("price_type") or "",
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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    target = br._norm_inst(inst_id) if inst_id else None
    raw_items = [algo_ids] if isinstance(algo_ids, str) else list(algo_ids)
    results: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            raw_id = str(item.get("algoId") or "")
            item_inst = br._norm_inst(item.get("instId")) if item.get("instId") else target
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
    br = _br()
    selected = br._resolve_env(env)
    adapter = br._adapter_for(selected)
    target = br._norm_inst(inst_id)
    if not target:
        raise ValueError("Binance amend_algo_sl requires inst_id")
    parts = [p.strip() for p in str(algo_id or "").split("|") if p.strip()]
    sl_id = parts[0] if parts else ""
    tp_id = parts[1] if len(parts) > 1 else ""

    open_algos = adapter.fetch_open_algo_orders(target, env=selected)
    by_id = {str(r.get("algoId") or r.get("clientAlgoId") or ""): r for r in open_algos}
    pmode = adapter.detect_position_mode(env=selected) if hasattr(adapter, "detect_position_mode") else "one_way"

    # Identify SL vs TP by actual exchange orderType when available (prevents standalone TP legs from being overwritten as SL).
    sl_id = ""
    tp_id = ""
    if len(parts) >= 2:
        sl_id, tp_id = parts[0], parts[1]
    elif len(parts) == 1:
        only_id = parts[0]
        only_row = by_id.get(only_id) or {}
        only_type = str(only_row.get("orderType") or only_row.get("type") or "").upper()
        if "TAKE_PROFIT" in only_type:
            tp_id = only_id
        else:
            sl_id = only_id

    tick = 0.0
    try:
        from scripts.trader.brackets import align_protection_price, instrument_price_tick
        tick = float(instrument_price_tick(target) or 0.0)
    except Exception as tick_exc:
        br.logger.debug("Binance amend_algo_sl tick lookup skipped for %s: %s", target, tick_exc)
        align_protection_price = None

    def _infer_side_and_qty(old_id: str) -> tuple[str, Any, str, float]:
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
            cur_trig = safe_float(row.get("triggerPrice") or row.get("stopPrice"), 0.0)
            return inferred_side, None if full_close else qty, str(row.get("workingType") or "MARK_PRICE"), cur_trig
        raise LookupError(f"Binance protection leg {old_id} is no longer open")

    def _replace_leg(old_id: str, new_px: Any, kind: str, px_type: str | None) -> str:
        pside, qty_override, working_type, cur_trig = _infer_side_and_qty(old_id)
        target_px = float(new_px)
        if align_protection_price is not None and tick > 0 and pside in {"long", "short"}:
            # Long: round UP (SL never widens, TP never tightens); Short: round DOWN.
            target_px = float(align_protection_price(target_px, tick, is_long=(pside == "long")))
        price_type = br._working_type(px_type) if px_type else working_type
        # Skip unnecessary cancel+replace when trigger price and workingType are unchanged (avoids -4130 downgrades on TP-only updates).
        tol = max(tick * 0.5, abs(cur_trig) * 1e-6, 1e-10)
        if cur_trig > 0 and abs(target_px - cur_trig) <= tol and price_type == working_type:
            return old_id
        try:
            placed = adapter.place_algo_order(
                target, pside, trigger_px=target_px, kind=kind,
                working_type=price_type, quantity=qty_override, position_mode=pmode, env=selected,
            )
        except BinanceAPIError as exc:
            if str(exc.code) != "-4130" or qty_override is not None:
                raise
            quantity = _protection_position_quantity(target, pside, env=selected)
            placed = adapter.place_algo_order(
                target, pside, trigger_px=target_px, kind=kind,
                working_type=price_type, quantity=quantity, position_mode=pmode, env=selected,
            )
        new_id = str(placed.get("algoId") or placed.get("clientAlgoId") or "")
        if not new_id:
            raise RuntimeError("Binance protection replacement returned no order ID")
        if new_id and new_id != old_id:
            try:
                adapter.cancel_algo_order(old_id, symbol=target, env=selected)
            except Exception as exc:
                br.logger.warning("Binance replaced protection %s but old leg %s remains: %s", new_id, old_id, exc)
        return new_id

    new_sl_id = sl_id
    if sl_id and new_sl_trigger_px not in (None, "", "0", 0):
        replaced = _replace_leg(sl_id, new_sl_trigger_px, "sl", new_sl_trigger_px_type)
        if replaced:
            new_sl_id = replaced

    new_tp_id = tp_id
    if tp_id and new_tp_trigger_px not in (None, "", "0", 0):
        try:
            replaced_tp = _replace_leg(tp_id, new_tp_trigger_px, "tp", new_tp_trigger_px_type)
            if replaced_tp:
                new_tp_id = replaced_tp
        except Exception as tp_exc:
            if new_sl_id and new_sl_id != sl_id:
                setattr(tp_exc, "updated_algo_id", f"{new_sl_id}|{tp_id}" if tp_id else new_sl_id)
            raise

    updated_algo_id = f"{new_sl_id}|{new_tp_id}" if (new_sl_id and new_tp_id) else (new_sl_id or new_tp_id)
    return [{"algoId": updated_algo_id, "sCode": "0", "sMsg": ""}]
