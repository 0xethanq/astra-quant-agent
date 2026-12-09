"""策略全链路 Trace 查询、归因分析、版本 Diff 与 Shadow 对比 Agent 工具。"""
from __future__ import annotations

from collections import defaultdict
import sqlite3
from typing import Any, Callable, Dict, List, Optional

from astra_backend.audit import record as audit_record
from astra_backend.shadow_runner import start_shadow_session
from astra_backend.strategy_replay_jobs import get_replay_job, list_replay_jobs
from astra_backend.strategy_workbench import account_key, diff_versions, get_version
from astra_backend.trace_store import get_trace_store
from scripts.backtest.robustness import compute_arm_robustness


def list_recent_trace_cycles(
    *,
    limit: int = 30,
    strategy_version_id: Optional[str] = None,
    account_scope: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query recent decision cycles from TraceStore without decompressing full snapshots."""
    store = get_trace_store()
    clauses: List[str] = []
    params: List[Any] = []
    if strategy_version_id:
        clauses.append("strategy_version_id = ?")
        params.append(str(strategy_version_id))
    if account_scope:
        clauses.append("account_key = ?")
        params.append(str(account_scope))
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = max(1, min(200, int(limit or 30)))
    params.append(lim)
    sql = (
        "SELECT cycle_id, account_key, venue, environment, strategy_version_id, "
        "strategy_schema, trigger_type, as_of_ms, snapshot_hash, model_call_id, "
        "prompt_fingerprint, macro_assessment, status, error, latency_ms, "
        "tokens_in, tokens_out, tokens_cached, created_ms, "
        "COALESCE((SELECT COUNT(*) FROM decision_items di WHERE di.cycle_id = dc.cycle_id), 0) AS item_count, "
        "COALESCE((SELECT COUNT(*) FROM order_intents oi WHERE oi.cycle_id = dc.cycle_id), 0) AS order_count "
        f"FROM decision_cycles dc {where_sql} "
        "ORDER BY as_of_ms DESC, created_ms DESC LIMIT ?"
    )
    with store._lock:
        conn = store._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    return [dict(r) for r in rows]


def _aggregate_replay_trades(trades: List[Dict[str, Any]]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    sym_buckets: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"trades": 0, "wins": 0, "net_pnl_usdt": 0.0, "fees_usdt": 0.0}
    )
    exit_buckets: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"trades": 0, "wins": 0, "net_pnl_usdt": 0.0}
    )
    for tr in trades:
        if not isinstance(tr, dict):
            continue
        sym = str(tr.get("symbol") or tr.get("inst_id") or tr.get("instId") or "UNKNOWN")
        reason = str(tr.get("exit_reason") or tr.get("reason") or "UNKNOWN")
        pnl = float(tr.get("net_pnl") or 0.0)
        fee = float(tr.get("fee") or 0.0) + float(tr.get("entry_fee") or 0.0)
        sb = sym_buckets[sym]
        sb["trades"] += 1
        if pnl > 0:
            sb["wins"] += 1
        sb["net_pnl_usdt"] += pnl
        sb["fees_usdt"] += fee

        eb = exit_buckets[reason]
        eb["trades"] += 1
        if pnl > 0:
            eb["wins"] += 1
        eb["net_pnl_usdt"] += pnl

    by_symbol = {
        sym: {
            "trades": b["trades"],
            "wins": b["wins"],
            "win_rate_pct": round((b["wins"] / b["trades"]) * 100.0, 2) if b["trades"] else 0.0,
            "net_pnl_usdt": round(b["net_pnl_usdt"], 4),
            "fees_usdt": round(b["fees_usdt"], 4),
        }
        for sym, b in sorted(sym_buckets.items(), key=lambda kv: abs(kv[1]["net_pnl_usdt"]), reverse=True)
    }
    by_exit_reason = {
        reason: {
            "trades": b["trades"],
            "wins": b["wins"],
            "win_rate_pct": round((b["wins"] / b["trades"]) * 100.0, 2) if b["trades"] else 0.0,
            "net_pnl_usdt": round(b["net_pnl_usdt"], 4),
        }
        for reason, b in sorted(exit_buckets.items(), key=lambda kv: kv[1]["trades"], reverse=True)
    }
    return by_symbol, by_exit_reason


def build_replay_attribution(job: Dict[str, Any]) -> Dict[str, Any]:
    """Compute per-arm symbol, regime, session, exit-reason and robustness attribution from a replay job."""
    report = job.get("report") if isinstance(job.get("report"), dict) else {}
    req = job.get("request") if isinstance(job.get("request"), dict) else {}
    initial_eq = float(req.get("initial_equity") or 10_000.0)
    arms_raw = [a for a in (report.get("arms") or []) if isinstance(a, dict)]
    arms_out: List[Dict[str, Any]] = []
    for arm in arms_raw:
        metrics = arm.get("metrics") if isinstance(arm.get("metrics"), dict) else {}
        trades = [t for t in (metrics.get("trades") or []) if isinstance(t, dict)]
        by_symbol, by_exit_reason = _aggregate_replay_trades(trades)
        metrics_summary = {k: v for k, v in metrics.items() if k not in {"trades", "equity_curve"}}
        action_counts = dict(arm.get("action_counts") or metrics.get("action_counts") or {})
        robustness = arm.get("robustness")
        breakdown = arm.get("breakdown")
        if not isinstance(robustness, dict) or not isinstance(breakdown, dict):
            computed = compute_arm_robustness(
                trades=trades,
                equity_curve=metrics.get("equity_curve") or [],
                initial_equity=float(metrics.get("initial_equity") or initial_eq),
                max_drawdown_pct=float(metrics.get("max_drawdown_pct") or 0.0),
                n_trials=max(1, len(arms_raw)),
            )
            robustness = robustness if isinstance(robustness, dict) else computed["robustness"]
            breakdown = breakdown if isinstance(breakdown, dict) else computed["breakdown"]
        arms_out.append({
            "version_id": arm.get("version_id"),
            "name": arm.get("name"),
            "mode": arm.get("mode"),
            "news_events_enabled": bool(arm.get("news_events_enabled")),
            "schema_version": arm.get("schema_version") or "legacy",
            "model": arm.get("model"),
            "metrics_summary": metrics_summary,
            "robustness": robustness,
            "action_counts": action_counts,
            "decisions": arm.get("decisions") or {},
            "token_usage": arm.get("token_usage") or {},
            "trade_count_sampled": len(trades),
            "by_symbol": by_symbol,
            "by_regime": breakdown.get("by_regime") or {},
            "by_session": breakdown.get("by_session") or {},
            "by_exit_reason": by_exit_reason,
        })
    return {
        "job_id": job.get("id") or "",
        "status": job.get("status") or "",
        "error": job.get("error"),
        "venue": report.get("venue") or job.get("venue") or "",
        "symbols": report.get("symbols") or req.get("symbols") or [],
        "data_from": report.get("data_from") or req.get("start") or "",
        "data_until_exclusive": report.get("data_until_exclusive") or req.get("end") or "",
        "cost_model": report.get("cost_model") or {},
        "sub_bars_1m_symbols": report.get("sub_bars_1m_symbols") or [],
        "comparison": report.get("comparison") or {},
        "arms": arms_out,
    }


def _tool_trace_cycle_decision(args: Dict[str, Any]) -> Dict[str, Any]:
    cycle_id = str(args.get("cycle_id") or "").strip()
    include_snapshot = bool(args.get("include_snapshot", False))
    store = get_trace_store()
    if cycle_id:
        res = store.trace_by_cycle(cycle_id, include_snapshot=include_snapshot)
        if res is None:
            return {"ok": False, "error": f"未找到决策周期：{cycle_id}"}
        return {"ok": True, **res}

    svid = str(args.get("strategy_version_id") or "").strip() or None
    try:
        limit = max(1, min(50, int(args.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    cycles = list_recent_trace_cycles(limit=limit, strategy_version_id=svid)
    return {
        "ok": True,
        "count": len(cycles),
        "strategy_version_id": svid,
        "cycles": cycles,
    }


def _tool_trace_trade_attribution(args: Dict[str, Any]) -> Dict[str, Any]:
    position_uid = str(args.get("position_uid") or "").strip()
    store = get_trace_store()
    if position_uid:
        res = store.trace_by_position(position_uid, include_snapshot=False)
        if res is None:
            return {"ok": False, "error": f"未找到持仓全链路：{position_uid}"}
        return {"ok": True, **res}

    inst_id = str(args.get("inst_id") or "").strip() or None
    svid = str(args.get("strategy_version_id") or "").strip() or None
    try:
        limit = max(1, min(200, int(args.get("limit") or 50)))
    except (TypeError, ValueError):
        limit = 50
    rows = store.query_closed_positions(inst_id=inst_id, strategy_version_id=svid, limit=limit)

    by_symbol: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "wins": 0, "net_pnl": 0.0, "fees": 0.0})
    by_version: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "wins": 0, "net_pnl": 0.0, "fees": 0.0})
    by_setup: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "wins": 0, "net_pnl": 0.0})
    total_pnl = 0.0
    wins = 0
    for row in rows:
        pnl = float(row.get("net_pnl") or 0.0)
        fee = float(row.get("open_fee") or 0.0) + float(row.get("close_fee") or 0.0)
        total_pnl += pnl
        is_win = pnl > 0
        if is_win:
            wins += 1
        sym = str(row.get("inst_id") or "UNKNOWN")
        ver = str(row.get("strategy_version_id") or "default")
        setup = str(row.get("entry_setup_type") or row.get("strategy_mode") or "legacy")

        by_symbol[sym]["count"] += 1
        by_symbol[sym]["wins"] += 1 if is_win else 0
        by_symbol[sym]["net_pnl"] += pnl
        by_symbol[sym]["fees"] += fee

        by_version[ver]["count"] += 1
        by_version[ver]["wins"] += 1 if is_win else 0
        by_version[ver]["net_pnl"] += pnl
        by_version[ver]["fees"] += fee

        by_setup[setup]["count"] += 1
        by_setup[setup]["wins"] += 1 if is_win else 0
        by_setup[setup]["net_pnl"] += pnl

    compact_rows = [
        {
            "position_uid": r.get("position_uid"),
            "inst_id": r.get("inst_id"),
            "pos_side": r.get("pos_side"),
            "strategy_version_id": r.get("strategy_version_id"),
            "strategy_mode": r.get("strategy_mode"),
            "entry_setup_type": r.get("entry_setup_type"),
            "exit_policy": r.get("exit_policy"),
            "open_ts_ms": r.get("open_ts_ms"),
            "close_ts_ms": r.get("close_ts_ms"),
            "close_reason": r.get("close_reason"),
            "close_cause": r.get("close_cause"),
            "net_pnl": r.get("net_pnl"),
            "open_fee": r.get("open_fee"),
            "close_fee": r.get("close_fee"),
            "mfe_r": r.get("mfe_r"),
            "mae_r": r.get("mae_r"),
            "exit_efficiency_pct": r.get("exit_efficiency_pct"),
            "open_cycle_id": r.get("open_cycle_id"),
            "close_cycle_id": r.get("close_cycle_id"),
        }
        for r in rows[:20]
    ]
    return {
        "ok": True,
        "filters": {"inst_id": inst_id, "strategy_version_id": svid, "limit": limit},
        "total_closed": len(rows),
        "wins": wins,
        "win_rate_pct": round((wins / len(rows)) * 100.0, 2) if rows else 0.0,
        "total_net_pnl_usdt": round(total_pnl, 4),
        "by_symbol": {k: {**v, "net_pnl": round(v["net_pnl"], 4), "fees": round(v["fees"], 4)} for k, v in by_symbol.items()},
        "by_strategy_version": {k: {**v, "net_pnl": round(v["net_pnl"], 4), "fees": round(v["fees"], 4)} for k, v in by_version.items()},
        "by_setup_type": {k: {**v, "net_pnl": round(v["net_pnl"], 4)} for k, v in by_setup.items()},
        "recent_positions": compact_rows,
    }


def _tool_compare_strategy_versions(args: Dict[str, Any]) -> Dict[str, Any]:
    base_id = str(args.get("base_version_id") or "").strip()
    target_id = str(args.get("target_version_id") or "").strip()
    if not base_id or not target_id:
        return {"ok": False, "error": "需要提供 base_version_id 和 target_version_id"}
    try:
        diff = diff_versions(base_id, target_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    matching_replays = []
    for job in list_replay_jobs():
        req = job.get("request") if isinstance(job.get("request"), dict) else {}
        vids = set(req.get("version_ids") or [])
        if base_id in vids and target_id in vids:
            matching_replays.append({
                "job_id": job.get("id"),
                "status": job.get("status"),
                "symbols": req.get("symbols"),
                "start": req.get("start"),
                "end": req.get("end"),
            })
    return {"ok": True, **diff, "matching_replays": matching_replays}


def _tool_get_strategy_replay_attribution(args: Dict[str, Any]) -> Dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "需要提供 job_id"}
    try:
        job = get_replay_job(job_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **build_replay_attribution(job)}


def _tool_start_shadow_comparison(args: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
    vid = str(args.get("candidate_version_id") or "").strip()
    if not vid:
        return {"ok": False, "error": "需要提供 candidate_version_id"}
    try:
        version = get_version(vid)
        initial_equity = float(args.get("initial_equity") or 10_000.0)
        risk_ratio = float(args.get("risk_ratio") or 0.015)
        replace = bool(args.get("replace", True))
        account = account_key()
        report = start_shadow_session(
            account,
            vid,
            initial_equity=initial_equity,
            risk_ratio=risk_ratio,
            candidate_version=version,
            replace=replace,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    audit_record(
        "strategy.shadow.start",
        "success",
        {"actor": actor, "via": "agent", "candidate_version_id": vid, "session_id": report.get("session_id")},
    )
    return {"ok": True, "account_scope": account, "shadow": report}


def _tool_get_market_news_events(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.editions import active_venue
    from scripts.news.events import NewsEventStore, now_ms, CLUSTER_MS

    event_id = str(args.get("event_id") or "").strip()
    try:
        limit = max(1, min(15, int(args.get("limit") or 6)))
        store = NewsEventStore()
        events = store.current(
            as_of_ms=now_ms(), venue=active_venue(), event_id=event_id, limit=limit,
            **({"lookback_ms": CLUSTER_MS} if event_id else {}),
        )
        return {"ok": True, "events": events, "sources": store.source_health()}
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {"ok": False, "error": "新闻事件库暂不可读"}


TRACE_READ_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "get_market_news_events",
        "description": "读取近期市场事件、来源连接状态和事件证据版本。转述、官方声明、澄清与链上确认各有范围。要核对模型实际看到的证据，调用 trace_cycle_decision 并包含快照。",
        "parameters": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "description": "指定事件 ID 时读取该事件"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 15},
            },
        },
    },
    {
        "name": "trace_cycle_decision",
        "description": "追踪决策周期全链路：按 cycle_id 查询上下文快照哈希、候选议案、order_intents 与关联持仓；不传 cycle_id 则列出最近决策周期。",
        "parameters": {
            "type": "object",
            "properties": {
                "cycle_id": {"type": "string", "description": "可选：指定周期 ID"},
                "strategy_version_id": {"type": "string", "description": "可选：按策略版本筛选最近周期"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "列出最近周期条数，默认 10"},
                "include_snapshot": {"type": "boolean", "description": "仅在指定 cycle_id 时可选包含完整上下文快照，默认 false"},
            },
        },
    },
    {
        "name": "trace_trade_attribution",
        "description": "归因分析已平仓交易表现：传入 position_uid 查单笔完整开平仓链路；否则按策略版本或标的聚合胜率、净盈亏、手续费与剧本归因。",
        "parameters": {
            "type": "object",
            "properties": {
                "position_uid": {"type": "string", "description": "可选：指定持仓 UID 查看完整开/平仓周期链路"},
                "inst_id": {"type": "string", "description": "可选：按交易标的筛选"},
                "strategy_version_id": {"type": "string", "description": "可选：按策略版本筛选"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "聚合样本数上限，默认 50"},
            },
        },
    },
    {
        "name": "compare_strategy_versions",
        "description": "结构化对比两个策略版本（配置字段 Diff、风控参数 Diff、提示词 Unified Diff，及已跑通的双臂回测记录）。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_version_id": {"type": "string", "description": "基线版本 ID"},
                "target_version_id": {"type": "string", "description": "候选对比版本 ID"},
            },
            "required": ["base_version_id", "target_version_id"],
        },
    },
    {
        "name": "get_strategy_replay_attribution",
        "description": "获取已完成双臂策略回测的任务归因分解（按标的、平仓原因、动作分布、Token 消耗及两臂指标差值）。",
        "parameters": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "32 位回测任务 ID"},
            },
            "required": ["job_id"],
        },
    },
]

TRACE_READ_HANDLERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "get_market_news_events": _tool_get_market_news_events,
    "trace_cycle_decision": _tool_trace_cycle_decision,
    "trace_trade_attribution": _tool_trace_trade_attribution,
    "compare_strategy_versions": _tool_compare_strategy_versions,
    "get_strategy_replay_attribution": _tool_get_strategy_replay_attribution,
}

SHADOW_START_SCHEMA: Dict[str, Any] = {
    "name": "start_shadow_comparison",
    "description": "（仅超级管理员）为当前账户启动并行 Shadow 前向评估会话，让候选策略在真实行情 Tick 上零资金影子试跑并与实时主策略对比分歧。",
    "parameters": {
        "type": "object",
        "properties": {
            "candidate_version_id": {"type": "string", "description": "候选策略版本 ID"},
            "initial_equity": {"type": "number", "description": "影子虚拟资金（默认 10000 USDT）"},
            "risk_ratio": {"type": "number", "description": "单笔风险比例（默认 0.015）"},
            "replace": {"type": "boolean", "description": "是否覆盖当前已有影子会话（默认 true）"},
        },
        "required": ["candidate_version_id"],
    },
}


def is_shadow_start_tool(name: str) -> bool:
    return name == "start_shadow_comparison"


def execute_shadow_start_tool(name: str, args: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
    if name != "start_shadow_comparison":
        return {"ok": False, "error": f"未知影子启动工具：{name}"}
    return _tool_start_shadow_comparison(args, actor=actor)
