"""Post-publish end-to-end diagnostic trace chain and runtime loaded-version confirmation (Task 06).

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


def _classify_item_stage(item: Mapping[str, Any], linked_orders: list[Mapping[str, Any]]) -> str:
    status = str(item.get("status") or "").strip().lower()
    stage = str(item.get("reject_stage") or "").strip().lower()
    code = str(item.get("reject_code") or "").strip().lower()
    action = str(item.get("action") or "").strip().upper()

    if any(str(o.get("state") or "").lower() in {"filled", "partially_filled"} for o in linked_orders):
        return "filled"
    if any(str(o.get("state") or "").lower() in {"submit_ambiguous", "live", "submitted"} for o in linked_orders):
        return "order_pending_or_unconfirmed"
    if any(str(o.get("state") or "").lower() in {"rejected", "failed"} for o in linked_orders):
        return "quote_or_order_rejected"
    if "timeout" in code or "fail_closed" in code or "llm_error" in code or "budget" in code:
        return "ai_fail_closed"
    if "veto" in code or "ai" in stage:
        return "ai_veto"
    if "spread" in code or "post_only" in code or "maker" in code or "quote" in stage:
        return "quote_or_order_rejected"
    if "data" in code or "missing_btc" in code or "candle" in code:
        return "data_unavailable"
    if status in {"blocked", "rejected"}:
        if "risk" in stage or "risk" in code or "slot" in code or "margin" in code or "rr" in code:
            return "risk_rejected"
        return "rule_rejected"
    if action == "WAIT":
        return "no_signal"
    if status == "filled":
        return "filled"
    return "unknown"


def build_runtime_diagnostics(
    account: str,
    *,
    trace_store: Any,
    parity_audit: Optional[Mapping[str, Any]] = None,
    shadow_report: Optional[Mapping[str, Any]] = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Assemble strictly account-scoped post-publish confirmation & end-to-end diagnostic chain."""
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

    ambiguous_orders = trace_store.list_ambiguous_or_live_intents(account_key=account) if account else []
    chain_rows: list[dict[str, Any]] = []
    stage_counts: dict[str, int] = {}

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
            linked_orders = orders_by_intent.get(intent_id, [])
            first_stage = _classify_item_stage(it, linked_orders)
            stage_counts[first_stage] = stage_counts.get(first_stage, 0) + 1
            order_summaries = []
            pos_uids: list[str] = []
            for lo in linked_orders:
                clord = str(lo.get("client_order_id") or "")
                matched_puids = list(pos_by_clord.get(clord) or [])
                if lo.get("position_uid"):
                    matched_puids.append(str(lo["position_uid"]))
                puid = matched_puids[0] if matched_puids else ""
                for mp in matched_puids:
                    pos_uids.append(mp)
                order_summaries.append({
                    "client_order_id": clord or None,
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

    # Parity audit summary (only attach if explicitly matching this account; otherwise mark unknown)
    parity_summary: dict[str, Any] = {"status": "unknown", "account_matched": False}
    if isinstance(parity_audit, Mapping):
        pa_acct = parity_audit.get("account_scope") or parity_audit.get("account_key")
        if pa_acct and str(pa_acct) == account:
            parity_summary = {
                "status": "matched",
                "account_matched": True,
                "generated_at_ms": parity_audit.get("generated_at_ms"),
                "cycles_audited": parity_audit.get("cycles_audited"),
                "intent_match_rate_pct": parity_audit.get("intent_match_rate_pct"),
            }
        elif pa_acct:
            parity_summary = {"status": "other_account_excluded", "account_matched": False}
        else:
            parity_summary = {"status": "unknown_account_unverified", "account_matched": False}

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

    recovery_guidance = (
        "检测到运行异常：建议先暂停新开仓并核对在途持仓的保护止损单（系统绝不自动平仓；回滚仅切换版本指针，不会撤销已成交订单或自动复原仓位）。"
        if anomalies
        else (
            "版本已保存，等待运行进程在下一决策周期上报实际加载版本。"
            if loaded_status == "awaiting_runtime_confirmation"
            else "运行进程已确认加载预期版本，可按需追踪单周期链路。"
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
        "stage_counts": stage_counts,
        "anomalies": anomalies,
        "recovery_guidance": recovery_guidance,
        "auto_close_disabled": True,
        "parity_audit": parity_summary,
        "shadow": shadow_summary,
        "live_forward_ai_attribution": get_live_forward_ai_attribution(account, strategy_version_id=expected_version),
        "chains": chain_rows,
    }
