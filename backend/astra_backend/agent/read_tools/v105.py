"""v1.0.5 Agent read tools: Shared Signal Hub, Patrol/Alerts/Guardrails, and M1-M5 evolution closed loop."""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, List

from astra_backend.config import env_bool, env_float, env_int

_logger = logging.getLogger(__name__)

V105_READ_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "get_shared_signal_status",
        "description": "读取跨所共享信号总线实时拓扑、Leader/Follower 角色、订阅者心跳延迟、漂移跳过计数、当前降级策略与累计节省 LLM 费用。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_patrol_and_alerts",
        "description": "读取最新 Copilot Patrol 巡检体检报告、实时 Ops Alerts 告警评估结果，以及 Smart Amend / L2 流动性门控 / WS Sidecar 三项执行护栏状态。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_evolution_closed_loop",
        "description": "读取 M1-M5 进化闭环只读分析：What-If 离场反事实实验室报告、因果教训（Causal Lessons）影响评估与 v2 进化提案队列。",
        "parameters": {
            "type": "object",
            "properties": {
                "cost_bps": {"type": "number", "description": "可选：What-If 滑点与手续费成本基点（默认 10）"},
                "atr_4h_mult": {"type": "number", "description": "可选：What-If 4H 吊灯 ATR 倍数（默认 2.5）"},
            },
        },
    },
    {
        "name": "inspect_operational_insights",
        "description": "只读查询当前账户的策略启用窗口表现、待核对异常订单、未恢复运营告警、数据源新鲜度与决策实验室案例/评测概况。",
        "parameters": {
            "type": "object",
            "properties": {
                "hours": {"type": "integer", "description": "查询回看小时数（1–744，默认 24）"},
                "issues_only": {"type": "boolean", "description": "是否仅返回待核对异常订单（默认 true）"},
            },
        },
    },
]


def _tool_get_shared_signal_status(_args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.brain.shared_signal_hub import build_shared_signal_status

    return {"ok": True, **build_shared_signal_status(include_topology=True)}


def _execution_guardrails_snapshot() -> Dict[str, Any]:
    ws_enabled = env_bool("ASTRA_WS_SIDECAR_ENABLED", False)
    ws_age_s: float | None = None
    ws_ok: bool | None = None
    try:
        from astra_backend.dependencies import DATA_DIR
        from astra_backend.metrics_collectors import collect_market_stream_health

        ms = collect_market_stream_health(Path(DATA_DIR) / "market_stream_health.json")
        if isinstance(ms, dict) and ms.get("written_at_ms"):
            ws_age_s = round(max(0.0, time.time() - float(ms["written_at_ms"]) / 1000.0), 1)
            ws_ok = ws_age_s <= 120.0
    except Exception as exc:
        _logger.debug("WS sidecar health read skipped in agent tool: %s", exc)
    return {
        "smart_amend": {
            "enabled": env_bool("ASTRA_SMART_AMEND_ENABLED", False),
            "max_reprices": env_int("ASTRA_SMART_AMEND_MAX_REPRICES", 2),
        },
        "l2_liquidity_gate": {
            "enabled": env_bool("ASTRA_L2_LIQUIDITY_GATE_ENABLED", False),
            "max_spread_bps": env_float("ASTRA_L2_MAX_SPREAD_BPS", 12.0),
            "min_depth_coverage_ratio": env_float("ASTRA_L2_MIN_DEPTH_COVERAGE_RATIO", 2.0),
        },
        "ws_sidecar": {
            "enabled": ws_enabled,
            "proximity_pct": env_float("ASTRA_WS_WATCHDOG_PROXIMITY_PCT", 0.005),
            "age_seconds": ws_age_s,
            "healthy": ws_ok,
        },
    }


def _tool_inspect_patrol_and_alerts(_args: Dict[str, Any]) -> Dict[str, Any]:
    patrol: Dict[str, Any] | None = None
    try:
        from scripts.copilot_patrol import load_latest_patrol
        loaded = load_latest_patrol()
        patrol = loaded if isinstance(loaded, dict) else None
    except Exception as exc:
        _logger.debug("Copilot patrol load skipped: %s", exc)

    alerts: List[Dict[str, Any]] = []
    try:
        from astra_backend.ops_alerts import evaluate_snapshot_rules
        from astra_backend.metrics_collectors import collect_metrics_snapshot

        snap = collect_metrics_snapshot() if callable(collect_metrics_snapshot) else {}
        if isinstance(snap, dict):
            alerts = list(evaluate_snapshot_rules(snap))
    except Exception as exc:
        _logger.debug("Ops alert snapshot evaluation skipped: %s", exc)

    from astra_backend.insights.monitoring import sources
    from astra_backend.insights.reports import now_ms
    from astra_backend.strategy_workbench import account_key
    return {
        "ok": True,
        "source_quality": sources(account_key(), now_ms()),
        "patrol": patrol,
        "alerts": alerts,
        "alerts_count": len(alerts),
        "execution_guardrails": _execution_guardrails_snapshot(),
    }


def _tool_inspect_evolution_closed_loop(args: Dict[str, Any]) -> Dict[str, Any]:
    cost_bps = float((args or {}).get("cost_bps") or 10.0)
    atr_4h_mult = float((args or {}).get("atr_4h_mult") or 2.5)
    cost_bps = max(0.0, min(cost_bps, 100.0))
    atr_4h_mult = max(0.5, min(atr_4h_mult, 10.0))

    what_if: Dict[str, Any] | None = None
    try:
        from astra_backend.dependencies import DATA_DIR
        from astra_backend.evolution.what_if_exit import run_what_if_exit_lab

        from astra_backend.editions import active_venue
        from astra_backend.sandbox.data_warehouse import CandleWarehouse
        from scripts.okx_runtime import current_environment

        env = current_environment()
        db = Path(DATA_DIR) / "candle_warehouse.db"
        if db.is_file():
            what_if = run_what_if_exit_lab(
                warehouse=CandleWarehouse(db, readonly=True),
                account_key=env.identity, venue=active_venue(), environment=env.mode,
                round_trip_cost_bps=cost_bps, atr_4h_mult=atr_4h_mult,
            )
    except Exception as exc:
        _logger.debug("What-if exit lab unavailable: %s", exc)

    causal: List[Dict[str, Any]] = []
    try:
        from astra_backend.evolution.causal_lessons import evaluate_all_causal_lessons

        res = evaluate_all_causal_lessons()
        if isinstance(res, list):
            causal = res[:20]
        elif isinstance(res, dict):
            causal = list(res.get("lessons") or [])[:20]
    except Exception as exc:
        _logger.debug("Causal lessons evaluation unavailable: %s", exc)

    queue: Dict[str, Any] = {}
    try:
        from astra_backend.evolution.proposal_gate import load_proposal_queue

        loaded_q = load_proposal_queue()
        if isinstance(loaded_q, dict):
            queue = loaded_q
    except Exception as exc:
        _logger.debug("Evolution proposal queue v2 unavailable: %s", exc)

    return {
        "ok": True,
        "what_if_exits": what_if,
        "causal_lessons": causal,
        "evolution_proposals_v2": queue,
    }


def _tool_inspect_operational_insights(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.insights import monitoring, reports
    from astra_backend.insights.repository import Records
    from astra_backend.strategy_workbench import account_key

    raw_hours = (args or {}).get("hours", 24)
    try:
        hours = max(1, min(int(raw_hours), 744))
    except (TypeError, ValueError):
        hours = 24
    issues_only = bool((args or {}).get("issues_only", True))
    scope = account_key()
    now = reports.now_ms()

    try:
        rep = reports.report(scope, hours, issues_only=issues_only, now=now)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "hours": hours}

    active_incidents: List[Dict[str, Any]] = []
    lab_summary: Dict[str, Any] = {"cases_count": 0, "runs_count": 0}
    monitor_enabled = False
    try:
        with Records(scope).transaction() as db:
            monitor_enabled = bool(db.get("settings", "enabled"))
            events = db.listing("incident", 200)
            active_incidents = [e for e in events if e.get("level")]
            cases = db.listing("case", 100)
            runs = db.listing("run", 50)
            lab_summary = {
                "cases_count": len(cases),
                "runs_count": len(runs),
                "latest_run": (
                    {
                        "id": runs[0].get("id"),
                        "models": runs[0].get("models"),
                        "state": runs[0].get("state"),
                        "completed_calls": len(runs[0].get("results") or []),
                        "total_calls": runs[0].get("calls"),
                    }
                    if runs
                    else None
                ),
            }
    except Exception as exc:
        _logger.debug("Operational records read skipped in agent tool: %s", exc)

    return {
        "ok": True,
        "environment": rep.get("environment"),
        "hours": hours,
        "quality": rep.get("quality"),
        "sources": monitoring.sources(scope, now),
        "metrics": rep.get("metrics"),
        "activation_windows": (rep.get("windows") or [])[:10],
        "flagged_orders_total": rep.get("flagged"),
        "sample_orders": (rep.get("orders") or [])[:20],
        "monitor_enabled": monitor_enabled,
        "active_incidents": active_incidents[:20],
        "decision_lab": lab_summary,
    }


V105_READ_HANDLERS = {
    "get_shared_signal_status": _tool_get_shared_signal_status,
    "inspect_patrol_and_alerts": _tool_inspect_patrol_and_alerts,
    "inspect_evolution_closed_loop": _tool_inspect_evolution_closed_loop,
    "inspect_operational_insights": _tool_inspect_operational_insights,
}
