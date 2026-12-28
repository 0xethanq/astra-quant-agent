"""Inline pre-apply proposal editing, re-precheck, and automated dialog receipts."""
from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List, Optional

_logger = logging.getLogger(__name__)

# Editable domains & actions (Prompt text, policy restore, strategy drafts & memory remain read-only)
_EDITABLE_RULES = {
    ("risk", "update"),
    ("order_mode", "update"),
    ("council", "update"),
    ("trading_session", "update"),
    ("llm", "update"),
    ("evolution", "update"),
    ("shared_signal", "update"),
}


def is_item_editable(item: Dict[str, Any]) -> bool:
    domain = str(item.get("domain") or "")
    action = str(item.get("action") or "update")
    return (domain, action) in _EDITABLE_RULES


def recompute_item_with_overrides(
    item: Dict[str, Any],
    overrides: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply validated inline numeric/boolean/enum overrides and rerun backend precheck."""
    if not overrides or not isinstance(overrides, dict):
        return item
    if not is_item_editable(item):
        raise ValueError(f"提案项 {item.get('domain')}/{item.get('action')} 为只读审批类型，不支持行内微调")

    from astra_backend.agent.tools_write import build_proposal_item

    domain = str(item.get("domain") or "")
    base_payload = copy.deepcopy(item.get("payload") if isinstance(item.get("payload"), dict) else {})
    reason = str(item.get("reason") or "")
    from .change_control import Conflict
    editable = set(base_payload.get("values", {})) if domain == "risk" else set(base_payload)
    if overrides.keys() - (editable - {"roles", "windows"}):
        raise Conflict("微调超出原提案范围")
    for key, value in overrides.items():
        before = (base_payload["values"] if domain == "risk" else base_payload)[key]
        if type(before) is bool and type(value) is not bool:
            raise ValueError("开关字段必须为布尔值")
        if type(before) in (int, float) and type(value) not in (int, float):
            raise ValueError("数值字段类型无效")

    if domain == "risk":
        merged_vals = dict(base_payload.get("values") or {})
        for k, v in overrides.items():
            if not str(k).startswith("ASTRA_"):
                raise ValueError(f"非法风控参数键：{k}")
            merged_vals[str(k)] = v
        args: Dict[str, Any] = {"values": merged_vals, "reason": reason}
        if base_payload.get("suite_id"):
            args["suite_id"] = base_payload["suite_id"]
        rebuilt = build_proposal_item("propose_risk_update", args)
    elif domain == "order_mode":
        mode = str(overrides.get("order_mode") if "order_mode" in overrides else base_payload.get("order_mode") or "").strip().lower()
        rebuilt = build_proposal_item("propose_order_mode_update", {"order_mode": mode, "reason": reason})
    elif domain == "council":
        args = {
            "enabled": overrides["enabled"] if "enabled" in overrides else base_payload.get("enabled"),
            "consensus_mode": overrides["consensus_mode"] if "consensus_mode" in overrides else base_payload.get("consensus_mode"),
            "timeout_seconds": overrides["timeout_seconds"] if "timeout_seconds" in overrides else base_payload.get("timeout_seconds"),
            "reason": reason,
        }
        rebuilt = build_proposal_item("propose_council_update", args)
    elif domain == "trading_session":
        args = {
            "enabled": overrides["enabled"] if "enabled" in overrides else base_payload.get("enabled"),
            "mode_outside": overrides["mode_outside"] if "mode_outside" in overrides else base_payload.get("mode_outside"),
            "windows": base_payload.get("windows"),
            "reason": reason,
        }
        rebuilt = build_proposal_item("propose_trading_session_update", args)
    elif domain == "llm":
        args = {k: (overrides[k] if k in overrides else base_payload.get(k)) for k in ("active_model_id", "reasoning_effort", "thinking_timeout", "request_attempts", "fallback_model_ids")}
        args["reason"] = reason
        rebuilt = build_proposal_item("propose_llm_settings_update", args)
    elif domain == "evolution":
        args = {k: (overrides[k] if k in overrides else base_payload.get(k)) for k in ("model_id", "reasoning_effort", "thinking_timeout", "analysis_depth", "start_time")}
        args["reason"] = reason
        rebuilt = build_proposal_item("propose_evolution_config_update", args)
    elif domain == "shared_signal":
        args = {
            "paused": overrides["paused"] if "paused" in overrides else base_payload.get("paused"),
            "fallback_override": overrides["fallback_override"] if "fallback_override" in overrides else base_payload.get("fallback_override"),
            "reason": reason,
        }
        rebuilt = build_proposal_item("propose_shared_signal_control", args)
    else:
        raise ValueError(f"暂不支持微调该域：{domain}")

    # Preserve original item ID so UI selection & confirmations stay aligned
    rebuilt["id"] = str(item.get("id") or rebuilt["id"])
    if "approval" in item:
        rebuilt["approval"] = item["approval"]
    rebuilt["edited"] = True
    return rebuilt


def precheck_proposal_overrides(
    proposal: Dict[str, Any],
    item_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Preview recalculated items, precheck status, and required confirmation phrases without mutating DB."""
    if not proposal:
        raise KeyError("未找到变更提案")
    raw_overrides = item_overrides or {}
    preview_items: List[Dict[str, Any]] = []
    required_phrases: List[str] = []
    errors: Dict[str, str] = {}

    for it in proposal.get("items") or []:
        iid = str(it.get("id") or "")
        ov = raw_overrides.get(iid)
        if ov:
            try:
                updated_it = recompute_item_with_overrides(it, ov)
            except Exception as exc:
                errors[iid] = str(exc)
                updated_it = it
        else:
            updated_it = it
        preview_items.append(updated_it)
        phrase = str(updated_it.get("required_phrase") or "").strip()
        if phrase and phrase not in required_phrases:
            required_phrases.append(phrase)

    return {
        "ok": len(errors) == 0,
        "proposal_id": proposal.get("id"),
        "items": preview_items,
        "required_phrases": required_phrases,
        "errors": errors,
    }


def append_proposal_receipt(
    store: Any,
    proposal: Dict[str, Any],
    *,
    event: str,
    actor: str,
    summary_lines: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Append an auditable receipt message to the session after apply/reject/rollback."""
    session_id = str(proposal.get("session_id") or "")
    if not session_id or not store.get_session(session_id):
        return None
    title = str(proposal.get("title") or proposal.get("id") or "proposal")
    if event == "applied":
        head = f"✅ **Proposal Applied**: {title} (by `{actor}`)"
        followups = [
            f"Verify the effect of applied proposal \"{title}\" and inspect latest state",
            "Check if any risk conflicts or warnings remain after this change",
        ]
    elif event == "partially_applied":
        head = f"⚠️ **Proposal Partially Applied**: {title} (by `{actor}`)"
        followups = [
            f"Inspect why part of proposal \"{title}\" failed and suggest a fix",
        ]
    elif event == "rejected":
        head = f"🚫 **Proposal Rejected**: {title} (by `{actor}`)"
        followups = [
            "Suggest a safer alternative proposal based on current diagnostics",
        ]
    elif event == "rolled_back":
        head = f"↩️ **Proposal Rolled Back**: {title} (by `{actor}`)"
        followups = [
            "Confirm current configuration has returned cleanly to the pre-change state",
        ]
    else:
        head = f"ℹ️ **Proposal {event}**: {title} (by `{actor}`)"
        followups = []

    body_parts = [head]
    for ln in (summary_lines or [])[:8]:
        body_parts.append(f"- {ln}")
    try:
        return store.append_message(
            session_id,
            role="assistant",
            content="\n".join(body_parts),
            followups=followups,
            model_meta={
                "kind": "proposal_receipt",
                "receipt_event": event,
                "proposal_id": str(proposal.get("id") or ""),
                "actor": actor,
            },
        )
    except Exception as exc:
        _logger.debug("Failed to append proposal receipt for %s: %s", proposal.get("id"), exc)
        return None
