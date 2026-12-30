"""Post-publish end-to-end Pure-AI diagnostic trace chain and runtime loaded-version confirmation.

Strictly read-only, account-scoped, and explicit-key correlated:
`account -> loaded_version -> cycle_id -> intent_id -> client_order_id -> position_uid`.
Never guesses links by timestamp/symbol alone, never exposes credentials/raw prompts,
and never triggers automatic position closes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from astra_backend.attribution.live_forward import get_live_forward_ai_attribution
from astra_backend.shadow_runner import get_shadow_report
from astra_backend.strategy_workbench import list_versions
from astra_backend.trace.schema import UNCERTAIN_ORDER_STATES

PURE_AI_DIAGNOSTIC_STAGES: tuple[str, ...] = (
    "data_unavailable",
    "ai_fail_closed",
    "ai_wait",
    "geometry_invalid",
    "capital_guard_rejected",
    "execution_quote_rejected",
    "order_unfilled_or_ambiguous",
    "filled",
)


def _parse_iso_ms(raw: Any) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def classify_pure_ai_stage(item: Mapping[str, Any], linked_orders: list[Mapping[str, Any]]) -> str:
    """Classify a decision item into the 8-stage Pure-AI first-divergence taxonomy (or 'unknown')."""
    status = str(item.get("status") or "").strip().lower()
    stage = str(item.get("reject_stage") or "").strip().lower()
    code = str(item.get("reject_code") or "").strip().lower()
    detail = str(item.get("reject_detail") or "").strip().lower()
    action = str(item.get("action") or "").strip().upper()
    blob = f"{stage} {code} {detail}"

    if any(str(o.get("state") or "").lower() in {"filled", "partially_filled"} for o in linked_orders):
        return "filled"
    if any(str(o.get("state") or "").lower() in (
        *UNCERTAIN_ORDER_STATES, "accepted", "live", "submitted", "canceled", "expired",
    ) for o in linked_orders):
        return "order_unfilled_or_ambiguous"
    if any(str(o.get("state") or "").lower() in {"rejected", "failed"} for o in linked_orders):
        return "execution_quote_rejected"
    if any(tok in blob for tok in ("missing_btc", "candle", "data_unavailable", "stale_market", "market_data")):
        return "data_unavailable"
    if any(tok in blob for tok in ("timeout", "fail_closed", "llm_error", "budget", "parse_error", "schema")):
        return "ai_fail_closed"
    if any(tok in blob for tok in ("geometry", "invalid_sl", "invalid_tp", "stop_side", "rr_invalid", "net_rr")):
        return "geometry_invalid"
    if any(tok in blob for tok in ("spread", "post_only", "maker", "quote", "tick", "min_sz", "slippage", "execution")):
        return "execution_quote_rejected"
    if status in {"blocked", "rejected"}:
        if any(tok in blob for tok in (
            "risk", "slot", "margin", "leverage", "cap", "pause", "session", "drawdown",
            "circuit", "notional", "exposure", "capital", "gate", "concurrent",
        )):
            return "capital_guard_rejected"
        return "capital_guard_rejected"
    if action == "WAIT" or status == "wait":
        return "ai_wait"
    if status == "filled":
        return "filled"
    if status in {"selected", "submitted", "pending"}:
        return "order_unfilled_or_ambiguous"
    return "unknown"


# Backward-compatible internal alias
_classify_item_stage = classify_pure_ai_stage


def build_runtime_diagnostics(
    account: str,
    *,
    trace_store: Any,
    shadow_report: Optional[Mapping[str, Any]] = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Assemble strictly account-scoped post-publish confirmation & 8-stage Pure-AI diagnostic chain."""
    listing = list_versions(account)
    expected_version = listing.get("active_version")
    history = listing.get("activation_history") or []
    latest_activation = history[0] if history else None
    activation_ms = _parse_iso_ms((latest_activation or {}).get("at"))

    cycles = trace_store.list_cycles(account_key=account, limit=max(1, min(int(limit), 20))) if account else []
    latest_cycle = cycles[0] if cycles else None
    observed_version = (latest_cycle or {}).get("strategy_version_id")
    observed_at_ms = (latest_cycle or {}).get("as_of_ms") or (latest_cycle or {}).get("created_ms")

    if expected_version is None:
        loaded_status = "no_active_version"
    elif latest_cycle is None:
        loaded_status = "awaiting_runtime_confirmation"
    elif activation_ms is not None and observed_at_ms is not None and int(observed_at_ms) < activation_ms:
        loaded_status = "awaiting_runtime_confirmation"
    elif observed_version == expected_version:
        loaded_status = "confirmed"
    elif not observed_version:
        loaded_status = "unknown"
    else:
        loaded_status = "version_mismatch"

    # Reconciliation also scans ordinary working orders. Only uncertain outcomes warrant recovery advice.
    ambiguous_orders = trace_store.list_ambiguous_or_live_intents(
        account_key=account, states=UNCERTAIN_ORDER_STATES,
    ) if account else []
    chain_rows: list[dict[str, Any]] = []
    stage_counts: dict[str, int] = {stage: 0 for stage in PURE_AI_DIAGNOSTIC_STAGES}

    for cyc in cycles:
        cid = str(cyc.get("cycle_id") or "")
        if not cid:
            continue
        full = trace_store.trace_by_cycle(cid, account=account, include_news=False)
        if not full:
            continue
        items = full.get("items") or []
        orders = full.get("orders") or []
        positions = full.get("positions") or []
        orders_by_intent: dict[str, list[dict[str, Any]]] = {}
        for o in orders:
            iid = str(o.get("intent_id") or "")
            if iid:
                orders_by_intent.setdefault(iid, []).append(o)
        pos_by_uid = {str(p.get("position_uid")): p for p in positions if p.get("position_uid")}
        pos_by_clord: dict[str, list[str]] = {}
        for p in positions:
            puid = str(p.get("position_uid") or "")
            if not puid:
                continue
            for col in ("open_client_order_id", "close_client_order_id"):
                cl = str(p.get(col) or "")
                if cl:
                    pos_by_clord.setdefault(cl, []).append(puid)

        sanitized_items: list[dict[str, Any]] = []
        for it in items[:30]:
            intent_id = str(it.get("intent_id") or "")
            linked_orders = orders_by_intent.get(intent_id, []) if intent_id else []
            first_stage = classify_pure_ai_stage(it, linked_orders) if intent_id else "unknown"
            stage_counts[first_stage] = stage_counts.get(first_stage, 0) + 1
            order_summaries = []
            pos_uids: list[str] = []
            for lo in linked_orders:
                clord = str(lo.get("client_order_id") or "")
                matched_puids = list(pos_by_clord.get(clord) or []) if clord else []
                if lo.get("position_uid"):
                    matched_puids.append(str(lo["position_uid"]))
                puid = matched_puids[0] if matched_puids else ""
                for mp in matched_puids:
                    pos_uids.append(mp)
                order_summaries.append({
                    "client_order_id": clord or "unknown",
                    "state": lo.get("state") or "unknown",
                    "order_type": lo.get("order_type"),
                    "position_uid": puid or None,
                    "position_known": bool(puid and puid in pos_by_uid),
                })
            sanitized_items.append({
                "intent_id": intent_id or "unknown",
                "inst_id": it.get("inst_id"),
                "item_kind": it.get("item_kind"),
                "action": it.get("action"),
                "status": it.get("status") or "unknown",
                "first_divergence_stage": first_stage,
                "reject_stage": it.get("reject_stage"),
                "reject_code": it.get("reject_code"),
                "orders": order_summaries,
                "position_uids": sorted(set(pos_uids)),
            })

        chain_rows.append({
            "cycle_id": cid,
            "as_of_ms": cyc.get("as_of_ms"),
            "strategy_version_id": cyc.get("strategy_version_id") or "unknown",
            "strategy_schema": cyc.get("strategy_schema"),
            "trigger_type": cyc.get("trigger_type"),
            "items_count": len(items),
            "orders_count": len(orders),
            "positions_count": len(positions),
            "items": sanitized_items,
        })

    shadow_data = shadow_report if shadow_report is not None else get_shadow_report(account)
    shadow_summary = (
        {
            "session_id": shadow_data.get("session_id"),
            "status": shadow_data.get("status"),
            "candidate_version_id": shadow_data.get("candidate_version_id"),
            "cycles_evaluated": shadow_data.get("cycles_evaluated"),
            "divergence_count": shadow_data.get("divergence_count"),
            "live_trading_disabled": True,
            "forward_ai_attribution": shadow_data.get("forward_ai_attribution"),
        }
        if isinstance(shadow_data, Mapping) and shadow_data.get("account_key") == account
        else None
    )

    anomalies: list[str] = []
    if loaded_status == "version_mismatch":
        anomalies.append("runtime_version_mismatch")
    if ambiguous_orders:
        anomalies.append("ambiguous_or_unconfirmed_orders")
    if stage_counts.get("ai_fail_closed", 0) > 0:
        anomalies.append("recent_ai_fail_closed")
    if stage_counts.get("data_unavailable", 0) > 0:
        anomalies.append("recent_data_unavailable")

    from astra_backend.evolution_eval import build_post_publish_observation

    baseline_version = (
        str(latest_activation.get("from_version") or "").strip() or None
        if isinstance(latest_activation, Mapping)
        else listing.get("previous_version")
    )
    post_publish_observation = build_post_publish_observation(
        account,
        trace_store=trace_store,
        activation_ms=activation_ms,
        active_version=expected_version,
        baseline_version=baseline_version,
        loaded_status=loaded_status,
        anomalies=anomalies,
        stage_counts=stage_counts,
    )
    for code in post_publish_observation.get("rollback_reasons") or ():
        if code not in anomalies:
            anomalies.append(code)

    recovery_guidance = (
        "检测到运行异常：建议先暂停新开仓并核对在途持仓的保护止损单（系统绝不自动平仓；回滚仅切换版本指针，不会撤销已成交订单或自动复原仓位）。"
        if anomalies
        else (
            "版本已保存，等待运行进程在下一决策周期上报实际加载版本。"
            if loaded_status == "awaiting_runtime_confirmation"
            else "运行进程已确认加载预期版本，可按需追踪单周期 8 阶段诊断链路。"
        )
    )

    return {
        "account_scope": account,
        "expected_version_id": expected_version,
        "observed_version_id": observed_version,
        "observed_at_ms": observed_at_ms,
        "loaded_version_status": loaded_status,
        "last_activation": (
            {
                "from_version": latest_activation.get("from_version"),
                "to_version": latest_activation.get("to_version"),
                "at": latest_activation.get("at"),
                "action": latest_activation.get("action"),
            }
            if isinstance(latest_activation, Mapping)
            else None
        ),
        "ambiguous_orders_count": len(ambiguous_orders),
        "stage_taxonomy": list(PURE_AI_DIAGNOSTIC_STAGES),
        "stage_counts": stage_counts,
        "anomalies": anomalies,
        "recovery_guidance": recovery_guidance,
        "auto_close_disabled": True,
        "shadow": shadow_summary,
        "post_publish_observation": post_publish_observation,
        "live_forward_ai_attribution": get_live_forward_ai_attribution(account, strategy_version_id=expected_version),
        "chains": chain_rows,
    }
