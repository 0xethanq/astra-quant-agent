"""Agent deep diagnostic, funnel, conflict-audit & proactive insight tools."""
from __future__ import annotations

import logging

_logger = logging.getLogger(__name__)
from typing import Any, Dict, List

from astra_backend.config import resolve_order_mode
from astra_backend.time_utils import now_business_iso, parse_instant


def _tr():
    from astra_backend.agent import tools_read as mod
    return mod


def _parse_cycles_arg(args: Dict[str, Any], default: int = 48, upper: int = 200) -> int:
    try:
        return max(1, min(int(args.get("cycles") or default), upper))
    except (TypeError, ValueError):
        return default


def _extract_history_entries() -> List[Dict[str, Any]]:
    raw = _tr()._read_data_json("ai_brain_history.json", [])
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        items = raw.get("history") or raw.get("records") or raw.get("items") or []
        if isinstance(items, list):
            return [r for r in items if isinstance(r, dict)]
    return []


def _tool_diagnose_order_funnel(args: Dict[str, Any]) -> Dict[str, Any]:
    from collections import Counter
    from datetime import datetime

    cycles = _parse_cycles_arg(args, default=48, upper=200)
    history = _extract_history_entries()[:cycles]

    action_counts: Counter[str] = Counter()
    adopted_role_counts: Counter[str] = Counter()
    advisor_quote_counts: Counter[str] = Counter()
    rejection_reasons: Counter[str] = Counter()
    gate_reason_counts: Counter[str] = Counter()
    gate_blocked_slots = 0
    omitted_count = 0
    total_slots = 0

    for cyc in history:
        top_opps = cyc.get("top_opportunities")
        decs = cyc.get("decisions")
        dec_list: List[Dict[str, Any]] = []
        if isinstance(top_opps, list) and top_opps:
            dec_list = [v for v in top_opps if isinstance(v, dict)]
        elif isinstance(decs, dict):
            dec_list = [v for v in decs.values() if isinstance(v, dict)]
        elif isinstance(decs, list):
            dec_list = [v for v in decs if isinstance(v, dict)]

        for item in dec_list:
            total_slots += 1
            act = str(item.get("action") or "WAIT").upper()
            action_counts[act] += 1
            role = str(item.get("council_adopted") or item.get("adopted_role") or "NONE")
            adopted_role_counts[role] += 1
            gate_blocked = bool(item.get("gate_blocked"))
            gate_reason = str(item.get("gate_reason") or "").strip()
            if gate_blocked:
                gate_blocked_slots += 1
                if gate_reason:
                    gate_reason_counts[gate_reason[:60]] += 1
            reason_txt = str(gate_reason or item.get("reasoning") or item.get("summary_reason") or item.get("reason") or "")
            if item.get("decision_source") == "omitted" or "全市场矩阵综合评估中" in reason_txt:
                omitted_count += 1
            elif act == "WAIT" and reason_txt:
                rejection_reasons[reason_txt[:60]] += 1

        ct = cyc.get("council_transcript") if isinstance(cyc.get("council_transcript"), dict) else {}
        cm = ct.get("consensus_metrics") if isinstance(ct.get("consensus_metrics"), dict) else {}
        by_sym = cm.get("by_symbol") if isinstance(cm.get("by_symbol"), dict) else {}
        for sym_data in by_sym.values():
            if not isinstance(sym_data, dict):
                continue
            for detail in sym_data.get("seat_details") or []:
                if isinstance(detail, dict):
                    advisor_quote_counts[str(detail.get("action") or "WAIT").upper()] += 1
        for seat in (ct.get("seats") or []) if isinstance(ct.get("seats"), list) else []:
            if isinstance(seat, dict) and seat.get("action"):
                advisor_quote_counts[str(seat.get("action") or "WAIT").upper()] += 1

    ledger = _tr()._read_data_json("trading_ledger.json", [])
    rows = ledger if isinstance(ledger, list) else (ledger.get("trades") or ledger.get("records") or [] if isinstance(ledger, dict) else [])
    closed_rows = [r for r in rows if isinstance(r, dict) and str(r.get("status") or "").lower() == "closed"]
    latest_trade_ts = ""
    hours_since_last_trade = None
    if closed_rows:
        last = closed_rows[-1]
        latest_trade_ts = str(last.get("close_time") or last.get("exit_time") or last.get("closed_at") or last.get("entry_time") or last.get("timestamp") or "")
        if latest_trade_ts:
            dt = parse_instant(latest_trade_ts)
            if dt is not None:
                from datetime import datetime, timezone
                hours_since_last_trade = round(max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0), 2)

    intents_raw = _tr()._read_data_json("open_order_intents.json", [])
    intents = intents_raw if isinstance(intents_raw, list) else []

    log_path = _tr()._logs_root() / "ai_factor_trader.log"
    cancel_samples: List[str] = []
    gate_blocks = {"ttl_cancel": 0, "drift_cancel": 0, "rr_block": 0, "conf_block": 0, "other_reject": 0}
    if log_path.is_file():
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-600:]
        for ln in lines:
            low = ln.lower()
            if any(k in low for k in ("ttl", "过期", "超期")) and any(k in low for k in ("cancel", "撤")):
                gate_blocks["ttl_cancel"] += 1
                cancel_samples.append(_tr()._redact_text(ln))
            elif any(k in low for k in ("drift", "偏离")) and any(k in low for k in ("cancel", "撤")):
                gate_blocks["drift_cancel"] += 1
                cancel_samples.append(_tr()._redact_text(ln))
            elif "r:r" in low or "盈亏比" in low:
                gate_blocks["rr_block"] += 1
                if any(k in low for k in ("拒绝", "拦截", "reject", "skip")):
                    cancel_samples.append(_tr()._redact_text(ln))
            elif ("置信度" in low or "confidence" in low) and any(k in low for k in ("拒绝", "拦截", "低于", "skip")):
                gate_blocks["conf_block"] += 1
                cancel_samples.append(_tr()._redact_text(ln))
            elif any(k in low for k in ("cancel", "撤单", "风控拦截", "下单失败")):
                gate_blocks["other_reject"] += 1
                cancel_samples.append(_tr()._redact_text(ln))

    omitted_rate = round((omitted_count / total_slots) * 100.0, 2) if total_slots > 0 else 0.0
    return {
        "cycles_analyzed": len(history),
        "total_decision_slots": total_slots,
        "action_counts": dict(action_counts),
        "adopted_role_counts": dict(adopted_role_counts),
        "advisor_quote_counts": dict(advisor_quote_counts),
        "omitted_decisions_count": omitted_count,
        "omitted_rate_pct": omitted_rate,
        "top_wait_reasons": [{"reason": k, "count": v} for k, v in rejection_reasons.most_common(6)],
        "closed_trades_total": len(closed_rows),
        "latest_trade_time": latest_trade_ts,
        "hours_since_last_trade": hours_since_last_trade,
        "open_intents_count": len(intents),
        "gate_blocked_slots": gate_blocked_slots,
        "gate_reason_counts": [{"reason": k, "count": v} for k, v in gate_reason_counts.most_common(6)],
        "gate_and_cancel_counts": gate_blocks,
        "recent_cancel_or_block_logs": cancel_samples[-12:],
    }


def _tool_audit_strategy_conflicts(_args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from astra_backend.council.roster import seat_model_health
    from astra_backend.council_manager import load_council_config
    from scripts.prompt_library import active_profile

    r_values = risk_config.current_values()
    order_mode = resolve_order_mode()
    risk_audit = risk_config.audit_risk_consistency(r_values, order_mode=order_mode)
    conflicts: List[Dict[str, Any]] = [
        {
            "category": "risk",
            "code": item["code"],
            "severity": item["severity"],
            "title": item["title"],
            "detail": item["detail"],
            "recommendation": item["recommendation"],
        }
        for item in (risk_audit.get("issues") or [])
    ]

    ttl = float(r_values.get("ASTRA_LIMIT_ORDER_TTL_MINUTES", 90))
    drift = float(r_values.get("ASTRA_LIMIT_ORDER_DRIFT_ATR", 1.2))
    if order_mode == "limit" and (ttl <= 60 or drift <= 0.8):
        conflicts.append({
            "category": "execution",
            "code": "PURE_LIMIT_HIGH_CANCEL_RISK",
            "severity": "warning",
            "title": "纯限价模式与严格超时阈值易导致踏空撤单",
            "detail": f"当前订单模式为 limit 且 TTL={ttl:g}m / 漂移阈值={drift:g}x ATR，顺势启动时挂单难以成交。",
            "recommendation": "建议切换为 smart（智能自适应）订单模式，近盘抓机遇、深回踩挂限价。",
        })

    try:
        prof = active_profile()
        sys_txt = str(prof.get("trading_system") or "")
        min_conf = float(r_values.get("ASTRA_MIN_ENTRY_CONFIDENCE", 72.0))
        if min_conf < 72.0 and "confidence < 72" in sys_txt:
            conflicts.append({
                "category": "prompt",
                "code": "PROMPT_CONFIDENCE_STALE",
                "severity": "warning",
                "title": "提示词内残留硬编码 72% 置信度门槛",
                "detail": f"当前风控开仓门禁已设为核心 {min_conf:g}%，但提示词正文仍要求 confidence < 72 直接 WAIT。",
                "recommendation": "同步激活提示词方案以引用【本周期风险预算】动态门禁。",
            })
        if "不接受 BEAR_EXHAUSTING" in sys_txt or "BULL_EXHAUSTING ＋ alpha ≤ 0 ⇒ WAIT" in sys_txt:
            conflicts.append({
                "category": "prompt",
                "code": "PROMPT_BAN_A_OVERCONSTRAINED",
                "severity": "info",
                "title": "提示词包含较严格的动能衰竭一刀切禁令",
                "detail": "当行情处于趋势中继小幅减速回踩（EXHAUSTING）时，旧版禁令 A 与做空规则会全量拦截潜在回踩/反弹结构单。",
                "recommendation": "若目标为高频活跃风格，可升级为结构位豁免版提示词模块。",
            })
    except Exception as exc:
        _logger.debug("Prompt ban audit skipped: %s", exc)

    try:
        c_cfg = load_council_config()
        if c_cfg.get("enabled", False):
            roles = c_cfg.get("roles") or {}
            health_rows = seat_model_health(roles)
            unbound = [r["role_id"] for r in health_rows if r.get("enabled", True) and not r.get("registered", True)]
            if unbound:
                conflicts.append({
                    "category": "council",
                    "code": "COUNCIL_UNREGISTERED_MODEL",
                    "severity": "warning",
                    "title": "投委会部分启用席位未绑定有效模型",
                    "detail": f"席位 {', '.join(unbound)} 当前绑定模型未在 LLM 管理中登记，运行时将被主脑代答或降质。",
                    "recommendation": "为对应席位分配已验证模型或暂禁非必要席位。",
                })
            if str(c_cfg.get("consensus_mode") or "standard") != "standard" and float(c_cfg.get("timeout_seconds") or 240) < 120:
                conflicts.append({
                    "category": "council",
                    "code": "COUNCIL_TIMEOUT_TIGHT",
                    "severity": "warning",
                    "title": "多轮投委会超时预算过紧",
                    "detail": "开启交叉质询/红蓝对抗模式下，总超时 < 120s 易导致 CIO 裁决阶段超时降级。",
                    "recommendation": "建议将 timeout_seconds 提升至 ≥ 240s 或切回 standard 单轮合议。",
                })
    except Exception as exc:
        _logger.debug("Council config audit skipped: %s", exc)

    critical = sum(1 for c in conflicts if c["severity"] == "critical")
    warnings = sum(1 for c in conflicts if c["severity"] == "warning")
    return {
        "ok": critical == 0,
        "status": "critical" if critical else ("warning" if warnings else "healthy"),
        "critical_count": critical,
        "warning_count": warnings,
        "order_mode": order_mode,
        "risk_audit": risk_audit,
        "conflicts": conflicts,
    }


def _tool_inspect_council_debates(args: Dict[str, Any]) -> Dict[str, Any]:
    cycles = _parse_cycles_arg(args, default=12, upper=50)
    history = _extract_history_entries()[:cycles]
    rounds: List[Dict[str, Any]] = []
    for cyc in history:
        ct = cyc.get("council_transcript") if isinstance(cyc.get("council_transcript"), dict) else {}
        cstatus = cyc.get("council_status") if isinstance(cyc.get("council_status"), dict) else {}
        if not ct and not cstatus:
            continue
        arb = ct.get("arbitrator") if isinstance(ct.get("arbitrator"), dict) else {}
        advisors = ct.get("advisors") if isinstance(ct.get("advisors"), dict) else {}
        advisor_brief = []
        for rk, rv in advisors.items():
            if isinstance(rv, dict):
                advisor_brief.append({
                    "role_id": rk,
                    "role_name": rv.get("role_name") or rk,
                    "status": rv.get("status"),
                    "model_used": rv.get("model_used"),
                    "latency_ms": rv.get("latency_ms"),
                    "weight": rv.get("weight"),
                })
        seats = ct.get("seats") if isinstance(ct.get("seats"), list) else (cstatus.get("seats") if isinstance(cstatus.get("seats"), list) else [])
        for seat in seats:
            if isinstance(seat, dict):
                advisor_brief.append({
                    "role_id": seat.get("role_id") or seat.get("seat") or seat.get("role"),
                    "role_name": seat.get("role_name") or seat.get("role_id") or seat.get("role"),
                    "status": seat.get("status"),
                    "model_used": seat.get("model_used") or seat.get("model"),
                    "latency_ms": seat.get("latency_ms"),
                    "weight": seat.get("weight"),
                })
        cm = ct.get("consensus_metrics") if isinstance(ct.get("consensus_metrics"), dict) else {}
        adopted_summary: Dict[str, Any] = {}
        top_opps = cyc.get("top_opportunities")
        if isinstance(top_opps, list) and top_opps:
            for d in top_opps:
                if isinstance(d, dict):
                    sym = str(d.get("inst") or d.get("instId") or d.get("symbol") or "").strip()
                    if sym:
                        adopted_summary[sym] = {
                            "action": d.get("action"),
                            "adopted_role": d.get("council_adopted") or d.get("adopted_role"),
                            "confidence": d.get("confidence"),
                        }
        decs = cyc.get("decisions") if isinstance(cyc.get("decisions"), dict) else {}
        if not adopted_summary and isinstance(decs, dict):
            for sym, d in decs.items():
                if isinstance(d, dict):
                    adopted_summary[sym] = {
                        "action": d.get("action"),
                        "adopted_role": d.get("adopted_role") or d.get("council_adopted"),
                        "confidence": d.get("confidence"),
                    }
        rounds.append({
            "timestamp": cyc.get("time") or cyc.get("timestamp") or cyc.get("time_str") or "",
            "consensus_mode": ct.get("consensus_mode") or cstatus.get("consensus_mode"),
            "total_duration_ms": ct.get("total_duration_ms") or cstatus.get("total_duration_ms"),
            "arbitrator_model": arb.get("model_used") or cstatus.get("arbitrator_model"),
            "arbitrator_latency_ms": arb.get("latency_ms"),
            "advisors": advisor_brief,
            "council_status": cstatus or None,
            "strong_consensus_symbols": cm.get("strong_consensus_symbols") or [],
            "disputed_symbols": cm.get("disputed_symbols") or [],
            "decisions_summary": adopted_summary,
        })
    return {
        "cycles_scanned": len(history),
        "council_rounds": rounds,
    }


def _tool_inspect_order_execution_and_cancels(args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        lines_n = max(10, min(int(args.get("lines") or 50), 120))
    except (TypeError, ValueError):
        lines_n = 50
    intents = _tr()._read_data_json("open_order_intents.json", [])
    trackers = _tr()._read_data_json("position_trackers.json", {})
    pending_orders: List[Dict[str, Any]] = []
    try:
        import astra_backend.dashboard_cache as dash_cache
        cache = getattr(dash_cache, "CACHE_DATA", None)
        if isinstance(cache, dict) and isinstance(cache.get("pending_orders"), list):
            pending_orders = list(cache["pending_orders"])
    except Exception as exc:
        _logger.debug("Dashboard cache pending_orders unavailable: %s", exc)

    log_path = _tr()._logs_root() / "ai_factor_trader.log"
    events: List[str] = []
    if log_path.is_file():
        raw = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
        for ln in raw:
            low = ln.lower()
            if any(k in low for k in ("order", "下单", "挂单", "撤单", "cancel", "市价", "智能", "limit", "oco", "拦截")):
                events.append(_tr()._redact_text(ln))

    return {
        "order_mode": resolve_order_mode(),
        "open_order_intents": intents if isinstance(intents, list) else [],
        "active_trackers": trackers if isinstance(trackers, dict) else {},
        "pending_orders_live": pending_orders,
        "execution_log_events": events[-lines_n:],
    }


def build_proactive_insights() -> Dict[str, Any]:
    """生成后台指挥台主动诊断洞见卡与策略健康分。"""
    from datetime import datetime, timezone

    conflicts_res = _tool_audit_strategy_conflicts({})
    funnel_res = _tool_diagnose_order_funnel({"cycles": 48})
    summary = _tr().build_state_summary()

    insights: List[Dict[str, Any]] = []
    for idx, c in enumerate(conflicts_res.get("conflicts") or []):
        cat = c.get("category") or "risk"
        prompt = "请帮我检查当前风控与策略冲突并给出最稳妥的修复方案" if cat == "risk" else (
            "请检查当前委托订单模式与提示词/投委会配置冲突并生成调整提案"
        )
        insights.append({
            "id": f"conflict_{c.get('code', idx)}",
            "severity": c.get("severity") or "warning",
            "category": cat,
            "title": c.get("title") or "策略参数冲突",
            "detail": f"{c.get('detail', '')} 建议：{c.get('recommendation', '')}".strip(),
            "metric": f"{conflicts_res.get('order_mode', 'limit')} · {summary.get('risk', {}).get('active_suite_id', 'custom')}",
            "suggested_prompt": prompt,
        })

    total_slots = int(funnel_res.get("total_decision_slots") or 0)
    action_counts = funnel_res.get("action_counts") or {}
    opened_signals = int(action_counts.get("BUY_LONG") or 0) + int(action_counts.get("SELL_SHORT") or 0)
    omitted_pct = float(funnel_res.get("omitted_rate_pct") or 0.0)

    if omitted_pct >= 10.0 and total_slots > 0:
        insights.append({
            "id": "funnel_omitted_degradation",
            "severity": "warning",
            "category": "council",
            "title": f"决策遗漏降级偏高（{omitted_pct:g}%）",
            "detail": f"最近 {funnel_res.get('cycles_analyzed', 0)} 个周期中 {funnel_res.get('omitted_decisions_count', 0)} 个标的槽位被降级为占位 WAIT，建议检查 CIO 输出与超时预算。",
            "metric": f"{omitted_pct:g}% omitted",
            "suggested_prompt": "请调用 inspect_council_debates 与 diagnose_order_funnel 排查为何 CIO 漏答部分标的",
        })

    if total_slots >= 12 and opened_signals == 0:
        hrs = funnel_res.get("hours_since_last_trade")
        hrs_txt = f"距上一笔已平仓交易约 {hrs} 小时，" if hrs is not None else ""
        insights.append({
            "id": "funnel_zero_entry_drought",
            "severity": "warning",
            "category": "funnel",
            "title": "近期决策漏斗零开仓信号",
            "detail": f"{hrs_txt}最近 {funnel_res.get('cycles_analyzed', 0)} 轮共 {total_slots} 个决策槽位全部输出 WAIT。",
            "metric": f"0/{total_slots} entries",
            "suggested_prompt": "系统近期很难开单，请检查入场漏斗、撤单与成本原因，再用当前分档预览评估是否可增加试探档机会",
        })

    from astra_backend.math_utils import safe_float
    from scripts.trader.holding_health import holding_health

    account_view = _tr()._tool_get_live_account_and_positions({})
    tracker_rows = _tr()._read_data_json("position_trackers.json", {})
    stalled: list[str] = []
    now = datetime.now(timezone.utc).timestamp()
    if isinstance(tracker_rows, dict):
        for position in account_view.get("positions") or []:
            inst_id = position.get("instId") or position.get("inst_id")
            side = position.get("posSide") or position.get("pos_side") or position.get("side")
            tracker = tracker_rows.get(f"{inst_id}_{side}")
            if not isinstance(tracker, dict) or side not in {"long", "short"}:
                continue
            health = holding_health(
                tracker, mark=safe_float(position.get("mark_price") or position.get("markPx")),
                is_long=side == "long", now=now,
            )
            if health["position_stagnation"]:
                stalled.append(f"{inst_id} {side} · {health['hold_hours']:.1f}/{health['max_hold_hours']:g}h")
    if stalled:
        insights.append({
            "id": "holding_stagnation", "severity": "warning", "category": "risk",
            "title": f"{len(stalled)} 笔持仓已进入无进展警戒期",
            "detail": "；".join(stalled),
            "metric": str(len(stalled)),
            "suggested_prompt": "请复盘滞涨持仓的初始风险、已持仓时长和价格推进，评估当前分档超时与半程收紧参数。",
        })

    recent = _tr()._tool_get_trade_performance_and_ledger({"limit": 15}).get("recent_closed_trades") or []
    if len(recent) >= 10:
        hard_stops = sum(row.get("exit_cause") == "hard_stop" for row in recent)
        givebacks = [safe_float(row["give_back_r"]) for row in recent if row.get("give_back_r") is not None]
        avg_giveback = sum(givebacks) / len(givebacks) if givebacks else None
        if hard_stops / len(recent) > 0.55 or (len(givebacks) >= 5 and avg_giveback >= 0.65):
            detail = f"最近 {len(recent)} 笔已平仓交易中，已归因为硬止损 {hard_stops} 笔。"
            if avg_giveback is not None:
                detail += f"有回吐数据的 {len(givebacks)} 笔平均回吐 {avg_giveback:.2f}R。"
            insights.append({
                "id": "holding_exit_review", "severity": "warning", "category": "risk",
                "title": "近期硬止损或盈利回吐偏高", "detail": detail,
                "metric": f"{hard_stops}/{len(recent)}",
                "suggested_prompt": "请根据近 15 笔平仓数据区分硬止损与回吐，评估半程衰减及试探档风险，给出可预览的调参提案。",
            })

    if summary.get("trading_paused"):
        insights.append({
            "id": "trading_paused_active",
            "severity": "info",
            "category": "health",
            "title": "全局「暂停新开仓」开关已开启",
            "detail": "交易引擎当前处于仅护盘态（manage_only）：现有持仓的止损/止盈与分批止盈照常保护，但暂停开立新仓。",
            "metric": "PAUSED",
            "suggested_prompt": "当前系统开启了暂停新开仓，请帮我检查持仓情况并评估是否适合恢复开仓",
        })

    if summary.get("data_health", {}).get("overall") != "LIVE":
        insights.append({
            "id": "data_health_stale",
            "severity": "info",
            "category": "health",
            "title": "部分本地缓存或行情快照非最新",
            "detail": "后台缓存或因子文件时间戳偏旧，确认交易守护进程与调度器正常运转。",
            "metric": str(summary.get("data_health", {}).get("overall") or "STALE"),
            "suggested_prompt": "请检查系统运行健康与最新 trader/gateway 日志",
        })

    # Proactive operational signals from Risk Incidents, Health Center execution drag, and recurring Patrol issues.
    try:
        from astra_backend.risk_incidents import review as review_risk_incidents

        open_rev = review_risk_incidents(status="open", limit=5)
        open_items = open_rev.get("items") or []
        if open_items:
            top = open_items[0]
            peak = str(top.get("peak") or "moderate")
            insights.append({
                "id": "open_risk_incident",
                "severity": "critical" if peak in {"severe", "emergency"} else "warning",
                "category": "risk",
                "title": f"存在 {len(open_items)} 起未恢复风控事件（最高 {peak}）",
                "detail": f"当前主因 {top.get('last_reason') or top.get('initial_reason')}，已持续 {top.get('cycles', 0)} 个周期、拦截 {top.get('blocked_count', 0)} 次开仓/加仓意图。",
                "metric": f"{len(open_items)} open",
                "suggested_prompt": "请调用 inspect_risk_incidents 和 inspect_system_health 复盘当前未恢复风控事件的触发原因、拦截明细和恢复核验条件。",
            })
    except Exception as exc:
        logging.getLogger(__name__).debug("Proactive insights skipped risk_incidents: %s", type(exc).__name__)

    try:
        from scripts.copilot_patrol import load_latest_patrol

        latest_patrol = load_latest_patrol()
        tracker = (latest_patrol or {}).get("issue_tracker") if isinstance(latest_patrol, dict) else None
        if isinstance(tracker, dict) and int(tracker.get("recurring_count") or 0) > 0:
            rec_count = int(tracker["recurring_count"])
            max_streak = int(tracker.get("consecutive_max") or 2)
            insights.append({
                "id": "patrol_recurring_issues",
                "severity": "warning",
                "category": "health",
                "title": f"巡检发现 {rec_count} 项连续复发问题",
                "detail": f"最长已连续出现 {max_streak} 轮巡检，建议优先排查根因而非单次临时处置。",
                "metric": f"{rec_count} × {max_streak}",
                "suggested_prompt": "请调用 inspect_patrol_and_alerts 查看连续复发的巡检问题、原始证据与影响范围，并给出可验证的根因治理建议。",
            })
    except Exception as exc:
        logging.getLogger(__name__).debug("Proactive insights skipped patrol recurrence: %s", type(exc).__name__)

    crit_n = sum(1 for i in insights if i["severity"] == "critical")
    warn_n = sum(1 for i in insights if i["severity"] == "warning")
    health_score = max(0, min(100, 100 - min(60, crit_n * 25) - min(35, warn_n * 10)))
    bj_now = now_business_iso()
    return {
        "health_score": health_score,
        "critical_count": crit_n,
        "warning_count": warn_n,
        "insights": insights,
        "funnel_snapshot": {
            "cycles_analyzed": funnel_res.get("cycles_analyzed", 0),
            "opened_signals": opened_signals,
            "total_slots": total_slots,
            "omitted_rate_pct": omitted_pct,
            "hours_since_last_trade": funnel_res.get("hours_since_last_trade"),
        },
        "generated_at": bj_now,
    }


def build_inspector_payload() -> Dict[str, Any]:
    """返回右侧 5-Tab 策略透视面板所需的全量只读结构化数据。"""
    overview = _tr().build_state_summary()
    risk_data = _tr()._tool_get_risk_config({})
    risk_data["order_mode"] = overview.get("risk", {}).get("order_mode", "limit")
    risk_data["risk_audit"] = overview.get("risk", {}).get("risk_audit", {})

    prompt_raw = _tr()._tool_get_prompt_library({"include_content": True})
    compact_pipes: Dict[str, List[Dict[str, Any]]] = {}
    for pk, mods in (prompt_raw.get("pipelines") or {}).items():
        compact_pipes[pk] = [
            {
                "id": m.get("id"),
                "title": m.get("title"),
                "enabled": m.get("enabled", True),
                "locked": m.get("locked", False),
                "char_count": m.get("char_count", 0),
                "preview": str(m.get("content") or "")[:240],
            }
            for m in (mods or [])
            if isinstance(m, dict)
        ]
    prompt_data = {
        "active_profile_id": prompt_raw.get("active_profile_id"),
        "inspected_profile_id": prompt_raw.get("inspected_profile_id"),
        "inspected_profile_name": prompt_raw.get("inspected_profile_name"),
        "profiles": prompt_raw.get("profiles") or [],
        "pipelines": compact_pipes,
    }

    council_data = _tr()._tool_get_council_config({})
    snapshots_data = _tr()._tool_list_policy_snapshots({"limit": 12})
    return {
        "overview": overview,
        "risk": risk_data,
        "prompt": prompt_data,
        "council": council_data,
        "snapshots": snapshots_data,
        "workbench": _tr()._workbench_overview_for_agent(),
    }
