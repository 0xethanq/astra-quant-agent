"""Row mappers and Markdown export helpers for AgentStore."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List


def json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return default


def row_to_session(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "actor": str(row["actor"]),
        "model_id": str(row["model_id"]),
        "pinned": bool(row["pinned"]),
        "summary_text": str(row["summary_text"] or ""),
        "summary_upto_msg_id": int(row["summary_upto_msg_id"] or 0),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def row_to_message(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "session_id": str(row["session_id"]),
        "role": str(row["role"]),
        "content": str(row["content"]),
        "reasoning": str(row["reasoning"]),
        "tool_calls": json_loads(row["tool_calls_json"], []),
        "proposal_ids": json_loads(row["proposal_ids_json"], []),
        "usage": json_loads(row["usage_json"], {}),
        "cards": json_loads(row["cards_json"], []),
        "followups": json_loads(row["followups_json"], []),
        "model_meta": json_loads(row["model_meta_json"], {}),
        "created_at": str(row["created_at"]),
    }


def row_to_proposal(row: sqlite3.Row) -> Dict[str, Any]:
    applied_res = json_loads(row["applied_result_json"], {})
    active = row["status"] == "pending" and str(row["resolved_at"]).startswith("applying:")
    if active:
        applied_res["needs_reconciliation"] = True
    return {
        "id": str(row["id"]),
        "session_id": str(row["session_id"]),
        "title": str(row["title"]),
        "summary": str(row["summary"]),
        "status": str(row["status"]),
        "items": json_loads(row["items_json"], []),
        "snapshot_hash": str(row["snapshot_hash"]),
        "pre_state": json_loads(row["pre_state_json"], {}),
        "applied_result": applied_res,
        "rolled_back": bool(isinstance(applied_res, dict) and applied_res.get("rolled_back", False)),
        "actor": str(row["actor"]),
        "created_at": str(row["created_at"]),
        "resolved_at": "" if active else str(row["resolved_at"]),
        "execution": json_loads(row["execution_json"], {}),
    }


def row_to_pref(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "content": str(row["content"]),
        "category": str(row["category"] or "general"),
        "created_by": str(row["created_by"] or "admin"),
        "updated_by": str(row["updated_by"] or "admin"),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "active": bool(row["active"]),
    }


def render_session_markdown(
    session: Dict[str, Any],
    messages: List[Dict[str, Any]],
    proposals: Dict[str, Dict[str, Any]],
) -> str:
    lines = [
        f"# {session['title']}",
        "",
        f"- Session ID: `{session['id']}`",
        f"- Model: `{session['model_id']}`",
        f"- Created: {session['created_at']}",
        f"- Updated: {session['updated_at']}",
        "",
        "---",
        "",
    ]
    for msg in messages:
        role_hdr = "User" if msg["role"] == "user" else "Astra Agent"
        ts = msg.get("created_at") or ""
        lines.append(f"## {role_hdr}" + (f" · `{ts}`" if ts else ""))
        lines.append("")
        if msg.get("reasoning"):
            lines.append("<details><summary>Reasoning</summary>")
            lines.append("")
            lines.append(msg["reasoning"])
            lines.append("")
            lines.append("</details>")
            lines.append("")
        tcs = msg.get("tool_calls") or []
        if tcs:
            lines.append("**Tool Calls:**")
            for tc in tcs:
                lines.append(f"- `{tc.get('name', 'tool')}` ({tc.get('status', 'ok')}): {tc.get('summary', '')}")
            lines.append("")
        if msg.get("content"):
            lines.append(msg["content"])
            lines.append("")
        for pid in msg.get("proposal_ids") or []:
            prop = proposals.get(str(pid))
            if prop:
                lines.append(f"> **Proposal `{prop['id']}` [{prop['status']}]**: {prop['title']}")
                lines.append("")
    return "\n".join(lines).strip() + "\n"
