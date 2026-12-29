"""JSON Schema declarations for Agent write-proposal tools."""
from __future__ import annotations

from typing import Any, Dict, List
from astra_backend.strategy_workbench import OnlineStrategyDraft

WRITE_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "propose_risk_update",
        "description": "生成模拟盘与实盘共用的风控变更提案。先读取当前参数，只修改用户指定的设置，由超级管理员确认后生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "suite_id": {"type": "string", "enum": ["conservative", "balanced", "aggressive"], "description": "可选：应用整套风控预设"},
                "values": {"type": "object", "description": "需要调整的 ASTRA_* 风控键与原生值（比例用小数如 0.25 表示 25%）"},
                "reason": {"type": "string", "description": "给用户看的修改原因说明"},
            },
        },
    },
    {
        "name": "propose_risk_reset",
        "description": "生成「重置风控为出厂基线」提案卡片（需二次确认 RESET RISK）。",
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
        },
    },
    {
        "name": "propose_prompt_edit",
        "description": "生成「提示词方案编辑/新增/启停/克隆/切换/回滚」提案卡片（默认精准编辑当前激活方案模块，只读 JSON 输出契约不可篡改）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["edit_module", "add_module", "toggle_module", "clone_profile", "activate_profile", "rollback_profile"]},
                "profile_id": {"type": "string", "description": "目标方案 ID，留空默认当前激活方案"},
                "pipeline": {"type": "string", "enum": ["trading_system", "trading_user", "evolution_system", "evolution_user"]},
                "module_id": {"type": "string", "description": "要编辑/启停的模块 ID（先用 get_prompt_library 查看）"},
                "module_title": {"type": "string", "description": "模块标题（匹配或新增模块名）"},
                "content": {"type": "string", "description": "修改后或新增模块的完整正文"},
                "enabled": {"type": "boolean", "description": "模块启停状态"},
                "new_name": {"type": "string", "description": "clone_profile 时的新方案名称"},
                "description": {"type": "string", "description": "clone_profile 时的方案说明"},
                "activate": {"type": "boolean", "description": "clone_profile 后是否立即激活"},
                "revision_id": {"type": "string", "description": "rollback_profile 时的修订 ID"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_council_update",
        "description": "生成「多模型投委会」变更提案卡片（总开关、仲裁模式、超时、各席位权重/模型/提示词）。",
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "consensus_mode": {"type": "string", "enum": ["standard", "cross_examination", "debate"]},
                "timeout_seconds": {"type": "number"},
                "role_updates": {"type": "object", "description": "按 role_id 映射要修改的席位字段"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_instrument_change",
        "description": "生成「交易标的池新增/移除」提案卡片（移除遵循持仓 Fail-Closed 与 BTC 保底红线）。",
        "parameters": {
            "type": "object",
            "required": ["action", "inst_id"],
            "properties": {
                "action": {"type": "string", "enum": ["add", "remove"]},
                "inst_id": {"type": "string", "description": "永续合约标识，如 AVAX-USDT-SWAP"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_trading_session_update",
        "description": "生成「交易时段闸门」变更提案卡片（控制允许 AI 决策开仓的北京时间窗口）。",
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "mode_outside": {"type": "string", "enum": ["manage_only", "off"]},
                "windows": {"type": "array", "items": {"type": "object"}, "description": "[{days:[0..6], start:'HH:MM', end:'HH:MM'}]"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_llm_settings_update",
        "description": "生成「交易 LLM 全局设置」变更提案卡片（切换已登记主脑模型、思考强度、超时、重试次数与回退链；绝不触碰密钥）。",
        "parameters": {
            "type": "object",
            "properties": {
                "active_model_id": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["none", "minimal", "low", "medium", "high", "auto"]},
                "thinking_timeout": {"type": "number"},
                "request_attempts": {"type": "integer"},
                "fallback_model_ids": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_evolution_config_update",
        "description": "生成「自进化引擎专属配置」变更提案卡片（模型、思考强度、超时、复盘深度与起算时间）。",
        "parameters": {
            "type": "object",
            "properties": {
                "model_id": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "max"]},
                "thinking_timeout": {"type": "number"},
                "analysis_depth": {"type": "string", "enum": ["standard", "deep"]},
                "start_time": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_memory_mutation",
        "description": "生成「自进化心法库增删改开关」提案卡片（新增条目须通过宪法红线校验）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["add", "toggle", "delete", "reset"]},
                "text": {"type": "string", "description": "action=add 时的心法文本"},
                "lesson_id": {"type": "string", "description": "action=toggle/delete 时的心法 ID"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_policy_restore",
        "description": "生成「回滚整套策略快照」提案卡片（应用前同样会先拍当前快照保护）。",
        "parameters": {
            "type": "object",
            "required": ["policy_hash"],
            "properties": {
                "policy_hash": {"type": "string", "description": "目标快照的 policy_hash 或 package_hash"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_order_mode_update",
        "description": "生成「切换委托订单执行模式 (limit / market / smart)」提案卡片，不直接落盘。",
        "parameters": {
            "type": "object",
            "required": ["order_mode"],
            "properties": {
                "order_mode": {"type": "string", "enum": ["limit", "market", "smart"], "description": "目标委托执行模式"},
                "reason": {"type": "string", "description": "变更原因"},
            },
        },
    },
    {
        "name": "propose_ops_action",
        "description": "生成可控运维触发提案卡片（执行实景预演 run_dry_run、触发自进化复盘 trigger_evolution_review、或清理过期挂单 cancel_stale_limit_orders）。",
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["run_dry_run", "trigger_evolution_review", "cancel_stale_limit_orders"]},
                "reason": {"type": "string", "description": "触发原因"},
            },
        },
    },
]

from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODES as _ONLINE_STRATEGY_MODES

WRITE_TOOL_SCHEMAS.extend([
    {
        "name": "propose_strategy_version",
        "description": "生成策略版本提案（支持 candidate_portfolio_v3 / quant_pure / llm_portfolio_v2）。批准后保存草案，可回测并在策略中心发布。",
        "parameters": OnlineStrategyDraft.model_json_schema(),
    },
    {
        "name": "propose_llm_strategy_version",
        "description": "创建携带改动假设、父版本血缘、风险覆盖参数与 Unified Diff 的策略候选版本提案（支持 V3 / Quant Pure / V2）。",
        "parameters": {
            "type": "object",
            "required": ["name", "hypothesis"],
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 80, "description": "候选版本名称"},
                "mode": {"type": "string", "enum": list(_ONLINE_STRATEGY_MODES)},
                "hypothesis": {"type": "string", "minLength": 1, "maxLength": 500, "description": "本次版本改动假设与预期"},
                "evidence": {"type": "string", "description": "Trace 归因/回测/Shadow 对比证据摘要"},
                "parent_version_id": {"type": "string", "description": "可选：父策略版本 ID（将自动生成提示词与参数 Unified Diff）"},
                "schema_version": {"type": "string", "enum": list(_ONLINE_STRATEGY_MODES)},
                "veto_mode": {"type": "string", "enum": ["llm", "deterministic"]},
                "cadence_minutes": {"type": "integer", "enum": [15, 30, 60, 120, 240]},
                "exit_policy": {"type": "string", "enum": ["chandelier", "managed"]},
                "counter_4h_policy": {"type": "string", "enum": ["llm_decides", "strict_4h"]},
                "council_enabled": {"type": "boolean"},
                "include_range_repricing": {"type": "boolean"},
                "allow_experimental_playbooks": {"type": "boolean"},
                "prompt_profile_id": {"type": "string", "maxLength": 100},
                "prompt_instruction": {"type": "string", "maxLength": 4000},
                "risk_overrides": {"type": "object", "additionalProperties": True, "description": "版本级风控参数覆盖键值"},
                "wakeup_policy": {"type": "object", "additionalProperties": True},
            },
        },
    },
    {
        "name": "propose_playbook_state",
        "description": "提议调整指定 Playbook 战法的状态（ACTIVE/CANARY/SHADOW_ONLY/DEMOTED/DISABLED）或权重，自动校验经验晋升门禁。",
        "parameters": {
            "type": "object",
            "required": ["playbook", "target_state"],
            "properties": {
                "playbook": {"type": "string", "description": "Playbook ID（如 S4_DONCHIAN_BREAKOUT / shock_confirm_fade / wide_range_repricing）"},
                "target_state": {"type": "string", "enum": ["ACTIVE", "CANARY", "SHADOW_ONLY", "DEMOTED", "DISABLED"]},
                "weight": {"type": "number", "minimum": 0.0, "maximum": 1.5},
                "note": {"type": "string"},
                "evidence": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_strategy_activation",
        "description": "提议在当前账户（demo/live）发布激活指定策略版本（含 CAS 并发校验与结构化版本对比；live 环境强制二次确认短语）。",
        "parameters": {
            "type": "object",
            "required": ["version_id"],
            "properties": {
                "version_id": {"type": "string", "description": "目标策略版本 ID"},
                "lab_job_id": {"type": "string", "description": "可选的 AI 归因实验任务 ID（32 位十六进制）"},
                "job_id": {"type": "string", "description": "可选：关联的回测任务 ID（32 位十六进制），将绑定到统一上线评审证据"},
                "reason": {"type": "string", "description": "发布说明"},
                "evidence": {"type": "string", "description": "回测/Shadow 对比依据"},
            },
        },
    },
    {
        "name": "propose_strategy_rollback",
        "description": "提议在当前账户将激活策略回滚到以前生效的策略版本（live 环境强制二次确认短语）。",
        "parameters": {
            "type": "object",
            "properties": {
                "target_version_id": {"type": "string", "description": "可选：明确回滚到的历史版本 ID"},
                "steps": {"type": "integer", "minimum": 1, "maximum": 50, "description": "按激活历史回退步数（默认 1）"},
                "reason": {"type": "string", "description": "回滚原因"},
            },
        },
    },
])
