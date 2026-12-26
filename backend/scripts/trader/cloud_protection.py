"""交易所侧云端保护单（OCO / 动态止损棘轮，所有依赖均在调用期注入）。"""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.math_utils import safe_float

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

try:
    from scripts.tag_markers import normalize_legacy_markers  # noqa: F401
except ImportError:      # scripts/ 在 sys.path 上（双拼写铁律）
    from tag_markers import normalize_legacy_markers  # noqa: F401


def sync_verified_protection_trace(tracker: Dict[str, Any], inst_id: str) -> None:
    """Advance order_intents.protection_state to 'verified' once cloud OCO protection is confirmed."""
    if not isinstance(tracker, dict) or not tracker.get("open_client_order_id") or tracker.get("_trace_protection_synced"):
        return
    try:
        from astra_backend.trace_store import get_trace_store

        get_trace_store().update_order_intent_state(
            str(tracker["open_client_order_id"]),
            protection_state="verified",
        )
        tracker["_trace_protection_synced"] = True
    except Exception as exc:
        _logger.debug("Skipped syncing verified protection_state for %s: %s", inst_id, exc)


def _matching_oco_orders(orders: List[Dict[str, Any]], pos_side: str,
                         *,
                         _float_or_zero) -> Tuple[List[Dict[str, Any]], float]:
    """Return matching live, reduce-only OCO orders and total covered contract size."""
    matched: List[Dict[str, Any]] = []
    coverage = 0.0
    close_side = "sell" if pos_side == "long" else "buy"
    for order in orders:
        if str(order.get("state", "live")).lower() not in {"live", "effective"}:
            continue
        if str(order.get("posSide", "net")).lower() not in {pos_side, "net"}:
            continue
        if str(order.get("side", close_side)).lower() != close_side:
            continue
        if not order.get("tpTriggerPx") or not order.get("slTriggerPx"):
            continue
        reduce_only = str(order.get("reduceOnly", "true")).lower() in {"true", "1", "yes"}
        if not reduce_only:
            continue
        matched.append(order)
        coverage += _float_or_zero(order.get("sz") or order.get("actualSz"))
    return matched, coverage


def _live_oco_coverage(orders: List[Dict[str, Any]], pos_side: str,
                       *,
                       _float_or_zero) -> float:
    """Return contract size covered by live, reduce-only OCO TP/SL orders."""
    _, coverage = _matching_oco_orders(orders, pos_side, _float_or_zero=_float_or_zero)
    return coverage


def _lookup_inst_min_sz(inst_id: str) -> float:
    try:
        from scripts.instrument_pool import load_instruments
        for inst in load_instruments():
            if inst.get("instId") == inst_id:
                return float(inst.get("minSz", 1.0) or 1.0)
    except Exception as exc:
        _logger.warning("Failed to lookup minSz for %s: %s", inst_id, exc)
    return 1.0


def _at_price(value, expected):
    try:
        return math.isclose(float(value), float(expected), rel_tol=1e-10, abs_tol=1e-12)
    except (TypeError, ValueError):
        return False


def _stop_at_least(value, expected, pos_side):
    try:
        actual, expected = float(value), float(expected)
        return actual > 0 and (_at_price(actual, expected)
                               or (actual > expected if pos_side == "long" else actual < expected))
    except (TypeError, ValueError):
        return False


def _live_exit_legs(orders, pos_side, kind):
    """Read individual legs even when a venue's synthetic OCO paired different generations."""
    close_side = "sell" if pos_side == "long" else "buy"
    legs = {}
    for row in orders:
        leg_id = row.get(kind + "AlgoId") or row.get("algoId")
        price = safe_float(row.get(kind + "TriggerPx"))
        if (not leg_id or price <= 0 or str(row.get("state", "")).lower() not in {"live", "effective"}
                or str(row.get("posSide", "net")).lower() not in {pos_side, "net"}
                or str(row.get("side", close_side)).lower() != close_side
                or str(row.get("reduceOnly", "true")).lower() not in {"true", "1", "yes"}):
            continue
        legs[str(leg_id)] = (price, max(0.0, safe_float(row.get("sz") or row.get("actualSz"))), row)
    return legs


def _independent_coverage(rows, pos_side, *, tp_ok, sl_ok):
    return min(
        sum(size for price, size, _ in _live_exit_legs(rows, pos_side, "tp").values() if tp_ok(price)),
        sum(size for price, size, _ in _live_exit_legs(rows, pos_side, "sl").values() if sl_ok(price)),
    )


def _fetch_all_protection_algos(okx_rest_obj, inst_id=None):
    """Query both `conditional` (SL-only) and `oco` protection legs, with fallback for 1-arg test mocks."""
    try:
        if inst_id is None:
            return okx_rest_obj.pending_algo_orders(ord_type="conditional,oco")
        return okx_rest_obj.pending_algo_orders(inst_id, ord_type="conditional,oco")
    except TypeError:
        return okx_rest_obj.pending_algo_orders() if inst_id is None else okx_rest_obj.pending_algo_orders(inst_id)


def confirm_filled_entry_protection(inst_id, pos_side, size, tp_px, sl_px, status, detail, *,
                                    okx_rest, close_position_confirmed):
    """Independently verify the protection legs of an acknowledged fill."""
    def _tp_matches(price):
        try:
            return math.isclose(float(price), float(tp_px), rel_tol=5e-4, abs_tol=1e-10)
        except (TypeError, ValueError):
            return False

    def exact_coverage(rows, side):
        return _independent_coverage(
            rows, side, tp_ok=_tp_matches,
            sl_ok=lambda price: _stop_at_least(price, sl_px, side))

    max_attempts = 5 if status in ("exchange_attached", "submitted", "unverified") else 3
    last_rows: List[Dict[str, Any]] = []
    for attempt in range(max_attempts):
        if attempt:
            time.sleep(0.4 if status in ("exchange_attached", "submitted") else 0.25)
        try:
            rows = _fetch_all_protection_algos(okx_rest, inst_id)
        except Exception as exc:
            _logger.debug("Retry pending_algo_orders failed for %s: %s", inst_id, exc)
            continue
        last_rows = list(rows or [])
        if exact_coverage(last_rows, pos_side) >= size - 1e-9:
            return "verified", "交易所已回读全量止盈止损"

    # Attempt repair when attachment failed / exchange-attached lagged, or when submitted/unverified saw zero live legs.
    # Avoid blind duplicate placement if a live SL/TP leg is already visible at a mismatched price.
    has_any_live_leg = bool(
        _live_exit_legs(last_rows, pos_side, "sl") or _live_exit_legs(last_rows, pos_side, "tp")
    )
    if status in ("failed", "exchange_attached", "pending_fill") or (
        status in ("submitted", "unverified") and not has_any_live_leg
    ):
        protected, repair_detail = ensure_cloud_position_protection(
            inst_id, pos_side, size, tp_px, sl_px,
            okx_rest=okx_rest, _live_oco_coverage=exact_coverage, split_enabled=False)
        if protected:
            return "verified", repair_detail
        detail = f"{detail}; {repair_detail}" if detail else repair_detail
    closed, close_detail = close_position_confirmed(inst_id, pos_side, size)
    prefix = "成交后保护未确认"
    return ("safety_closed" if closed else "unverified",
            f"{prefix}，{'已安全平仓' if closed else '安全平仓未确认'}: {detail or close_detail}"
            + (f"; {close_detail}" if detail and not closed else ""))


def _cleanup_excess_legs(rows, inst_id, pos_side, size, tp_px, sl_px, *, okx_rest):
    """Only prune tagged legs after a distinct full-size bracket is visible."""
    if not any(row.get("slOwned") or row.get("tpOwned") for row in rows):
        return
    stops = _live_exit_legs(rows, pos_side, "sl")
    profits = _live_exit_legs(rows, pos_side, "tp")
    valid_stops = [leg_id for leg_id, (price, qty, _) in stops.items()
                   if _at_price(qty, size) and _stop_at_least(price, sl_px, pos_side)]
    keep_tp = next((leg_id for leg_id, (price, qty, _) in profits.items()
                    if _at_price(qty, size) and math.isclose(float(price), float(tp_px), rel_tol=5e-4, abs_tol=1e-10)), None)
    if not valid_stops or not keep_tp:
        return
    tightest = max if pos_side == "long" else min
    keep_sl = tightest(valid_stops, key=lambda leg_id: stops[leg_id][0])
    extra = {leg_id for leg_id, (price, _, row) in stops.items()
             if leg_id != keep_sl and row.get("slOwned") and _stop_at_least(stops[keep_sl][0], price, pos_side)}
    extra.update(leg_id for leg_id, (_, _, row) in profits.items() if leg_id != keep_tp and row.get("tpOwned"))
    if not extra:
        return
    try:
        if okx_rest.pending_orders(inst_id):
            return
        for leg_id in sorted(extra):
            okx_rest.cancel_algo_orders(leg_id, inst_id=inst_id)
    except Exception as exc:
        _out_log.warning("[Cloud OCO Cleanup Error] %s %s: %s", inst_id, pos_side, exc)


def cleanup_flat_protection_orders(positions, pending_inst_ids, *, okx_rest):
    """Clean up only tagged, reducing venue legs after their position is flat."""
    live = {(p.get("instId"), p.get("posSide")) for p in positions if abs(float(p.get("pos") or 0)) > 0}
    try:
        rows = _fetch_all_protection_algos(okx_rest)
    except Exception as exc:
        _out_log.warning("[Cloud OCO Cleanup Error] unable to read protection orders: %s", exc)
        return
    candidates = {}
    for row in rows:
        inst_id, side = row.get("instId"), str(row.get("posSide") or "net").lower()
        if (not inst_id or side not in {"long", "short", "net"} or inst_id in pending_inst_ids
                or str(row.get("state") or "").lower() not in {"live", "effective"}
                or (inst_id, side) in live or (inst_id, "net") in live):
            continue
        if side == "net" and ((inst_id, "long") in live or (inst_id, "short") in live):
            continue
        candidates.setdefault((inst_id, side), set()).update(
            str(row[kind + "AlgoId"]) for kind in ("sl", "tp")
            if row.get(kind + "Owned") and row.get(kind + "AlgoId"))
    for (inst_id, side), ids in candidates.items():
        if not ids:
            continue
        try:
            fresh = okx_rest.positions(inst_id=inst_id)
            if any(abs(float(p.get("pos") or 0)) > 0 and p.get("posSide") in {side, "net"} for p in fresh):
                continue
            if okx_rest.pending_orders(inst_id):
                continue
            for leg_id in sorted(ids):
                okx_rest.cancel_algo_orders(leg_id, inst_id=inst_id)
        except Exception as exc:
            _out_log.warning("[Cloud OCO Cleanup Error] %s %s: %s", inst_id, side, exc)


def ensure_cloud_position_protection(inst_id: str, pos_side: str, size: float, tp_px: float, sl_px: float,
                              *,
                              okx_rest,
                              _live_oco_coverage,
                              tp1_px: Any = None,
                              scale_out_ratio: float = 0.5,
                              leg_min_sz: float = 0.0,
                              prec: int = 2,
                              px_prec: Optional[int] = None,
                              legs_state: Optional[Dict[str, Any]] = None,
                              simulated: bool = False,
                              split_enabled: bool = True,
                              reconcile_stop: bool = False) -> Tuple[bool, str]:
    """Verify 100% live cloud OCO coverage, repair gaps, and split into TP1/trail legs when eligible."""
    if sl_px <= 0:
        return False, "cloud protection requires a valid stop price"
    stop_only = tp_px <= 0

    def pending_orders():
        if stop_only:
            return okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco")
        return okx_rest.pending_algo_orders(inst_id)

    algo_rows = None
    last_exc = None
    for attempt, delay in enumerate((0.0, 0.35, 0.85, 1.5)):
        if attempt and delay > 0:
            time.sleep(delay)
        try:
            algo_rows = pending_orders()
            break
        except Exception as exc:
            last_exc = exc
    if algo_rows is None:
        return False, f"unable to verify cloud OCO: {last_exc}"
    if stop_only:
        def coverage_at_venue(rows, side):
            return sum(size for _, size, _ in _live_exit_legs(rows, side, "sl").values())
    elif reconcile_stop:
        def coverage_at_venue(rows, side):
            return _independent_coverage(rows, side, tp_ok=lambda price: price > 0, sl_ok=lambda price: price > 0)
    else:
        coverage_at_venue = _live_oco_coverage
    coverage = coverage_at_venue(algo_rows, pos_side)
    missing = max(0.0, float(size) - coverage)
    verified_detail = ""
    if missing <= max(1e-12, float(size) * 0.001):
        verified_detail = f"cloud OCO coverage verified ({coverage:g}/{size:g})"
    else:
        # 量化 missing 补单张数至最小步长，防止 OKX 51121 lot size 报错误杀盈利余仓
        min_sz = _lookup_inst_min_sz(inst_id)
        try:
            from astra_backend.execution.sizing import quantize_size
            missing_to_place = quantize_size(missing, min_sz)
        except Exception:
            missing_to_place = math.floor(missing / min_sz + 1e-9) * min_sz if min_sz > 0 else missing

        if missing_to_place <= 0:
            if coverage > 0 and min_sz > 0 and missing < min_sz:
                verified_detail = f"cloud OCO coverage verified with sub-minSz dust ({coverage:g}/{size:g}, dust={missing:g})"
            else:
                return False, f"cloud OCO has an unprotected remainder ({coverage:g}/{size:g})"
        else:
            close_side = "sell" if pos_side == "long" else "buy"
            sl_cov_now = sum(sz for _, sz, _ in _live_exit_legs(algo_rows, pos_side, "sl").values())
            sl_already_full = sl_cov_now + max(1e-12, float(size) * 0.001) >= float(size)
            try:
                okx_rest.place_algo_oco(
                    inst_id, close_side, missing_to_place, pos_side=pos_side, td_mode="cross",
                    tp_trigger_px="" if stop_only else tp_px, tp_ord_px="-1", sl_trigger_px=sl_px, sl_ord_px="-1",
                    reduce_only=True, cxl_on_close_pos=True,
                )
            except Exception as exc:
                if sl_already_full and not stop_only:
                    return True, f"cloud SL coverage verified ({sl_cov_now:g}/{size:g}); TP repair deferred: {exc}"
                return False, f"cloud OCO repair failed: {exc}"

            for _ in range(4):
                time.sleep(0.5)
                try:
                    verify_rows = pending_orders()
                except Exception as verify_exc:
                    _logger.debug("Retry pending_orders verification failed for %s: %s", inst_id, verify_exc)
                    continue
                verified_coverage = coverage_at_venue(verify_rows, pos_side)
                if verified_coverage + max(1e-12, float(size) * 0.001, min_sz * 0.5) >= float(size):
                    verified_detail = f"cloud OCO repaired and verified ({verified_coverage:g}/{size:g})"
                    algo_rows = verify_rows
                    break
            else:
                return False, "cloud OCO repair was submitted but full coverage could not be verified"

    if stop_only:
        if reconcile_stop:
            from scripts.trader.brackets import align_protection_price, instrument_price_tick

            sl_px = align_protection_price(sl_px, instrument_price_tick(inst_id), is_long=pos_side == "long")
            sl_legs = _live_exit_legs(algo_rows, pos_side, "sl")
            if any(not _stop_at_least(price, sl_px, pos_side) for price, _, _ in sl_legs.values()):
                sync_cloud_algo_stop(
                    inst_id, pos_side, sl_px, okx_rest=okx_rest,
                    tighten_only=True, orders=algo_rows, tracker=legs_state,
                )
        return True, verified_detail

    if reconcile_stop:
        from scripts.trader.brackets import align_protection_price, instrument_price_tick

        tick = instrument_price_tick(inst_id)
        sl_px = align_protection_price(sl_px, tick, is_long=pos_side == "long")
        tp_px = align_protection_price(tp_px, tick, is_long=pos_side == "long")
        sl_legs = _live_exit_legs(algo_rows, pos_side, "sl")
        if any(not _stop_at_least(price, sl_px, pos_side) for price, _, _ in sl_legs.values()):
            sync_cloud_algo_stop(inst_id, pos_side, sl_px, okx_rest=okx_rest, tighten_only=True, orders=algo_rows, tracker=legs_state)
            try:
                algo_rows = pending_orders()
            except Exception:
                return True, f"{verified_detail}; trailing stop read-back pending"
        confirmed = _independent_coverage(
            algo_rows, pos_side, tp_ok=lambda price: price > 0,
            sl_ok=lambda price: _stop_at_least(price, sl_px, pos_side))
        if confirmed < size - max(1e-12, size * 0.001):
            return True, f"{verified_detail}; trailing stop read-back pending"
        _cleanup_excess_legs(algo_rows, inst_id, pos_side, size, tp_px, sl_px, okx_rest=okx_rest)
        verified_detail += "; trailing stop confirmed"

    # ── 覆盖率已 100%：把"一条全量腿"升级成 [TP1 腿, 余仓腿] ──────────────
    # 先决条件已满足才拆腿；拆腿失败**不改变**上面的成功结论（旧腿仍在保护），
    # 但会把失败如实写在返回说明里，交给下一轮幂等重试。
    if split_enabled and tp1_px and float(tp1_px or 0.0) > 0:
        try:
            from scripts.trader.legs import sync_position_legs
            ok_legs, leg_detail = sync_position_legs(
                inst_id, pos_side, size,
                tp1_px=tp1_px, tp2_px=tp_px, sl_px=sl_px,
                ratio=scale_out_ratio, min_sz=leg_min_sz or _lookup_inst_min_sz(inst_id),
                prec=prec, px_prec=px_prec,
                okx_rest=okx_rest, simulated=simulated, state=legs_state,
            )
            if ok_legs:
                return True, f"{verified_detail}；{leg_detail}"
            return True, f"{verified_detail}；双腿未就位: {leg_detail}"
        except Exception as exc:
            return True, f"{verified_detail}；双腿编排异常: {type(exc).__name__}: {exc}"
    return True, verified_detail


def _extract_new_algo_id(resp: Any, old_id: str) -> Optional[str]:
    """Extract replacement algoId when a venue (Gate/Binance) replace-then-cancel returns a new id."""
    rows = [resp] if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
    for row in rows:
        if isinstance(row, dict):
            nid = str(row.get("algoId") or "").strip()
            if nid and row.get("sCode") in (None, "", "0", 0) and nid != str(old_id or "").strip():
                return nid
    return None


def _remap_leg_algo_ids(
    leg_algo_ids: Optional[Dict[str, Any]],
    old_id: str,
    new_id: str,
    *,
    role: Optional[str] = None,
) -> None:
    """Update stored `leg_algo_ids` entries matching `old_id` (or its sl|tp component) to `new_id`."""
    if not isinstance(leg_algo_ids, dict) or not new_id or new_id == old_id:
        return
    if role and role in leg_algo_ids:
        leg_algo_ids[role] = new_id
    old_s = str(old_id or "").strip()
    old_parts = {p.strip() for p in old_s.split("|") if p.strip()}
    for k, v in list(leg_algo_ids.items()):
        vs = str(v or "").strip()
        if not vs:
            continue
        if vs == old_s or vs in old_parts or (old_s and old_s in {p.strip() for p in vs.split("|")}):
            leg_algo_ids[k] = new_id


def sync_cloud_algo_stop(inst_id: str, pos_side: str, new_sl: float, reason: str = "",
                              *,
                              okx_rest, tighten_only=False, orders=None, verify=False,
                              tracker: Optional[Dict[str, Any]] = None) -> bool:
    """Sync ratchet dynamic stop to OKX cloud conditional OCO order.
    
    Ensures that once a position reaches Breakeven (Tier 1) or Profit-Lock (Tier 2),
    the cloud trigger order is immediately amended without waiting for the 15-minute LLM cycle.
    """
    # DEMO/LIVE 统一尝试云端条件单止损修改；价格一致时跳过，失败返回 False 由本地棘轮兜底
    try:
        from scripts.trader.brackets import align_protection_price, instrument_price_tick

        new_sl = align_protection_price(new_sl, instrument_price_tick(inst_id), is_long=pos_side == "long")
        algo_orders = _fetch_all_protection_algos(okx_rest, inst_id) if orders is None else orders
        live_stops = _live_exit_legs(algo_orders or [], pos_side, "sl")
        if not live_stops:
            return False
        failed_count = 0
        for current_cloud_sl, _, leg in live_stops.values():
            if _at_price(current_cloud_sl, new_sl) or (
                    tighten_only and _stop_at_least(current_cloud_sl, new_sl, pos_side)):
                continue
            try:
                old_aid = str(leg.get("algoId") or "")
                amend_res = okx_rest.amend_algo_sl(leg["algoId"], new_sl, inst_id=inst_id, new_sl_ord_px="-1")
                new_aid = _extract_new_algo_id(amend_res, old_aid)
                if new_aid and isinstance(tracker, dict) and isinstance(tracker.get("leg_algo_ids"), dict):
                    _remap_leg_algo_ids(tracker["leg_algo_ids"], old_aid, new_aid)
            except Exception as amend_err:
                _out_log.warning("[Cloud OCO Amend Error] %s %s algo %s: %s", inst_id, pos_side, leg.get("algoId"), amend_err)
                failed_count += 1
        if failed_count or not verify:
            return failed_count == 0
        target_coverage = sum(size for _, size, _ in live_stops.values())
        updated = _live_exit_legs(_fetch_all_protection_algos(okx_rest, inst_id), pos_side, "sl")
        confirmed = sum(size for price, size, _ in updated.values() if _stop_at_least(price, new_sl, pos_side))
        return target_coverage > 0 and confirmed >= target_coverage - 1e-9
    except Exception as e:
        _out_log.warning("[Cloud OCO Sync Error] %s %s: %s", inst_id, pos_side, e)
        return False


def confirm_filled_position_protection(
    inst_id: str,
    pos_side: str,
    size: float,
    tp_px: float,
    sl_px: float,
    status: str,
    detail: str,
    *,
    okx_rest: Any,
    query_positions_fn: Any,
    close_position_confirmed_fn: Any,
) -> Tuple[bool, str]:
    """Ensure filled entry has live cloud protection, safety-closing remaining size on failure."""
    def close_remaining_position(symbol, side, _filled):
        ok, rows, error = query_positions_fn()
        if not ok:
            return False, f"安全平仓前无法核验仓位: {error}"
        remaining = 0.0
        for row in rows:
            if row.get("instId") != symbol:
                continue
            row_sz = float(row.get("pos") or 0)
            actual_side = row.get("posSide")
            if actual_side == "net":
                actual_side = "long" if row_sz > 0 else "short"
            if actual_side == side:
                remaining += abs(row_sz)
        if remaining <= 0:
            return True, "交易所已无同向持仓"
        return close_position_confirmed_fn(symbol, side, remaining)

    return confirm_filled_entry_protection(
        inst_id,
        pos_side,
        size,
        tp_px,
        sl_px,
        status,
        detail,
        okx_rest=okx_rest,
        close_position_confirmed=close_remaining_position,
    )

