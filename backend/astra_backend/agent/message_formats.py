"""Provider message and tool schema conversion."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List

def _normalize_tools_for_format(api_format: str, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not tools:
        return []
    if api_format == "claude_messages":
        return [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]
    if api_format == "openai_responses":
        return [
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for t in tools
    ]


def _convert_messages_for_claude(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
    system_parts: List[str] = []
    out: List[Dict[str, Any]] = []
    pending_tool_results: List[Dict[str, Any]] = []

    def _flush_tool_results() -> None:
        if pending_tool_results:
            out.append({"role": "user", "content": list(pending_tool_results)})
            pending_tool_results.clear()

    for m in messages:
        role = m.get("role", "user")
        if role == "system":
            if m.get("content"):
                system_parts.append(str(m["content"]))
            continue
        if role == "tool":
            pending_tool_results.append({
                "type": "tool_result",
                "tool_use_id": str(m.get("tool_call_id") or ""),
                "content": str(m.get("content") or "{}"),
            })
            continue

        _flush_tool_results()
        if role == "assistant" and m.get("tool_calls"):
            blocks: List[Dict[str, Any]] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": str(m["content"])})
            for tc in m.get("tool_calls") or []:
                args = tc.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                    "name": str(tc.get("name") or ""),
                    "input": args if isinstance(args, dict) else {},
                })
            out.append({"role": "assistant", "content": blocks})
        else:
            out.append({"role": role, "content": str(m.get("content") or "")})

    _flush_tool_results()
    return "\n\n".join(system_parts), out


def _convert_messages_for_responses(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "user")
        if role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(m.get("tool_call_id") or ""),
                "output": str(m.get("content") or "{}"),
            })
            continue
        if role == "assistant" and m.get("tool_calls"):
            if m.get("content"):
                items.append({"role": "assistant", "content": str(m["content"])})
            for tc in m.get("tool_calls") or []:
                raw_args = tc.get("arguments")
                arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                    "name": str(tc.get("name") or ""),
                    "arguments": arg_str,
                })
            continue
        items.append({"role": role, "content": str(m.get("content") or "")})
    return items


def _convert_messages_for_openai_chat(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "user")
        if role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": str(m.get("tool_call_id") or ""),
                "content": str(m.get("content") or "{}"),
            })
            continue
        if role == "assistant" and m.get("tool_calls"):
            formatted_calls = []
            for tc in m.get("tool_calls") or []:
                raw_args = tc.get("arguments")
                arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
                formatted_calls.append({
                    "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                    "type": "function",
                    "function": {"name": str(tc.get("name") or ""), "arguments": arg_str},
                })
            out.append({
                "role": "assistant",
                "content": str(m.get("content") or "") or None,
                "tool_calls": formatted_calls,
            })
            continue
        out.append({"role": role, "content": str(m.get("content") or "")})
    return out
