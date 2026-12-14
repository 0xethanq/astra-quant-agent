"""JSON Schema declarations for Agent read-only tools."""
from __future__ import annotations

from typing import Any, Dict, List

READ_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "get_system_overview",
        "description": "获取系统运行总览（模拟/实盘环境、持仓挂单数、数据健康、激活模型、风控红线、投委会、标的池、交易时段与当前策略快照）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_live_account_and_positions",
        "description": "查询实时账户权益、可用保证金、当前持仓明细（含浮盈、杠杆与保护单状态）和在途挂单。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_trade_performance_and_ledger",
        "description": "查询历史平仓台账统计：总胜率、盈亏比、净盈亏、分币种战绩及最近平仓明细（可按币种过滤，用于亏损复盘与归因）。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "可选币种过滤（如 BTC 或 BTC-USDT-SWAP）"},
                "limit": {"type": "integer", "description": "返回最近多少笔已平仓记录（1~100，默认25）"},
            },
        },
    },
    {
        "name": "get_market_factors_and_decisions",
        "description": "查询最新7梯队量化因子快照、AI 主脑最新决策与思维链摘要（可选附带最近决策历史）。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "可选标的过滤，如 BTC-USDT-SWAP"},
                "include_history": {"type": "boolean", "description": "是否返回最近决策历史"},
                "history_limit": {"type": "integer", "description": "决策历史条数（1~20，默认5）"},
            },
        },
    },
    {
        "name": "get_logs_and_audit",
        "description": "查看系统运行日志（trader/backend/scheduler）及后台操作审计记录，支持按级别或关键字过滤。",
        "parameters": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["trader", "backend", "scheduler", "gateway"], "description": "日志源"},
                "lines": {"type": "integer", "description": "返回日志行数（10~200，默认60）"},
                "level": {"type": "string", "description": "可选日志级别过滤（INFO/WARNING/ERROR/CRITICAL）"},
                "keyword": {"type": "string", "description": "可选关键词过滤"},
                "include_audit": {"type": "boolean", "description": "是否同时返回最近管理员审计记录"},
                "audit_limit": {"type": "integer", "description": "审计记录条数（默认25）"},
            },
        },
    },
    {
        "name": "get_risk_config",
        "description": "查询模拟盘与实盘共用的风控、订单路由和出场设置，包括可修改项、当前值及生效值。生成变更前用此工具核对参数。",
        "parameters": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "description": "可选分组过滤：exposure/exit_strategy/per_trade/stop_loss/pyramiding"},
                "keys": {"type": "array", "items": {"type": "string"}, "description": "可选：仅查看指定参数键"},
            },
        },
    },
    {
        "name": "get_prompt_library",
        "description": "查询提示词方案库、当前激活方案、各管线模块清单及完整正文（修改提示词前务必先调用本工具查看精确 module_id 与内容）。",
        "parameters": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string", "description": "留空则查看当前激活方案"},
                "pipeline": {"type": "string", "enum": ["trading_system", "trading_user", "evolution_system", "evolution_user"], "description": "可选管线过滤"},
                "include_content": {"type": "boolean", "description": "是否返回模块正文（编辑前请传 true）"},
            },
        },
    },
    {
        "name": "get_council_config",
        "description": "查询多模型投委会开关、仲裁模式、超时预算、各席位角色提示词/权重/绑定模型健康度及历史带单归因战绩。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_strategy_extras",
        "description": "查询交易标的池、交易时段闸门、LLM 全局设置（主脑/思考强度/回退链，不含密钥）、自进化模型配置与心法库条目。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "list_policy_snapshots",
        "description": "列出当前策略指纹与历史归档策略快照列表（用于版本对比与回滚）。",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "返回数量（默认15）"}},
        },
    },
    {
        "name": "diff_policy_snapshot",
        "description": "对比指定历史策略快照（policy_hash 或 package_hash）与当前运行态的详细差异。",
        "parameters": {
            "type": "object",
            "required": ["target_hash"],
            "properties": {"target_hash": {"type": "string", "description": "目标快照的 policy_hash 或 package_hash"}},
        },
    },
    {
        "name": "diagnose_order_funnel",
        "description": "深度诊断近期开单漏斗（决策动作分布、CIO采纳归属、遗漏降级率、距上次成交小时数、TTL/偏离撤单与R:R拦截统计）。",
        "parameters": {
            "type": "object",
            "properties": {
                "cycles": {"type": "integer", "description": "统计最近多少轮决策历史（1~200，默认48）"},
            },
        },
    },
    {
        "name": "audit_strategy_conflicts",
        "description": "全面体检风控参数数学死锁（SL/TP/RR）、委托订单模式与超时配置兼容性、提示词正文与投委会席位冲突。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_council_debates",
        "description": "透视最近 N 轮多模型投委会辩论详情（模式、总耗时、CIO与各参谋席位响应/耗时/权重、共识矩阵与裁决归属）。",
        "parameters": {
            "type": "object",
            "properties": {
                "cycles": {"type": "integer", "description": "查看最近几轮委员会裁决（1~50，默认12）"},
            },
        },
    },
    {
        "name": "inspect_order_execution_and_cancels",
        "description": "查看委托订单模式、本地开仓意图队列、在途活动挂单以及近期撮合下单/撤单/拦截日志（自动脱敏）。",
        "parameters": {
            "type": "object",
            "properties": {
                "lines": {"type": "integer", "description": "返回日志行数（10~120，默认50）"},
            },
        },
    },
    {
        "name": "inspect_evolution_and_shadow",
        "description": "查看自进化复盘报告（离场质量 MFE/MAE 汇总、影子对照收益提升、币种动态乘数及候选提案队列）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_parity_audit",
        "description": "查看最新一次实盘↔回测一致性审计报告（意图一致率、计划价格几何偏差、滑点偏差、漂移告警与不匹配样本）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_llm_cost_breakdown",
        "description": "按模型与席位/调用方维度查看大模型调用量、失败次数、平均耗时、Token 消耗及估算费用（USD）。",
        "parameters": {
            "type": "object",
            "properties": {
                "hours": {"type": "number", "description": "统计最近多少小时（留空或 0 表示累计全量）"},
            },
        },
    },
    {
        "name": "inspect_feature_graduation",
        "description": "评估 4 项默认关闭的高阶能力（影子评估、置信度分档仓位、无进展时间止损、顺势金字塔加仓）的循证毕业就绪度与阻塞条件。",
        "parameters": {
            "type": "object",
            "properties": {
                "run_golden": {"type": "boolean", "description": "是否顺带执行离线 BTC 急跌共振黄金压力场景校验（默认 false）"},
            },
        },
    },
    {
        "name": "inspect_opportunity_funnel",
        "description": "查看最新一次多周期候选引擎（V3）的机会漏斗明细、拦截原因统计、持仓逻辑重估及 Zero-Token 节省情况。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_playbook_scorecard",
        "description": "查看全部量化策略战法（Playbook）的生命周期状态（ACTIVE/CANARY/SHADOW_ONLY/DEMOTED）、贝叶斯胜率与实盘/影子盈亏记分牌。",
        "parameters": {"type": "object", "properties": {}},
    },
]
