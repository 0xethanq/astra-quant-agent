"""Per-turn tool selection. Authorization and cost limits apply even to invented tool calls."""

from __future__ import annotations

import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from .tools_read import READ_TOOL_SCHEMAS
from .tools_verify import VERIFY_TOOL_SCHEMAS
from .tools_write import WRITE_TOOL_SCHEMAS
from .memory_tools import MEMORY_TOOL_SCHEMAS


class StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Search(StrictArgs):
    query: str = Field(default="", max_length=100)
    path: str = Field(default="", max_length=240)
    start: int = Field(default=1, ge=1, le=100000)


class Edit(StrictArgs):
    path: str = Field(min_length=1, max_length=240)
    before: str = Field(min_length=1, max_length=5000)
    after: str = Field(max_length=8000)


class Patch(StrictArgs):
    reproduction: str = Field(default="", max_length=800)
    acceptance: str = Field(default="", max_length=800)
    summary: str = Field(min_length=1, max_length=240)
    edits: list[Edit] = Field(min_length=1, max_length=12)


class Load(StrictArgs):
    group: Literal[
        "risk",
        "orders",
        "losses",
        "models",
        "strategy",
        "replay",
        "operations",
        "memory",
        "signals",
        "research",
    ]


class Losses(StrictArgs):
    symbol: str = Field(default="", pattern="^[a-zA-Z0-9_-]{0,32}$")
    limit: int = Field(default=30, ge=1, le=100)
    days: int = Field(default=0, ge=0, le=365)


class Replay(Losses):
    position_uid: str = Field(default="", pattern="^[a-zA-Z0-9_.:-]{0,128}$")
    trigger_hundredths_r: int = Field(default=85, ge=1, le=500)
    cost_bps: int = Field(default=12, ge=0, le=100)


class Routing(StrictArgs):
    hours: int = Field(default=24, ge=1, le=744)


EXTRA = {
    "load_capability": (
        Load,
        "Load another group of tools for the next round. Only use when the requested capability is missing.",
    ),
    "replay_exit_protection": (
        Replay,
        "Offline paired exit replay. Trigger in hundredths of R, next-bar 30 bps lock, round-trip cost in bps. Days=0 searches recent history.",
    ),
    "inspect_model_routing": (
        Routing,
        "Inspect trading and agent fallback chains, model usage, failures, cached tokens and cost estimates without probes.",
    ),
    "check_stable_release": (
        StrictArgs,
        "Only for explicit update checks. Read stable release metadata without deploying.",
    ),
    "inspect_operations": (
        StrictArgs,
        "Inspect pool, jobs, backup reports, notification config, patrol, protection, active strategy and version.",
    ),
    "inspect_exit_losses": (
        Losses,
        "Group completed ledger legs by position, inspect loss after favorable moves and mark-price guard evidence.",
    ),
    "inspect_source": (
        Search,
        "Search project by filename, route or symbol with query. Read a result with path and start (1-based).",
    ),
    "draft_source_patch": (
        Patch,
        "Export one untested patch using unique exact text replacements in inspected files. No code runs or deploys.",
    ),
}
GROUPS = {
    "risk": (
        "风险|风控|杠杆|risk|leverage|限额|事故|降级|incident",
        "get_risk_config audit_strategy_conflicts inspect_risk_incidents inspect_system_health propose_risk_update propose_risk_reset propose_order_mode_update",
    ),
    "orders": (
        "开仓|订单|下单|成交|委托|order|币池|币种|标的|pool|instrument|挂单|滑点|等待|slippage",
        "inspect_operations get_live_account_and_positions get_risk_config inspect_order_execution_and_cancels diagnose_order_funnel inspect_trade_archive inspect_risk_incidents propose_instrument_change propose_order_mode_update",
    ),
    "losses": (
        "盈|亏|平仓|离场|锁利|出场|回吐|止损|胜率|台账|插针|退出|复盘|loss|profit|exit|trade|ledger|损耗|手续费|资金费|档案|archive",
        "inspect_exit_losses replay_exit_protection get_trade_performance_and_ledger inspect_trade_archive trace_trade_attribution trace_cycle_decision get_live_account_and_positions inspect_order_execution_and_cancels",
    ),
    "models": (
        "模型|故障切换|回退|容灾|failover|fallback|提示词|成本|token|model|llm|council|委员会|prompt|评估|scorecard",
        "inspect_model_routing inspect_llm_cost_breakdown inspect_evolution_scorecard get_prompt_library get_council_config inspect_council_debates propose_llm_settings_update propose_prompt_edit propose_council_update",
    ),
    "strategy": (
        "策略|版本|回滚|发布|验证|进化|strateg|rollback|publish|evolution",
        "list_strategy_versions compare_strategy_versions get_strategy_extras inspect_evolution_scorecard propose_strategy_version propose_llm_strategy_version propose_strategy_activation propose_strategy_rollback propose_playbook_state",
    ),
    "replay": (
        "回测|回放|replay|backtest",
        "replay_exit_protection get_strategy_replay get_strategy_replay_attribution list_strategy_versions backtest_risk_comparison walk_forward_backtest",
    ),
    "operations": (
        "暂停|恢复|通知|升级|更新|新版|稳定版|notification|release|upgrade|update|latest version|备份|任务|巡检|运维|健康|告警|故障|日志|复发|health|backup|pause|resume|logs|patrol|incident",
        "inspect_operations check_stable_release get_logs_and_audit inspect_patrol_and_alerts inspect_operational_insights inspect_system_health inspect_risk_incidents propose_entry_pause propose_ops_action propose_trading_session_update",
    ),
    "memory": (
        "记住|记忆|偏好|进化|memory|prefer|remember",
        "list_agent_preferences save_agent_preference remove_agent_preference propose_memory_mutation propose_evolution_config_update inspect_evolution_closed_loop inspect_evolution_and_shadow",
    ),
    "signals": (
        "共享|信号|快照|signal|policy|snapshot",
        "get_shared_signal_status propose_shared_signal_control list_policy_snapshots diff_policy_snapshot propose_policy_restore",
    ),
    "research": (
        "行情|机会|新闻|因子|特征|news|factor|market",
        "get_market_factors_and_decisions get_market_news_events inspect_feature_graduation inspect_opportunity_funnel",
    ),
}


def schema(name):
    model, description = EXTRA[name]
    params = model.model_json_schema()
    if model is Patch:
        params["properties"]["edits"]["items"] = params.pop("$defs")["Edit"]
    return dict(name=name, description=description, parameters=params)


class Toolbox:
    def __init__(self, mode: str, superadmin: bool, message: str):
        if mode not in ("analysis", "manage", "develop") or (
            mode == "develop" and not superadmin
        ):
            raise PermissionError("Unsupported agent mode")
        self.mode = mode if superadmin else "analysis"
        self.inspected = set()
        if self.mode == "develop":
            self.tools = [schema(n) for n in ("inspect_source", "draft_source_patch")]
            return
        # A model-generated call must never start another LLM run, replay job or shadow arm.
        self.catalog = {
            t["name"]: t
            for t in [*READ_TOOL_SCHEMAS, *VERIFY_TOOL_SCHEMAS]
            if t["name"] != "dry_run_decision_preview"
        }
        self.catalog.update(
            {
                n: schema(n)
                for n in (
                    "load_capability",
                    "replay_exit_protection",
                    "inspect_model_routing",
                    "check_stable_release",
                    "inspect_exit_losses",
                    "inspect_operations",
                )
            }
        )
        if not re.search(r"升级|更新|新版|稳定版|release|upgrade|update|latest version", message, re.I):
            self.catalog.pop("check_stable_release")
        if self.mode == "manage":
            self.catalog.update(
                {t["name"]: t for t in [*WRITE_TOOL_SCHEMAS, *MEMORY_TOOL_SCHEMAS]}
            )
        self.tools = [
            self.catalog[k] for k in ("get_system_overview", "load_capability")
        ]
        matches = [
            name
            for name, (pattern, _) in GROUPS.items()
            if re.search(pattern, message, re.I)
        ]
        # Exit replay is already in losses. Keep full strategy replays on demand.
        if "losses" in matches and "replay" in matches and "strategy" not in matches:
            matches.remove("replay")
        for name in matches[:2] or ["risk"]:
            self.load(name)
        if not matches:
            self.tools.extend(
                [
                    self.catalog[k]
                    for k in (
                        "diagnose_order_funnel",
                        "inspect_operations",
                        "inspect_exit_losses",
                    )
                ]
            )

    def load(self, group):
        names = GROUPS[group][1].split()
        keep = [t for t in self.tools[2:] if t["name"] not in names]
        self.tools = (
            self.tools[:2]
            + [self.catalog[n] for n in names if n in self.catalog]
            + keep[:7]
        )
        return {"loaded": [t["name"] for t in self.tools]}

    def extra(self, name, args):
        from . import project, diagnostics

        values = EXTRA[name][0].model_validate(args).model_dump()
        if name == "load_capability":
            return self.load(**values)
        if name == "inspect_source":
            result = project.inspect_source(**values)
            if result.get("lines"):
                self.inspected.add(result["path"])
            return result
        if name == "draft_source_patch":
            if any(x["path"] not in self.inspected for x in values["edits"]):
                raise ValueError("Inspect each source file before drafting")
            return project.draft_patch(**values)
        if name == "inspect_exit_losses":
            return diagnostics.exit_losses(**values)
        if name == "replay_exit_protection":
            from .exit_replay import replay_exit_protection

            return replay_exit_protection(**values)
        if name == "inspect_model_routing":
            return diagnostics.model_routing(**values)
        if name == "check_stable_release":
            return diagnostics.stable_release()
        if name == "inspect_operations":
            return diagnostics.operations()
        raise ValueError("Unsupported tool")


def count_usage(total: dict, usage: dict):
    for key, alias in (
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
    ):
        value = usage.get(key) or usage.get(alias)
        if type(value) is int and value >= 0:
            total[key] = total.get(key, 0) + value
    tokens = usage.get("total_tokens")
    if type(tokens) is int and tokens >= 0:
        total["reported_tokens"] = total.get("reported_tokens", 0) + tokens
    total["total_tokens"] = max(
        total.get("reported_tokens", 0),
        total.get("input_tokens", 0) + total.get("output_tokens", 0),
    )
