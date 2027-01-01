"""Post-acceptance order fill verification, protection confirmation, and trace recording."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from scripts.trader.order_dispatch import accepts_kwarg
from scripts.trader.order_execution import order_execution_fields

_logger = logging.getLogger(__name__)


def finalize_accepted_order(
    *,
    rows: List[Dict[str, Any]],
    inst_id: str,
    side: str,
    pos_side: str,
    ord_type: str,
    target_venue: str,
    effective_tp: float,
    effective_sl: float,
    want_lever: float,
    watch: Any,
    scenario_exit: Optional[Dict[str, Any]],
    entry_plan: Dict[str, Any],
    venue_ctx: Optional[Dict[str, Any]],
    env: Any,
    cl_ord_id: Optional[str],
    trace_store: Any,
    reservation: Any,
    okx_rest: Any,
    record_open_intent: Any,
    confirm_signal_reservation: Any,
    release_signal_reservation: Any,
    confirm_filled_protection: Any,
) -> Tuple[bool, str]:
    """Verify accepted order ID, record open intent, confirm protection legs, and update trace."""
    order_id = None
    first_row: Dict[str, Any] = {}
    for row in rows:
        order_id = row.get("ordId") or row.get("orderId")
        if order_id:
            first_row = row
            break
    if not order_id:
        release_signal_reservation(reservation, "交易所未返回可核验订单号")
        return False, "exchange accepted response without a verifiable order id"

    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    status = first_row.get("protectionStatus") or (
        "exchange_attached" if target_venue == "okx" else ("unverified" if target_venue else "")
    )
    execution = order_execution_fields(first_row, fallback_state="accepted")
    filled = execution.get("filled_sz", 0.0)
    # P0-6: immediately-canceled unfilled IOC / post_only orders must NOT be treated as live fills/reservations.
    if execution.get("state") == "canceled" and filled <= 0:
        reason = f"{ord_type}_unfilled_canceled"
        release_signal_reservation(reservation, reason)
        if trace_store is not None and cl_ord_id:
            try:
                trace_store.apply_order_execution(
                    cl_ord_id,
                    venue_order_id=str(order_id),
                    protection_state="not_filled",
                    **execution,
                )
            except Exception as trace_exc:
                _logger.warning("Failed to record canceled order %s in trace_store: %s", cl_ord_id, trace_exc)
        return False, reason

    if status:
        detail = str(first_row.get("protectionError") or "")
        _has_order_details = callable(getattr(okx_rest, "order_details", None))
        if (
            confirm_filled_protection
            and _has_order_details
            and bool(target_venue)
            and ord_type in {"market", "ioc", "post_only", "limit"}
        ):
            try:
                result = okx_rest.order_details(inst_id, str(order_id))
                if isinstance(result, dict):
                    verified = order_execution_fields(result)
                    verified_qty = verified.get("filled_sz", filled)
                    if verified and verified_qty >= filled:
                        if verified_qty > filled:
                            execution.pop("fill_px", None)
                            execution.pop("fee_usdt", None)
                        execution.update(verified)
                        filled = execution.get("filled_sz", 0.0)
                if execution.get("state") == "canceled" and filled <= 0:
                    reason = f"{ord_type}_unfilled_canceled"
                    release_signal_reservation(reservation, reason)
                    if trace_store is not None and cl_ord_id:
                        try:
                            trace_store.apply_order_execution(
                                cl_ord_id,
                                venue_order_id=str(order_id),
                                protection_state="not_filled",
                                **execution,
                            )
                        except Exception as trace_exc:
                            _logger.warning("Failed to record canceled order %s in trace_store: %s", cl_ord_id, trace_exc)
                    return False, reason
                if ord_type in {"market", "ioc"} and (not result or (not filled and result.get("state") != "canceled")):
                    status, detail = "unverified", "已收到开仓单号，成交仍待回查"
            except Exception as exc:
                if ord_type in {"market", "ioc"}:
                    status, detail = "unverified", f"成交数量未确认: {exc}"
        if confirm_filled_protection and filled > 0:
            try:
                status, detail = confirm_filled_protection(
                    inst_id, pos_side, filled, effective_tp, effective_sl, status, detail
                )
            except Exception as exc:
                status, detail = "unverified", f"保护核验异常: {exc}"
        ctx.update(protection_status=status, protection_detail=detail)

    if scenario_exit:
        ctx["entry_plan"] = {**entry_plan, "scenario_exit": scenario_exit}
    res_intent_id = (
        str(reservation.get("intent_id") or "") if isinstance(reservation, dict) else ""
    ) or str(ctx.get("intent_id") or "")
    plan = {
        **(ctx.get("entry_plan") or {}),
        "order_id": str(order_id),
        **({"client_order_id": cl_ord_id} if cl_ord_id else {}),
        **({"intent_id": res_intent_id} if res_intent_id else {}),
        "account": getattr(env, "identity", ""),
        "stop_loss": effective_sl,
        "take_profit": effective_tp,
        **(
            {"needs_fill_protection_watch": True}
            if (
                str(status or "") == "pending_fill"
                or (str(status or "") == "unverified" and bool(target_venue) and target_venue != "okx")
            )
            and filled <= 0
            else {}
        ),
    }
    plan.pop("limit_ttl_ms", None)
    plan.pop("venue_client_order_id", None)
    if ord_type in {"limit", "post_only"}:
        from scripts import risk_constants as rc
        if rc.LIMIT_ORDER_TTL_MINUTES > 0:
            ttl_ms = rc.LIMIT_ORDER_TTL_MINUTES * 60_000
            plan["limit_ttl_ms"] = ttl_ms
            # A venue may prepend a broker tag. Pin the acknowledged ID separately
            # so the local trace stays keyed by the original idempotency key.
            reported = str(first_row.get("clOrdId") or "")
            if cl_ord_id and reported.startswith("x-") and reported.endswith(f"-{cl_ord_id}"):
                plan["venue_client_order_id"] = reported
    if want_lever > 0:
        plan.setdefault("leverage", want_lever)
    if isinstance(ctx.get("signal_snapshot"), dict):
        plan.setdefault("signal_snapshot", ctx["signal_snapshot"])
    if watch is not None:
        plan["entry_watch_guard"] = watch
    if isinstance(ctx.get("direction_review_evidence"), dict):
        plan["direction_review_evidence"] = ctx["direction_review_evidence"]
    if ctx.get("execution_style"):
        plan.setdefault("execution_style", ctx["execution_style"])
    if ctx.get("entry_plan"):
        ctx["entry_plan"] = plan
    if plan["account"] or (
        accepts_kwarg(record_open_intent, "entry_plan")
        and (plan.get("signal_snapshot") or plan.get("leverage"))
    ):
        record_open_intent(inst_id, side, entry_plan=plan)
    else:
        record_open_intent(inst_id, side)
    confirm_signal_reservation(reservation)

    if trace_store is not None and cl_ord_id:
        try:
            trace_store.apply_order_execution(
                cl_ord_id,
                venue_order_id=str(order_id),
                protection_state=str(status or "pending_fill"),
                **execution,
            )
        except Exception as trace_exc:
            _logger.warning("Failed to record accepted order %s in trace_store: %s", cl_ord_id, trace_exc)
    return True, str(order_id)
