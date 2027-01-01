"""挂单生命周期回收（clean_stale_open_orders）与重启接管对账（reconcile_pending_orders，fail-closed）。"""
from __future__ import annotations

import inspect
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from astra_backend.execution.limit_expiry import frozen_ttl_ms, matches_entry
from astra_backend.logging_setup import get_stdout_logger
from scripts.brain.entry_watches import watch_price_ok
from scripts.factors.range_repricing import RANGE_PLAYBOOK, range_pending_reason
from scripts.trader.order_execution import OPEN_STATES, TERMINAL_STATES, order_execution_fields

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

MAX_MISSING_ORDER_CHECKS_PER_CYCLE = 8
STALE_UNRESOLVED_MS = 48 * 3600 * 1000


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _match_known_cid(order_cid: str, known_cids: Dict[str, Dict[str, Any]]) -> Optional[str]:
    if not order_cid or not known_cids:
        return None
    if order_cid in known_cids:
        return order_cid
    for cid in known_cids:
        if order_cid.endswith(f"-{cid}"):
            return cid
    return None


def _same_venue_order(order, intent, client_id, *, direct_lookup=False):
    order_id = str(order.get("ordId") or order.get("orderId") or "")
    if not order_id:
        return False
    intent_order_id = str(intent.get("venue_order_id") or "")
    if intent_order_id and order_id != intent_order_id:
        return False
    for key, trace_key in (("instId", "inst_id"), ("side", "side")):
        reported = str(order.get(key) or "").lower()
        expected = str(intent.get(trace_key) or "").lower()
        if reported and expected and reported != expected:
            return False
    reported_cid = str(order.get("clOrdId") or order.get("clientOrderId") or "")
    if reported_cid:
        return reported_cid == client_id or reported_cid.endswith(f"-{client_id}")
    return bool(intent_order_id or direct_lookup)


def _reconcile_missing_orders(known, matched, trace_store, okx_rest, kept, *, now_ms):
    """Return verified (instrument, order ID) pairs, or None if the ledger merge failed."""
    missing = sorted(
        (
            (cid, row)
            for cid, row in known.items()
            if cid not in matched
            and row.get("inst_id")
            and not (
                row.get("state") == "unresolved"
                and (row.get("created_ms") or 0) > 0
                and (now_ms - int(row.get("created_ms") or 0)) > STALE_UNRESOLVED_MS
            )
        ),
        key=lambda item: (
            1 if item[1].get("state") == "unresolved" else 0,
            item[1].get("updated_ms") or 0,
            item[1].get("created_ms") or 0,
        ),
    )
    history_fn = getattr(okx_rest, "orders_history", None)
    details_fn = getattr(okx_rest, "order_details", None)
    client_lookup = callable(details_fn) and _accepts_kwarg(details_fn, "cl_ord_id")
    histories = {}
    verified_orders = set()
    unresolved = 0
    for cid, intent in missing[:MAX_MISSING_ORDER_CHECKS_PER_CYCLE]:
        inst_id = intent["inst_id"]
        if inst_id not in histories and callable(history_fn):
            try:
                histories[inst_id] = history_fn(inst_id=inst_id, limit=100) or []
            except Exception as exc:
                _logger.warning("Order history unavailable for %s: %s", inst_id, type(exc).__name__)
                histories[inst_id] = []
        order = {}
        fields = {}
        for candidate in histories.get(inst_id, ()):
            if isinstance(candidate, dict) and _same_venue_order(candidate, intent, cid):
                snapshot = order_execution_fields(candidate)
                if snapshot.get("state") in TERMINAL_STATES:
                    order, fields = candidate, snapshot
                    break
        if not fields and callable(details_fn):
            order_id = str(intent.get("venue_order_id") or "")
            try:
                detail = details_fn(inst_id, order_id) if order_id else (
                    details_fn(inst_id, "", cl_ord_id=cid) if client_lookup else None
                )
                if isinstance(detail, dict) and _same_venue_order(detail, intent, cid, direct_lookup=True):
                    order, fields = detail, order_execution_fields(detail)
            except Exception as detail_exc:
                _logger.warning("Order details lookup failed for %s/%s: %s", inst_id, cid, detail_exc)
        try:
            if fields:
                order_id = str(order.get("ordId") or order.get("orderId"))
                merged = trace_store.apply_order_execution(cid, venue_order_id=order_id, checked_ms=now_ms, **fields)
                if merged:
                    verified_orders.add((inst_id, order_id))
                    if fields["state"] in OPEN_STATES:
                        kept.add(order_id)
            else:
                merged = trace_store.apply_order_execution(cid, state="unresolved", checked_ms=now_ms)
                unresolved += 1
            if not merged:
                _out_log.warning("[挂单对账] %s 回查结果与追踪记录冲突", inst_id)
                return None
        except Exception as exc:
            _out_log.warning("[挂单对账] warn %s 追踪记录未更新: %s", inst_id, type(exc).__name__)
            return None
    if unresolved:
        _out_log.info("[挂单对账] %d 条订单未取得可核验状态，下轮继续核对", unresolved)
    return verified_orders

try:
    from scripts.risk_constants import LIMIT_ORDER_TTL_MINUTES, LIMIT_ORDER_DRIFT_ATR
except Exception:
    try:
        from risk_constants import LIMIT_ORDER_TTL_MINUTES, LIMIT_ORDER_DRIFT_ATR
    except Exception:
        LIMIT_ORDER_TTL_MINUTES = 60
        LIMIT_ORDER_DRIFT_ATR = 0.8


def clean_stale_open_orders(keep_ord_ids: Optional[set] = None,
                              pending: Optional[List[Dict[str, Any]]] = None,
                              *,
                              load_open_intents,
                              OPEN_INTENT_TTL_MS,
                              _BROKEN_VENUES,
                              current_environment,
                              load_instruments,
                              okx_rest,
                              venue_registry) -> Tuple[bool, str]:
    """Cancel stale entry orders; any inability to verify/cancel blocks the trading cycle.

    OKX 单所：`okx_rest.pending_orders()` 列出在途挂单，超过 `STALE_MS`
    且未被挂单对账判定归属（`keep_ord_ids`）的一律撤销；核验/撤销失败
    fail-closed 拦本周期。
    """
    keep_ord_ids = keep_ord_ids or set()
    STALE_MS = 240_000
    if pending is not None:
        open_orders = list(pending)
    else:
        try:
            open_orders = okx_rest.pending_orders()
        except Exception as exc:
            return False, f"invalid open-orders response: {exc}"
    now_ts = int(time.time() * 1000)
    for order in open_orders:
        if not isinstance(order, dict):
            continue
        if str(order.get("reduceOnly", "false")).lower() in {"true", "1", "yes"}:
            continue
        inst_id = str(order.get("instId") or "")
        order_id = str(order.get("ordId") or "")
        if order_id and order_id in keep_ord_ids:
            continue  # 挂单对账已判定归属（接管），不受超时生命周期清理影响
        state = str(order.get("state", "live")).lower()
        created_at = int(order.get("cTime", now_ts) or now_ts)
        if state not in {"live", "partially_filled"} or not order_id or now_ts - created_at <= STALE_MS:
            continue
        try:
            okx_rest.cancel_order(inst_id, order_id)
        except Exception as exc:
            _exc_text = str(exc).lower()
            if any(tok in _exc_text for tok in (
                "51400", "51401", "-2011", "order_not_found", "order_finished",
                "not found", "already filled", "already canceled", "already cancelled",
            )):
                _out_log.info("[挂单生命周期管理] 超时挂单撤单前已终结（忽略非致命错误）: %s/%s (%s)", inst_id, order_id, exc)
                continue
            return False, f"failed to cancel stale order {inst_id}/{order_id}: {exc}"
        _out_log.info("[挂单生命周期管理] 自动撤销超时挂单: %s (ordId=%s, state=%s)", inst_id, order_id, state)

    return True, "open orders verified"


def reconcile_pending_orders(trackers: Dict[str, Any] = None, now_ms: int = None, pending: List[Dict[str, Any]] = None,
                              *,
                              _order_pos_side,
                              load_open_intents,
                              load_trackers,
                              OPEN_INTENT_TTL_MS,
                              RECONCILE_REASON_SIDE_MISMATCH,
                              RECONCILE_REASON_INTENT_STALE,
                              RECONCILE_REASON_ORPHAN,
                              okx_rest) -> Tuple[bool, set]:
    """周期开始（新增下单前）对本账户 USDT-SWAP 存量限价挂单执行归属对账。

    - 持仓追踪器归属或未过期的同向本地开仓意图 → 接管保留；
    - 方向冲突、意图超期（> TTL）或无对应本地意图 → 撤销；
    - 对账读写异常时返回 `(False, ...)` 并 fail-closed 禁止本周期新增下单。
    """
    now_ms = int(now_ms or time.time() * 1000)
    if pending is None:
        try:
            # GET /api/v5/trade/orders-pending（instType=SWAP，冻结周期环境直签）
            pending = okx_rest.pending_orders()
        except Exception as exc:
            _out_log.warning("[挂单对账] warn 读取存量挂单失败: %s → fail-closed，本周期禁止新增下单", exc)
            return False, set()
    if not isinstance(pending, list):
        _out_log.warning("[挂单对账] warn 存量挂单响应非列表 → fail-closed，本周期禁止新增下单")
        return False, set()
    if trackers is None:
        trackers = load_trackers()
    # 读不到意图 ⇒ **fail-closed 且不撤任何单**（理由同上）。
    try:
        intents = load_open_intents()
    except Exception as _intents_exc:
        _out_log.error(
            "[挂单对账] CRITICAL 本地意图不可读（%s）→ fail-closed：本周期"
            "禁止新增下单，且**不撤销任何挂单**（读不到 ≠ 没有意图）",
            _intents_exc,
        )
        return False, set()
    kept: set = set()
    known_cids: Dict[str, Dict[str, Any]] = {}
    matched_cids: set = set()
    try:
        from astra_backend.trace_store import ORDER_RECONCILE_STATES, get_trace_store
        from astra_backend.editions import active_venue as _active_venue
        from scripts.okx_runtime import current_environment

        _venue_scope = _active_venue()
        env = current_environment()
        _env_scope = env.mode
        account_scope = env.identity
        if not (_venue_scope and account_scope and _env_scope):
            raise ValueError("Missing reconciliation scope")
        trace_store = get_trace_store()
        for _row in trace_store.list_ambiguous_or_live_intents(
            account_key=account_scope, venue=_venue_scope, environment=_env_scope,
            states=(*ORDER_RECONCILE_STATES, "expired"),
        ):
            _cid = str(_row.get("client_order_id") or "").strip()
            if _cid:
                known_cids[_cid] = _row
    except Exception as exc:
        _out_log.error("[挂单对账] 账户范围或追踪记录不可读（%s），停止本轮对账", type(exc).__name__)
        return False, set()
    known_order_ids = {
        (row["inst_id"], str(row["venue_order_id"])): cid
        for cid, row in known_cids.items() if row.get("venue_order_id")
    }

    # Validate the whole snapshot before issuing any irreversible cancellation.
    cancellations = []
    for order in pending:
        if not isinstance(order, dict):
            continue
        if str(order.get("reduceOnly", "false")).lower() in {"true", "1", "yes"}:
            continue
        inst_id = str(order.get("instId") or "")
        ord_id = str(order.get("ordId") or "")
        side = str(order.get("side") or "").lower()
        state = str(order.get("state", "live")).lower()
        if state not in {"live", "partially_filled"} or not inst_id:
            continue
        # Prefer exact trace identity so a matching position tracker cannot hide partial fills.
        order_cid = str(order.get("clOrdId") or order.get("clientOrderId") or "").strip()
        matched_cid = _match_known_cid(order_cid, known_cids) or known_order_ids.get((inst_id, ord_id))
        if matched_cid:
            if not _same_venue_order(order, known_cids[matched_cid], matched_cid):
                _out_log.warning("[挂单对账] %s 挂单身份与追踪记录冲突", inst_id)
                return False, kept
            _out_log.info("[挂单对账] 接管挂单 instId=%s ordId=%s clOrdId=%s 原因=Trace意图归属", inst_id, ord_id, matched_cid)
            kept.add(ord_id)
            matched_cids.add(matched_cid)
            try:
                merged = trace_store.apply_order_execution(
                    matched_cid, venue_order_id=ord_id, **order_execution_fields(order, fallback_state="live"),
                )
            except Exception as exc:
                _out_log.warning("[挂单对账] warn %s 追踪记录未更新: %s", inst_id, type(exc).__name__)
                return False, kept
            if not merged:
                _out_log.warning("[挂单对账] %s 挂单状态与追踪记录冲突", inst_id)
                return False, kept
            continue
        tracker_key = f"{inst_id}_{_order_pos_side(side)}"
        if tracker_key in (trackers or {}):
            _out_log.info("[挂单对账] 接管挂单 instId=%s ordId=%s side=%s 原因=追踪器归属", inst_id, ord_id, side)
            kept.add(ord_id)
            continue
        # 2b) 按同标的最新一条本地开仓意图判定归属
        _same_inst = [i for i in intents if str(i.get("instId")) == inst_id]
        intent = max(_same_inst, key=lambda i: int(i.get("ts", 0) or 0), default=None)
        if intent is not None:
            if str(intent.get("side", "")).lower() != side:
                cancellations.append((inst_id, ord_id, side, RECONCILE_REASON_SIDE_MISMATCH))
                continue
            if now_ms - int(intent.get("ts", 0) or 0) > OPEN_INTENT_TTL_MS:
                cancellations.append((inst_id, ord_id, side, RECONCILE_REASON_INTENT_STALE))
                continue
            _out_log.info("[挂单对账] 接管挂单 instId=%s ordId=%s side=%s 原因=意图归属", inst_id, ord_id, side)
            kept.add(ord_id)
            continue
        # 3) 孤儿单：无任何本地意图可归属
        cancellations.append((inst_id, ord_id, side, RECONCILE_REASON_ORPHAN))

    verified_orders = _reconcile_missing_orders(
        known_cids, matched_cids, trace_store, okx_rest, kept, now_ms=now_ms,
    )
    if verified_orders is None:
        return False, kept
    for inst_id, ord_id, side, reason in cancellations:
        # Pending snapshots can omit the client ID that the exact lookup just recovered.
        if (inst_id, ord_id) in verified_orders:
            continue
        try:
            okx_rest.cancel_order(inst_id, ord_id)
        except Exception as exc:
            _out_log.warning("[挂单对账] warn 撤销失败 instId=%s ordId=%s: %s → fail-closed，本周期禁止新增下单", inst_id, ord_id, exc)
            return False, kept
        _out_log.info("[挂单对账] 撤销孤儿单 instId=%s ordId=%s side=%s 原因=%s", inst_id, ord_id, side, reason)

    return True, kept


def cancel_expired_or_drifted_limit_orders(
    *,
    all_factors: Optional[List[Dict[str, Any]]],
    okx_rest,
    now_ms: Optional[int] = None,
    ttl_minutes: Optional[float] = None,
    drift_atr: Optional[float] = None,
    executed_actions: Optional[List[str]] = None,
    open_intents: Optional[List[Dict[str, Any]]] = None,
    account: str = "",
    direction_paused_pairs: Optional[set] = None,
    direction_pause_only: bool = False,
    can_amend=None,
) -> List[Dict[str, Any]]:
    """自动撤销超时未成交或现价偏离过远的入场限价挂单，释放槽位与保证金。"""
    now_ms = int(now_ms or time.time() * 1000)
    ttl_min = float(LIMIT_ORDER_TTL_MINUTES if ttl_minutes is None else ttl_minutes)
    drift_mult = float(LIMIT_ORDER_DRIFT_ATR if drift_atr is None else drift_atr)
    try:
        pending = okx_rest.pending_orders()
    except Exception as exc:
        _out_log.warning("[限价单生命周期] 拉取在途挂单失败（跳过本轮清理）: %s", exc)
        return []
    if not isinstance(pending, list):
        return []

    factors_by_id = {
        item.get("instId"): item
        for item in (all_factors or [])
        if isinstance(item, dict) and item.get("instId")
    }
    owned_plans = {
        (intent.get("instId"), str(plan["order_id"]), intent.get("side")): (plan, intent)
        for intent in (open_intents or ())
        if isinstance(intent, dict)
        and isinstance(plan := intent.get("entry_plan"), dict)
        and account and plan.get("account") == account
        and plan.get("order_id")
    }
    cancelled: List[Dict[str, Any]] = []
    for order in pending:
        if not isinstance(order, dict):
            continue
        if str(order.get("reduceOnly", "false")).lower() in {"true", "1", "yes"}:
            continue
        inst_id = str(order.get("instId") or "")
        ord_id = str(order.get("ordId") or "")
        side = str(order.get("side") or "").lower()
        state = str(order.get("state", "live")).lower()
        ord_type = str(order.get("ordType", "limit") or "limit").lower()
        reduce_only = str(order.get("reduceOnly", "false")).lower() in {"true", "1", "yes"}
        if not inst_id or not ord_id or reduce_only:
            continue
        if state not in {"live", "partially_filled"}:
            continue
        if ord_type not in {"", "limit", "post_only"}:
            continue

        f = factors_by_id.get(inst_id) or {}
        reason = ""
        plan, _owned_intent = owned_plans.get((inst_id, ord_id, side), ({}, None))
        frozen_ms = frozen_ttl_ms(plan)
        venue_cid = plan.get("venue_client_order_id") or plan.get("client_order_id")
        if frozen_ms and not matches_entry(order, inst_id, ord_id, venue_cid, side):
            continue
        if direction_paused_pairs and plan:
            from astra_backend.exchanges.base import canonical_base as _dr_base

            _ord_dir = "long" if side == "buy" else "short"
            if (_dr_base(inst_id), _ord_dir) in direction_paused_pairs:
                reason = "direction_pause_invalidated"
        if direction_pause_only and not reason:
            continue
        watch = plan.get("entry_watch_guard")
        if not reason and isinstance(watch, dict):
            deadline = watch.get("valid_until_ms")
            if type(deadline) is not int or now_ms >= deadline:
                reason = "entry_watch_order_expired"
            elif f.get("price") and not watch_price_ok(watch, f["price"]):
                reason = "entry_watch_order_outside_band"
        if not reason and plan.get("playbook") == RANGE_PLAYBOOK and plan.get("range_setup_15m"):
            try:
                reason = range_pending_reason(
                    plan["range_setup_15m"], f.get("range_bars_15m") or (),
                    target=float(plan.get("take_profit") or 0.0), as_of_ms=now_ms,
                )
            except (KeyError, ValueError, TypeError, OverflowError):
                reason = "range_invalid_pending_evidence"
        try:
            c_time = int(order.get("cTime") or 0)
        except (TypeError, ValueError):
            c_time = 0
        ttl_ms = frozen_ms if frozen_ms and ttl_minutes is None else int(ttl_min * 60_000)
        if not reason and c_time > 0 and ttl_ms > 0 and now_ms - c_time >= ttl_ms:
            age_m = (now_ms - c_time) // 60_000
            reason = f"限价挂单超时未成交({age_m}m>={ttl_ms / 60_000:g}m)"

        if not reason and plan.get("playbook") != RANGE_PLAYBOOK:
            try:
                _ord_px_chk = float(order.get("px") or 0.0)
                _cur_px_chk = float(f.get("price") or 0.0)
                _sl_chk = float(plan.get("stop_loss") or 0.0)
                _tp_chk = float(plan.get("take_profit") or 0.0)
            except (TypeError, ValueError):
                _ord_px_chk, _cur_px_chk, _sl_chk, _tp_chk = 0.0, 0.0, 0.0, 0.0
            if _ord_px_chk > 0 and _cur_px_chk > 0:
                _is_buy_ord = side == "buy"
                if _sl_chk > 0 and ((_is_buy_ord and _cur_px_chk <= _sl_chk) or (not _is_buy_ord and _cur_px_chk >= _sl_chk)):
                    reason = "限价挂单未成交前现价已击穿计划止损位"
                elif _tp_chk > 0:
                    _tp_span = (_tp_chk - _ord_px_chk) if _is_buy_ord else (_ord_px_chk - _tp_chk)
                    _cur_adv = (_cur_px_chk - _ord_px_chk) if _is_buy_ord else (_ord_px_chk - _cur_px_chk)
                    if _tp_span > 0 and _cur_adv >= 0.75 * _tp_span:
                        reason = "限价挂单踏空且行情已完成75%目标涨幅"

        if not reason and drift_mult > 0:
            try:
                order_px = float(order.get("px") or 0.0)
                cur_px = float(f.get("price") or 0.0)
                atr_val = float(f.get("atr") or 0.0)
            except (TypeError, ValueError):
                order_px, cur_px, atr_val = 0.0, 0.0, 0.0
            if order_px > 0 and cur_px > 0 and atr_val > 0 and abs(cur_px - order_px) > drift_mult * atr_val:
                # Smart amend: when enabled and safe, reprice drifted limit/post_only order toward BBO instead of canceling.
                _amended_ok = False
                try:
                    from astra_backend.config import env_bool, env_int
                    from astra_backend.direction_review.guard import should_forbid_pullback_ioc

                    _plan_sl = float(plan.get("stop_loss") or 0.0)
                    _plan_tp = float(plan.get("take_profit") or 0.0)
                    _forbid_amend_e = should_forbid_pullback_ioc(
                        str(plan.get("execution_style") or "pullback_limit"), plan, None,
                    )
                    if (
                        env_bool("ASTRA_SMART_AMEND_ENABLED", True)
                        and not _forbid_amend_e
                        and callable(getattr(okx_rest, "amend_order", None))
                        and isinstance(_owned_intent, dict)
                        and _plan_sl > 0
                        and _plan_tp > 0
                    ):
                        from astra_backend.execution.smart_amend import evaluate_smart_amend_candidate
                        from scripts.trader.brackets import instrument_price_tick

                        tick_sz = float(instrument_price_tick(inst_id) or 0.0)
                        reprices_so_far = int(plan.get("smart_amend_count") or 0)
                        amend_dec = evaluate_smart_amend_candidate(
                            side=side,
                            order_px=order_px,
                            cur_px=cur_px,
                            bid_px=float(f.get("bid") or f.get("bidPx") or 0.0) or None,
                            ask_px=float(f.get("ask") or f.get("askPx") or 0.0) or None,
                            stop_loss_px=_plan_sl,
                            take_profit_px=_plan_tp,
                            atr_val=atr_val,
                            tick_size=tick_sz,
                            reprice_count=reprices_so_far,
                            max_reprices=env_int("ASTRA_SMART_AMEND_MAX_REPRICES", 2),
                            max_chase_atr=max(1.2, float(drift_mult) * 1.35),
                            post_only=(ord_type == "post_only"),
                        )
                        if amend_dec.should_amend and amend_dec.new_price > 0 and (can_amend is None or can_amend()):
                            okx_rest.amend_order(inst_id, ord_id, new_px=amend_dec.new_price)
                            plan["smart_amend_count"] = reprices_so_far + 1
                            plan["px"] = amend_dec.new_price
                            if isinstance(_owned_intent, dict):
                                try:
                                    from scripts.trader.cycle_orchestrator import resolve_trader_facade
                                    _aft_rec = resolve_trader_facade()
                                    _rec_fn = getattr(_aft_rec, "record_open_intent", None) if _aft_rec is not None else None
                                    if callable(_rec_fn):
                                        _rec_fn(inst_id, side, ts_ms=int(_owned_intent.get("ts") or now_ms), entry_plan=plan)
                                except Exception as _pers_exc:
                                    _logger.debug("Persist smart_amend_count skipped for %s/%s: %s", inst_id, ord_id, _pers_exc)
                            _amended_ok = True
                            msg = f"[{inst_id}] 智能追价改单 ({order_px:g}->{amend_dec.new_price:g}, ordId={ord_id}, #{reprices_so_far + 1})"
                            _out_log.info("[限价单生命周期] %s", msg)
                            if isinstance(executed_actions, list):
                                executed_actions.append(msg)
                except Exception as amend_exc:
                    _out_log.warning("[限价单生命周期] 智能改单失败回退撤单 instId=%s ordId=%s: %s", inst_id, ord_id, amend_exc)
                if not _amended_ok:
                    reason = f"现价偏离挂单超过 {drift_mult:g}x ATR"

        if not reason:
            continue
        try:
            okx_rest.cancel_order(inst_id, ord_id)
        except Exception as exc:
            _out_log.warning("[限价单生命周期] 撤单失败 instId=%s ordId=%s: %s", inst_id, ord_id, exc)
            continue
        _latest_ord = order
        _queried_ord = None
        if callable(getattr(okx_rest, "order_details", None)):
            try:
                _queried_ord = okx_rest.order_details(inst_id, ord_id)
                if isinstance(_queried_ord, dict) and _queried_ord:
                    _latest_ord = {**order, **_queried_ord}
            except Exception as _od_exc:
                _logger.debug("Post-cancel order_details lookup skipped for %s/%s: %s", inst_id, ord_id, _od_exc)
        if frozen_ms:
            confirmed = order_execution_fields(_queried_ord) if isinstance(_queried_ord, dict) else {}
            if (not matches_entry(_queried_ord, inst_id, ord_id, venue_cid, side)
                    or confirmed.get("state") not in TERMINAL_STATES or "filled_sz" not in confirmed):
                _out_log.warning("[限价单生命周期] 撤单终态待对账 instId=%s ordId=%s", inst_id, ord_id)
                continue
        _exec_fields = order_execution_fields(_latest_ord, fallback_state="canceled")
        _had_partial_fill = (
            state == "partially_filled"
            or float(_exec_fields.get("filled_sz") or 0.0) > 0.0
        )
        _cancel_cids = list(dict.fromkeys(
            str(x).strip() for x in (
                order.get("clOrdId"),
                order.get("clientOrderId"),
                plan.get("client_order_id"),
            ) if str(x or "").strip()
        ))
        if frozen_ms:
            _cancel_cids = [plan["client_order_id"]] if plan.get("client_order_id") else []
        recorded = False
        if _cancel_cids:
            try:
                from astra_backend.trace_store import get_trace_store
                _trace_store = get_trace_store()
                if not _had_partial_fill and not frozen_ms:
                    _exec_fields["state"] = "canceled"
                for _cid in _cancel_cids:
                    if _trace_store.apply_order_execution(
                        _cid, venue_order_id=ord_id, checked_ms=now_ms, **_exec_fields,
                    ):
                        recorded = True
                        break
            except Exception as trace_exc:
                _logger.warning("Failed to record canceled state for %s/%s: %s", inst_id, ord_id, trace_exc)
        if frozen_ms and (not recorded or _had_partial_fill or _exec_fields["state"] != "canceled"):
            _out_log.info("[限价单生命周期] 委托成交或终态变更，保留配额待对账 instId=%s ordId=%s", inst_id, ord_id)
            continue
        msg = f"[{inst_id}] 自动撤单释放配额 ({reason}, ordId={ord_id})"
        _out_log.info("[限价单生命周期] %s", msg)
        if isinstance(executed_actions, list):
            executed_actions.append(msg)
        # 仅在完全未成交挂单（无任何已成交量）被撤单时精确释放该笔预留，严禁误释部分成交或已确认底仓
        if not _had_partial_fill:
            try:
                from scripts.trader.cycle_orchestrator import resolve_trader_facade
                _aft_mod = resolve_trader_facade()
                _res_mgr_fn = getattr(_aft_mod, "reservation_manager", None) if _aft_mod is not None else None
                _env_fn = getattr(_aft_mod, "current_environment", None) if _aft_mod is not None else None
                if callable(_res_mgr_fn) and callable(_env_fn):
                    from astra_backend.risk_reservation import STATE_CONFIRMED, STATE_REJECTED
                    _env_mode = str(getattr(_env_fn(), "mode", "") or "")
                    _mgr = _res_mgr_fn()
                    _plan_intent_ids = {
                        str(x) for x in (
                            ord_id,
                            order.get("clOrdId"),
                            plan.get("decision_intent_id"),
                            plan.get("intent_id"),
                            plan.get("client_order_id"),
                        )
                        if x
                    }
                    _all_unreleased = list(_mgr.list_unreleased(_env_mode) or [])
                    _exact = [r for r in _all_unreleased if str(r.get("intent_id") or "") in _plan_intent_ids]
                    if frozen_ms:
                        _targets = [r for r in _exact if r.get("account_key") == account
                                    and r.get("intent_id") == plan.get("intent_id")]
                    elif _exact:
                        # P0-6: allow releasing STATE_CONFIRMED only on exact intent_id match for an unfilled canceled order.
                        _targets = _exact
                    else:
                        _unconfirmed = [
                            r for r in _all_unreleased
                            if str(r.get("state") or "").lower() != STATE_CONFIRMED
                        ]
                        _same_inst = [r for r in _unconfirmed if str(r.get("intent_id") or "").startswith(f"{inst_id}:")]
                        _targets = _same_inst if len(_same_inst) == 1 else []
                    for _row in _targets:
                        _mgr.release(str(_row.get("account_key") or ""), str(_row.get("intent_id") or ""), state=STATE_REJECTED)
            except Exception as rel_exc:
                _logger.warning("Failed to release reservation for cancelled order %s/%s: %s", inst_id, ord_id, rel_exc)
        cancelled.append({
            "instId": inst_id,
            "ordId": ord_id,
            "side": side,
            "reason": reason,
        })
    return cancelled

