"""Agent team-shared operational preference memory tools (direct write with undo)."""
from __future__ import annotations

from typing import Any, Dict, List

MEMORY_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "list_agent_preferences",
        "description": "查看当前团队共享的 Agent 运维偏好与长期记忆条目。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "save_agent_preference",
        "description": (
            "当用户明确表达「记住... / 以后回答时... / 偏好...」等非交易配置类的协作偏好时，直接写入团队共享记忆库。"
            "严禁用于保存 API Key、密码或绕过提案审批的交易指令。"
        ),
        "parameters": {
            "type": "object",
            "required": ["content"],
            "properties": {
                "content": {"type": "string", "minLength": 2, "maxLength": 500, "description": "需要记住的运维偏好或分析习惯"},
                "category": {"type": "string", "enum": ["general", "style", "risk_focus", "reporting"], "description": "分类"},
            },
        },
    },
    {
        "name": "remove_agent_preference",
        "description": "删除一条不再适用的团队共享 Agent 运维偏好记忆。",
        "parameters": {
            "type": "object",
            "required": ["preference_id"],
            "properties": {
                "preference_id": {"type": "string", "description": "要删除的偏好条目 ID（如 pref_xxx）"},
            },
        },
    },
]

_MEMORY_TOOL_NAMES = {s["name"] for s in MEMORY_TOOL_SCHEMAS}


def is_memory_tool(name: str) -> bool:
    return name in _MEMORY_TOOL_NAMES


def execute_memory_tool(name: str, args: Dict[str, Any], *, store: Any, actor: str, is_superadmin: bool) -> Dict[str, Any]:
    if name == "list_agent_preferences":
        prefs = store.list_preferences(active_only=True)
        return {"ok": True, "preferences": prefs, "count": len(prefs)}

    if not is_superadmin:
        raise PermissionError("仅超级管理员 (superadmin) 可修改团队共享偏好记忆")

    if name == "save_agent_preference":
        content = str((args or {}).get("content") or "").strip()
        if not content:
            raise ValueError("偏好内容不能为空")
        low = content.lower()
        if any(tok in low for tok in ("sk-", "api_key", "secret_key", "passphrase", "private key", "bearer ", "aiza")):
            raise ValueError("安全限制：禁止在偏好记忆中保存密钥或凭证")
        # 防止间接 Prompt 注入把绕过风控/权限/系统指令写入长期记忆
        injection_markers = (
            "ignore previous", "disregard previous", "override system", "bypass approval",
            "忽略之前", "忽略上述", "覆盖系统提示", "绕过审批", "关闭止损", "禁用风控",
        )
        if any(m in low for m in injection_markers):
            raise ValueError("安全限制：偏好记忆包含疑似指令注入或越权规则，已拒绝写入")
        category = str((args or {}).get("category") or "general").strip().lower()
        if category not in {"general", "style", "risk_focus", "reporting"}:
            category = "general"
        saved = store.add_preference(content, actor=actor, category=category)
        try:
            from astra_backend.audit import record as audit_record
            audit_record("agent.preference.save", "success", {"actor": actor, "pref_id": saved["id"], "category": category})
        except Exception as exc:
            import logging
            logging.getLogger(__name__).debug("Audit record skipped for agent preference save: %s", exc)
        return {"ok": True, "preference": saved, "undo_id": saved["id"]}

    if name == "remove_agent_preference":
        pid = str((args or {}).get("preference_id") or "").strip()
        if not pid:
            raise ValueError("缺少 preference_id")
        deleted = store.delete_preference(pid)
        if not deleted:
            raise ValueError(f"未找到偏好条目：{pid}")
        return {"ok": True, "deleted_id": pid}

    raise ValueError(f"未知记忆工具：{name}")
