"""Gate V4 protective price-order OCO placement, listing, cancellation, and ratcheting."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from astra_backend.exchanges.gate import GateAPIError, GateAdapter
from astra_backend.math_utils import safe_float

try:
    from scripts.okx_runtime import OKXEnvironment
except ImportError:  # pragma: no cover - scripts/ on sys.path
    from okx_runtime import OKXEnvironment


def _gr():
    try:
        from scripts.venues import gate_rest as gr
    except ImportError:
        from venues import gate_rest as gr  # type: ignore[no-redef]
    return gr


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
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    target = gr._norm_inst(inst_id)
    pside = str(pos_side or ("long" if str(side).lower() == "sell" else "short")).lower()

    from scripts.trader.brackets import align_protection_price, instrument_price_tick

    tick = instrument_price_tick(target)
    tp_num = align_protection_price(safe_float(tp_trigger_px, 0.0), tick, is_long=pside == "long")
    sl_num = align_protection_price(safe_float(sl_trigger_px, 0.0), tick, is_long=pside == "long")
    if tp_num <= 0 and sl_num <= 0:
        raise ValueError("place_algo_oco requires tp_trigger_px and/or sl_trigger_px")

    req_sz = int(round(safe_float(size, 0.0)))
    partial_sz: int | None = None
    if req_sz > 0:
        try:
            matching_pos = [
                p for p in gr.positions(inst_id=target, env=selected)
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
        price_type=gr._price_type_code(trigger_px_type),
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
                gr.cancel_algo_orders(stray_id, inst_id=target, env=selected)
            except Exception as cancel_exc:
                gr.logger.warning("Failed to cancel stray Gate OCO leg %s: %s", stray_id, cancel_exc)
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
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    target = gr._norm_inst(inst_id) if inst_id else None
    raw_rows = adapter.fetch_price_orders(target, status="open", limit=int(limit or 100), env=selected)
    if not raw_rows:
        return []

    pos_by_key: dict[tuple[str, str], float] = {}
    positions_err: Exception | None = None
    try:
        for p in gr.positions(inst_id=target, env=selected):
            pos_by_key[(str(p.get("instId") or ""), str(p.get("posSide") or "").lower())] = safe_float(p.get("pos"), 0.0)
    except Exception as exc:
        positions_err = exc
        gr.logger.warning("Gate positions lookup failed in pending algo grouping: %s", exc)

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
        if abs(safe_float(initial.get("size"), 0.0)) <= 0 and positions_err is not None:
            raise RuntimeError(
                f"Gate positions lookup failed while resolving full-position algo order coverage: {positions_err}"
            ) from positions_err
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
            "price_type": gr._GATE_PRICE_TYPE_NAMES.get(int(safe_float(trigger.get("price_type"), -1))),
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
            sz_str = gr._fmt_num(covered) if covered > 0 else "0"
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
            sz_str = gr._fmt_num(covered) if covered > 0 else "0"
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
            sz_str = gr._fmt_num(covered) if covered > 0 else "0"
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
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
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
    gr = _gr()
    selected = gr._resolve_env(env)
    adapter = gr._adapter_for(selected)
    parts = [p.strip() for p in str(algo_id or "").split("|") if p.strip()]
    sl_id = parts[0] if parts else ""
    tp_id = parts[1] if len(parts) > 1 else ""
    target = gr._norm_inst(inst_id) if inst_id else ""

    existing_rows: list[dict[str, Any]] = []
    if target:
        try:
            existing_rows = list(gr.pending_algo_orders(target, env=selected) or [])
        except Exception as lookup_exc:
            gr.logger.debug("Gate existing algo lookup skipped for %s: %s", algo_id, lookup_exc)

    # Identify standalone TP-only leg so updating TP never overwrites it with SL price.
    if len(parts) == 1 and existing_rows:
        only_id = parts[0]
        matched = next(
            (r for r in existing_rows if str(r.get("tpAlgoId") or "") == only_id and str(r.get("slAlgoId") or "") != only_id),
            None,
        )
        if matched is not None:
            sl_id = ""
            tp_id = only_id

    tick = 0.0
    align_protection_price = None
    if target:
        try:
            from scripts.trader.brackets import align_protection_price as _align_px, instrument_price_tick
            tick = float(instrument_price_tick(target) or 0.0)
            align_protection_price = _align_px
        except Exception as tick_exc:
            gr.logger.debug("Gate amend_algo_sl tick lookup skipped for %s: %s", target, tick_exc)

    matched_leg = next(
        (
            r for r in existing_rows
            if str(r.get("algoId") or "") == str(algo_id)
            or (sl_id and str(r.get("slAlgoId") or "") == sl_id)
            or (tp_id and str(r.get("tpAlgoId") or "") == tp_id)
        ),
        None,
    )
    leg_pside = str((matched_leg or {}).get("posSide") or "")

    def _align_px_val(raw_px: Any, kind: str) -> float:
        px_val = float(raw_px)
        if align_protection_price is not None and tick > 0 and leg_pside in {"long", "short"}:
            # Long: round UP (SL never widens, TP never tightens); Short: round DOWN.
            return float(align_protection_price(px_val, tick, is_long=(leg_pside == "long")))
        return px_val

    new_sl_id = sl_id
    new_tp_id = tp_id

    if sl_id and new_sl_trigger_px not in (None, "", "0", 0):
        sl_target_px = _align_px_val(new_sl_trigger_px, "sl")
        cur_sl_px = safe_float((matched_leg or {}).get("slTriggerPx"), 0.0)
        sl_tol = max(tick * 0.5, abs(cur_sl_px) * 1e-6, 1e-10)
        sl_unchanged = cur_sl_px > 0 and abs(sl_target_px - cur_sl_px) <= sl_tol and not new_sl_trigger_px_type
        if not sl_unchanged:
            sl_px_type = gr._price_type_code(new_sl_trigger_px_type) if new_sl_trigger_px_type else None
            try:
                adapter.amend_price_order(
                    sl_id,
                    trigger_price=str(sl_target_px),
                    price_type=sl_px_type,
                    env=selected,
                )
            except GateAPIError as exc:
                gr.logger.warning("Gate price_orders/amend failed on %s (%s); fallback to replace-then-cancel", sl_id, exc)
                if target and matched_leg and leg_pside in {"long", "short"}:
                    old_type = matched_leg.get("slTriggerPxType") or "mark"
                    res = adapter.place_price_order(
                        target,
                        leg_pside,
                        trigger_px=sl_target_px,
                        kind="sl",
                        price_type=sl_px_type if sl_px_type is not None else gr._price_type_code(old_type),
                        size=matched_leg.get("slOrderSize"),
                        position_mode="dual" if matched_leg.get("slDualClose") else None,
                        env=selected,
                    )
                    replaced_sl = str(res.get("id") or "")
                    if replaced_sl:
                        new_sl_id = replaced_sl
                    if replaced_sl and replaced_sl != sl_id:
                        try:
                            adapter.cancel_price_order(sl_id, env=selected)
                        except Exception as cancel_err:
                            gr.logger.warning("Gate replaced protection %s but old leg %s remains: %s", replaced_sl, sl_id, cancel_err)
                else:
                    raise

    if tp_id and new_tp_trigger_px not in (None, "", "0", 0):
        tp_target_px = _align_px_val(new_tp_trigger_px, "tp")
        tp_px_type = gr._price_type_code(new_tp_trigger_px_type) if new_tp_trigger_px_type else None
        try:
            adapter.amend_price_order(
                tp_id,
                trigger_price=str(tp_target_px),
                price_type=tp_px_type,
                env=selected,
            )
        except Exception as tp_exc:
            if new_sl_id and new_sl_id != sl_id:
                setattr(tp_exc, "updated_algo_id", f"{new_sl_id}|{tp_id}" if tp_id else new_sl_id)
            raise

    updated_algo_id = f"{new_sl_id}|{new_tp_id}" if (new_sl_id and new_tp_id) else (new_sl_id or new_tp_id)
    return [{"algoId": updated_algo_id, "sCode": "0", "sMsg": ""}]
