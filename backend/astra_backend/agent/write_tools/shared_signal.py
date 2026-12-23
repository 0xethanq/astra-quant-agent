"""Shared Signal Hub runtime control proposal builder (never mutates role or signal_file)."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List

SHARED_SIGNAL_TOOL_SCHEMA: Dict[str, Any] = {
    "name": "propose_shared_signal_control",
    "description": "生成「跨所共享信号总线 Follower 控制」提案卡片（仅支持暂停/恢复消费或切换 fallback_override 为 skip/local/跟随env，绝不改动角色或共享文件路径）。",
    "parameters": {
        "type": "object",
        "properties": {
            "paused": {"type": "boolean", "description": "是否暂停 Follower 消费共享信号"},
            "fallback_override": {"type": "string", "enum": ["", "skip", "local"], "description": "降级策略覆盖（空串恢复 env 默认）"},
            "reason": {"type": "string", "description": "变更原因"},
        },
    },
}


def _propose_shared_signal_control(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.brain.shared_signal_hub import load_shared_signal_control

    cur = load_shared_signal_control()
    payload: Dict[str, Any] = {}
    diffs: List[Dict[str, Any]] = []
    reason = str(args.get("reason") or "").strip()

    if args.get("paused") is not None:
        nxt_paused = bool(args["paused"])
        if nxt_paused != bool(cur.get("paused", False)):
            diffs.append({
                "field": "paused",
                "label": "暂停消费共享信号",
                "before": str(bool(cur.get("paused", False))),
                "after": str(nxt_paused),
            })
        payload["paused"] = nxt_paused

    if "fallback_override" in args and args.get("fallback_override") is not None:
        fb = str(args["fallback_override"] or "").strip().lower()
        if fb not in {"", "skip", "local"}:
            raise ValueError(f"不支持的 fallback_override：{fb}（仅允许 '' / skip / local）")
        if fb != str(cur.get("fallback_override") or ""):
            diffs.append({
                "field": "fallback_override",
                "label": "Follower 降级策略覆盖",
                "before": str(cur.get("fallback_override") or "env"),
                "after": fb or "env",
            })
        payload["fallback_override"] = fb

    if not diffs:
        raise ValueError("共享信号控制配置与当前一致，无变更")

    return {
        "id": f"item_{uuid.uuid4().hex[:10]}",
        "domain": "shared_signal",
        "action": "update",
        "title": "调整跨所共享信号总线控制",
        "reason": reason,
        "payload": payload,
        "diff_type": "kv",
        "diff": diffs,
        "warnings": ["仅影响本节点运行时 Follower 消费行为，role 与 signal_file 保持环境变量只读"],
        "high_risk": False,
        "required_phrase": "",
        "required_phrase_reason": "",
    }
