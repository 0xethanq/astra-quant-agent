"""Agent live account, ledger, factor, logs & telemetry read tools."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List

from astra_backend import dependencies as deps
from astra_backend.audit import recent as audit_recent
from astra_backend.config import settings


def _tr():
    from astra_backend.agent import tools_read as mod
    return mod


def _tool_get_live_account_and_positions(_args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        import astra_backend.dashboard_cache as dash_cache
        cache = getattr(dash_cache, "CACHE_DATA", None)
    except Exception as exc:
        return {"available": False, "error": str(exc)}
    if not isinstance(cache, dict) or not cache:
        trackers = _tr()._read_data_json("position_trackers.json", {})
        return {
            "available": False,
            "note": "实时看板缓存尚未预热，仅返回本地追踪记录",
            "trackers": trackers if isinstance(trackers, dict) else {},
        }
    return {
        "available": True,
        "environment": cache.get("environment"),
        "account": cache.get("account"),
        "positions": cache.get("positions") or [],
        "pending_orders": cache.get("pending_orders") or [],
        "algo_protection": cache.get("algo_protection"),
        "data_health": cache.get("data_health"),
    }


def _tool_get_trade_performance_and_ledger(args: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(args.get("symbol") or "").strip().upper()
    try:
        limit = max(1, min(int(args.get("limit") or 25), 100))
    except (TypeError, ValueError):
        limit = 25

    ledger = _tr()._read_data_json("trading_ledger.json", [])
    rows = ledger if isinstance(ledger, list) else (ledger.get("trades") or ledger.get("records") or [] if isinstance(ledger, dict) else [])
    closed: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        inst = str(row.get("inst") or row.get("instId") or row.get("name") or "").upper()
        if symbol and symbol not in inst:
            continue
        if str(row.get("status") or "").lower() == "closed":
            closed.append(row)

    wins = 0
    losses = 0
    total_pnl = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    by_symbol: Dict[str, Dict[str, Any]] = {}
    for row in closed:
        inst = str(row.get("inst") or row.get("instId") or row.get("name") or "UNKNOWN")
        pnl_raw = row.get("net_pnl") if row.get("net_pnl") is not None else row.get("pnl")
        try:
            pnl = float(pnl_raw or 0.0)
        except (TypeError, ValueError):
            pnl = 0.0
        total_pnl += pnl
        bucket = by_symbol.setdefault(inst, {"trades": 0, "wins": 0, "pnl": 0.0})
        bucket["trades"] += 1
        bucket["pnl"] = round(bucket["pnl"] + pnl, 2)
        if pnl > 0:
            wins += 1
            gross_profit += pnl
            bucket["wins"] += 1
        elif pnl < 0:
            losses += 1
            gross_loss += abs(pnl)

    total = len(closed)
    recent_slice = [
        {
            "inst": r.get("inst") or r.get("instId"),
            "side": r.get("side") or r.get("posSide"),
            "open_time": r.get("open_time"),
            "close_time": r.get("close_time"),
            "net_pnl": r.get("net_pnl") if r.get("net_pnl") is not None else r.get("pnl"),
            "roi_pct": r.get("roi_pct"),
            "exit_reason": r.get("exit_reason"),
            "exit_cause": r.get("exit_cause"),
            "mfe_r": r.get("mfe_r"),
            "mae_r": r.get("mae_r"),
            "give_back_r": r.get("give_back_r"),
            "exit_efficiency_pct": r.get("exit_efficiency_pct"),
            "adopted_role": r.get("adopted_role") or (r.get("council") or {}).get("adopted_role"),
        }
        for r in reversed(closed[-limit:])
    ]
    return {
        "filter_symbol": symbol or None,
        "total_closed_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / total) * 100.0, 2) if total else None,
        "total_net_pnl_usdt": round(total_pnl, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else None),
        "by_symbol": by_symbol,
        "recent_closed_trades": recent_slice,
    }


def _tool_get_market_factors_and_decisions(args: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(args.get("symbol") or "").strip().upper()
    include_history = bool(args.get("include_history", False))
    try:
        hist_lim = max(1, min(int(args.get("history_limit") or 5), 20))
    except (TypeError, ValueError):
        hist_lim = 5

    factors_raw = _tr()._read_data_json("factor_library_snapshot.json", {})
    decisions_raw = _tr()._read_data_json("ai_brain_decisions.json", {})

    instruments = factors_raw.get("instruments") if isinstance(factors_raw, dict) else []
    if not isinstance(instruments, list):
        instruments = []
    if symbol:
        instruments = [i for i in instruments if isinstance(i, dict) and symbol in str(i.get("instId") or "").upper()]

    decisions = decisions_raw if isinstance(decisions_raw, dict) else {}
    if symbol:
        decisions = {k: v for k, v in decisions.items() if symbol in str(k).upper()}

    out: Dict[str, Any] = {
        "factor_timestamp": factors_raw.get("time_str") if isinstance(factors_raw, dict) else None,
        "instruments": instruments,
        "latest_decisions": decisions,
    }
    if include_history:
        hist = _tr()._read_data_json("ai_brain_history.json", [])
        if isinstance(hist, list):
            out["recent_history"] = hist[:hist_lim]
    return out


def _tool_get_logs_and_audit(args: Dict[str, Any]) -> Dict[str, Any]:
    source = str(args.get("source") or "trader").strip().lower()
    source_map = {
        "trader": "ai_factor_trader.log",
        "backend": "uvicorn.log",
        "scheduler": "astra_gateway.log",
        "gateway": "astra_gateway.log",
    }
    filename = deps.resolve_backend_log_name(_tr()._logs_root()) if source == "backend" else source_map.get(source, "ai_factor_trader.log")
    try:
        lines_n = max(10, min(int(args.get("lines") or 60), 200))
    except (TypeError, ValueError):
        lines_n = 60
    level = str(args.get("level") or "").strip().upper()
    keyword = str(args.get("keyword") or "").strip().lower()
    include_audit = bool(args.get("include_audit", True))
    try:
        audit_lim = max(1, min(int(args.get("audit_limit") or 25), 100))
    except (TypeError, ValueError):
        audit_lim = 25

    log_path = _tr()._logs_root() / filename
    log_lines: List[str] = []
    if log_path.is_file():
        raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
        for ln in raw_lines:
            if level and level not in ln.upper():
                continue
            if keyword and keyword not in ln.lower():
                continue
            log_lines.append(_tr()._redact_text(ln))
        log_lines = log_lines[-lines_n:]

    res: Dict[str, Any] = {
        "source": source,
        "filename": filename,
        "exists": log_path.is_file(),
        "lines": log_lines,
    }
    if include_audit:
        res["audit_records"] = audit_recent(audit_lim)
    return res


def _tool_inspect_parity_audit(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    report = _tr()._read_data_json("parity_audit_latest.json", None)
    if not isinstance(report, dict) or not report:
        return {
            "ok": True,
            "has_report": False,
            "message": "尚未生成实盘↔回测一致性审计报告，可在策略工作台或定时任务中运行一次。",
        }
    return {
        "ok": True,
        "has_report": True,
        **report,
    }


def _tool_inspect_llm_cost_breakdown(args: Dict[str, Any]) -> Dict[str, Any]:
    hours_raw = (args or {}).get("hours")
    hours: float | None = None
    if hours_raw not in (None, "", 0, "0"):
        try:
            h_val = float(hours_raw)
            if h_val > 0:
                hours = min(24.0 * 365.0, h_val)
        except (TypeError, ValueError):
            hours = None
    try:
        from astra_gateway.publisher import DB_PATH
        from astra_gateway.store import GatewayStore

        store = GatewayStore(DB_PATH)
        return {
            "ok": True,
            "summary": store.model_stats(detailed=True),
            "cost_breakdown": store.model_stats_breakdown(hours=hours),
        }
    except Exception as exc:
        return {"ok": False, "error": f"读取模型成本遥测失败：{exc}"}


def _tool_inspect_evolution_and_shadow(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    rep = _tr()._read_data_json("self_improvement_report.json", {})
    mults = _tr()._read_data_json("asset_multipliers.json", {})
    queue = _tr()._read_data_json("evolution_proposals_queue.json", {})
    return {
        "has_report": bool(isinstance(rep, dict) and rep),
        "change_status": rep.get("change_status") if isinstance(rep, dict) else None,
        "timestamp": rep.get("timestamp") if isinstance(rep, dict) else None,
        "exit_quality": rep.get("exit_quality") if isinstance(rep, dict) else None,
        "shadow_eval": rep.get("shadow_eval") if isinstance(rep, dict) else None,
        "evidence_coverage_pct": rep.get("evidence_coverage_pct") if isinstance(rep, dict) else None,
        "asset_multipliers": (mults.get("multipliers") if isinstance(mults, dict) else {}) or {},
        "evolution_candidate": queue if isinstance(queue, dict) and queue else None,
    }


def _tool_inspect_feature_graduation(args: Dict[str, Any]) -> Dict[str, Any]:
    run_golden = bool((args or {}).get("run_golden", False))
    try:
        from astra_backend.feature_graduation import evaluate_feature_graduation

        return {"ok": True, **evaluate_feature_graduation(run_golden=run_golden)}
    except Exception as exc:
        return {"ok": False, "error": f"评估进阶能力毕业就绪度失败：{exc}"}


def _tool_inspect_opportunity_funnel(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    rep = _tr()._read_data_json("opportunity_funnel_latest.json", None)
    if not isinstance(rep, dict) or not rep:
        return {
            "ok": True,
            "has_report": False,
            "message": "尚未生成 V3 机会漏斗快照；切换到 candidate_portfolio_v3 或 quant_pure 运行一轮决策后自动产生。",
        }
    return {"ok": True, "has_report": True, **rep}


def _tool_inspect_playbook_scorecard(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    try:
        from astra_backend.playbook_registry import compute_playbook_scorecards
        from astra_backend.strategy_workbench import account_key

        acct = account_key()
        return {"ok": True, "account_scope": acct, **compute_playbook_scorecards(account_key=acct)}
    except Exception as exc:
        return {"ok": False, "error": f"读取 Playbook 记分牌失败：{exc}"}

