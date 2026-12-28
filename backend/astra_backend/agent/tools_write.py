"""写操作提案构造工具（薄门面）：按领域拆分为 `write_tools/{strategy,risk_and_market,prompt_and_ops,schemas}`。"""
from __future__ import annotations

import uuid
from typing import Any, Dict

from astra_backend import dependencies as deps
from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    OnlineStrategyDraft,
    account_key,
    diff_versions,
    freeze_draft,
    get_version,
    list_versions,
    public_version,
    require_online_strategy,
)
from astra_backend.agent.write_tools.prompt_and_ops import (
    _propose_council_update,
    _propose_evolution_config_update,
    _propose_llm_settings_update,
    _propose_memory_mutation,
    _propose_ops_action,
    _propose_prompt_edit,
)
from astra_backend.agent.write_tools.risk_and_market import (
    _propose_instrument_change,
    _propose_order_mode_update,
    _propose_risk_reset,
    _propose_risk_update,
    _propose_trading_session_update,
)
from astra_backend.agent.write_tools.schemas import WRITE_TOOL_SCHEMAS
from astra_backend.agent.write_tools.shared_signal import SHARED_SIGNAL_TOOL_SCHEMA, _propose_shared_signal_control
from astra_backend.agent.write_tools.strategy import (
    _combined_prompt_text_for_diff,
    _propose_llm_strategy_version,
    _propose_playbook_state,
    _propose_policy_restore,
    _propose_strategy_activation,
    _propose_strategy_rollback,
    _propose_strategy_version,
)


def _item_id() -> str:
    return f"item_{uuid.uuid4().hex[:10]}"


from .change_control import bind, pause_proposal

WRITE_TOOL_SCHEMAS = [
    *WRITE_TOOL_SCHEMAS,
    {
        "name": "propose_entry_pause",
        "description": "暂停或恢复本站新开仓，需单独确认。保持已有仓位保护。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["paused"],
            "properties": {"paused": {"type": "boolean"}, "reason": {"type": "string"}},
        },
    },
]

_WRITE_BUILDERS = {
    "propose_entry_pause": pause_proposal,
    "propose_strategy_version": _propose_strategy_version,
    "propose_llm_strategy_version": _propose_llm_strategy_version,
    "propose_strategy_activation": _propose_strategy_activation,
    "propose_strategy_rollback": _propose_strategy_rollback,
    "propose_playbook_state": _propose_playbook_state,
    "propose_risk_update": _propose_risk_update,
    "propose_risk_reset": _propose_risk_reset,
    "propose_prompt_edit": _propose_prompt_edit,
    "propose_council_update": _propose_council_update,
    "propose_instrument_change": _propose_instrument_change,
    "propose_trading_session_update": _propose_trading_session_update,
    "propose_llm_settings_update": _propose_llm_settings_update,
    "propose_evolution_config_update": _propose_evolution_config_update,
    "propose_memory_mutation": _propose_memory_mutation,
    "propose_policy_restore": _propose_policy_restore,
    "propose_order_mode_update": _propose_order_mode_update,
    "propose_shared_signal_control": _propose_shared_signal_control,
    "propose_ops_action": _propose_ops_action,
}

if all(s.get("name") != SHARED_SIGNAL_TOOL_SCHEMA["name"] for s in WRITE_TOOL_SCHEMAS):
    WRITE_TOOL_SCHEMAS.append(SHARED_SIGNAL_TOOL_SCHEMA)


def is_write_proposal_tool(name: str) -> bool:
    return name in _WRITE_BUILDERS


def build_proposal_item(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    builder = _WRITE_BUILDERS.get(name)
    if not builder:
        raise ValueError(f"未知提案构造工具：{name}")
    return bind(builder(args or {}))
