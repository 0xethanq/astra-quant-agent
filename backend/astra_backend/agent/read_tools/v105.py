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
    {
        "name": "inspect_system_health",
        "description": "读取统一系统健康中心实时诊断快照（8 大维度：行情、账户、AI、订单执行滑点与等待、五级风控、持仓保护、系统资源与模型/交易成本）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "inspect_risk_incidents",
        "description": "读取当前账户的风控事件中心与事故复盘记录（未恢复与已恢复事故、最高风控等级、拦截的开仓/加仓意图明细与周期时间线）。",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["all", "open", "recovered"], "description": "事故状态筛选（默认 all）"},
                "peak": {"type": "string", "enum": ["mild", "moderate", "severe", "emergency"], "description": "可选最高等级筛选"},
                "limit": {"type": "integer", "description": "返回事件条数（1–30，默认 12）"},
            },
        },
    },
    {
        "name": "inspect_trade_archive",
        "description": "读取当前账户的交易全生命周期档案与执行质量分析（成交率、滑点、成交等待、手续费、资金费、净损耗、未成交/拦截决策）；传入 position_uid 时返回单笔 7 阶段完整档案。",
        "parameters": {
            "type": "object",
            "properties": {
                "window": {"type": "string", "enum": ["24h", "7d", "30d", "all"], "description": "统计时间窗口（默认 7d）"},
                "status": {"type": "string", "enum": ["all", "open", "closed"], "description": "持仓状态筛选（默认 all）"},
                "symbol": {"type": "string", "description": "可选标的过滤，如 BTC-USDT-SWAP"},
                "position_uid": {"type": "string", "description": "可选单笔持仓 UID；传入时返回单笔 7 阶段完整档案"},
                "limit": {"type": "integer", "description": "返回交易条数（1–30，默认 12）"},
            },
        },
    },
    {
        "name": "inspect_evolution_scorecard",
        "description": "读取当前账户的 6 维度独立 AI 评估记分卡（真实盈亏、执行损耗、主动管理反事实、风控拦截贡献、模型可靠性与成本、证据充分度）及发布后自动观察与回滚建议。",
        "parameters": {
            "type": "object",
            "properties": {
                "window": {"type": "string", "enum": ["24h", "7d", "30d", "all"], "description": "统计窗口（默认 7d）"},
                "version": {"type": "string", "description": "可选策略版本过滤"},
            },
        },
    },
    {
        "name": "inspect_fault_drills",
        "description": "只读查看离线故障注入与灾备恢复演练清单及最近一次隔离演练结果（绝不触发演练或修改运行状态）。",
        "parameters": {"type": "object", "properties": {}},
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

    health_summary: Dict[str, Any] | None = None
    try:
        from astra_backend.health_center import health_snapshot

        snap_h = health_snapshot()
        if isinstance(snap_h, dict):
            health_summary = {
                "state": snap_h.get("state"),
                "venue": snap_h.get("venue"),
                "environment": snap_h.get("environment"),
                "non_healthy": [
                    {"area": c.get("area"), "state": c.get("state"), "reason": c.get("reason")}
                    for c in (snap_h.get("checks") or [])
                    if isinstance(c, dict) and c.get("state") != "healthy"
                ],
            }
    except Exception as exc:
        _logger.debug("Health center summary skipped in agent tool: %s", exc)

    latest_drill: Dict[str, Any] | None = None
    try:
        from astra_backend.fault_drills import load_latest_report

        rep_d = load_latest_report()
        if isinstance(rep_d, dict):
            latest_drill = {
                "status": rep_d.get("status"),
                "passed": rep_d.get("passed"),
                "total": rep_d.get("total"),
                "finished_at_ms": rep_d.get("finished_at_ms"),
            }
    except Exception as exc:
        _logger.debug("Fault drill summary skipped in agent tool: %s", exc)

    from astra_backend.insights.monitoring import sources
    from astra_backend.insights.reports import now_ms
    from astra_backend.strategy_workbench import account_key
    return {
        "ok": True,
        "source_quality": sources(account_key(), now_ms()),
        "health_center": health_summary,
        "latest_fault_drill": latest_drill,
        "patrol": patrol,
        "issue_tracker": (patrol or {}).get("issue_tracker") if isinstance(patrol, dict) else None,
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


def _tool_inspect_system_health(_args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.health_center import health_snapshot

    return {"ok": True, **health_snapshot()}


def _tool_inspect_risk_incidents(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.risk_incidents import HistoryUnavailable, review

    raw = args or {}
    status = str(raw.get("status") or "all").strip().lower()
    if status not in {"all", "open", "recovered"}:
        status = "all"
    peak = str(raw.get("peak") or "").strip().lower() or None
    if peak not in {None, "mild", "moderate", "severe", "emergency"}:
        peak = None
    try:
        limit = max(1, min(30, int(raw.get("limit") or 12)))
    except (TypeError, ValueError):
        limit = 12
    try:
        return {"ok": True, **review(status=status, peak=peak, limit=limit)}
    except HistoryUnavailable:
        return {"ok": False, "error": "risk_history_unavailable"}


def _tool_inspect_trade_archive(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.trade_archive import ArchiveUnavailable, archive_view, dossier_view

    raw = args or {}
    uid = str(raw.get("position_uid") or "").strip()
    try:
        if uid:
            return {"ok": True, **dossier_view(uid)}
        window = str(raw.get("window") or "7d").strip().lower()
        if window not in {"24h", "7d", "30d", "all"}:
            window = "7d"
        status = str(raw.get("status") or "all").strip().lower()
        if status not in {"all", "open", "closed"}:
            status = "all"
        symbol = str(raw.get("symbol") or "").strip() or None
        try:
            limit = max(1, min(30, int(raw.get("limit") or 12)))
        except (TypeError, ValueError):
            limit = 12
        return {"ok": True, **archive_view(window=window, status=status, symbol=symbol, limit=limit)}
    except LookupError:
        return {"ok": False, "error": "position_not_found", "position_uid": uid}
    except ArchiveUnavailable:
        return {"ok": False, "error": "trade_archive_unavailable"}


def _tool_inspect_evolution_scorecard(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.evolution_eval import build_evolution_scorecard
    from astra_backend.strategy_workbench import account_key
    from astra_backend.trace.post_publish_chain import build_runtime_diagnostics
    from astra_backend.trace_store import get_trace_store

    raw = args or {}
    window = str(raw.get("window") or "7d").strip().lower()
    if window not in {"24h", "7d", "30d", "all"}:
        window = "7d"
    version = str(raw.get("version") or "").strip() or None
    account = account_key()
    store = get_trace_store()
    scorecard = build_evolution_scorecard(account, window=window, version=version, trace_store=store)
    diag = build_runtime_diagnostics(account, trace_store=store, limit=6)
    return {
        "ok": True,
        "scorecard": scorecard,
        "post_publish_observation": diag.get("post_publish_observation"),
    }


def _tool_inspect_fault_drills(_args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.fault_drills import list_scenarios, load_latest_report

    return {
        "ok": True,
        "scenarios": list_scenarios(),
        "latest": load_latest_report(),
    }


V105_READ_HANDLERS = {
    "get_shared_signal_status": _tool_get_shared_signal_status,
    "inspect_patrol_and_alerts": _tool_inspect_patrol_and_alerts,
    "inspect_evolution_closed_loop": _tool_inspect_evolution_closed_loop,
    "inspect_operational_insights": _tool_inspect_operational_insights,
    "inspect_system_health": _tool_inspect_system_health,
    "inspect_risk_incidents": _tool_inspect_risk_incidents,
    "inspect_trade_archive": _tool_inspect_trade_archive,
    "inspect_evolution_scorecard": _tool_inspect_evolution_scorecard,
    "inspect_fault_drills": _tool_inspect_fault_drills,
}
