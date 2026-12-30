"""Strictly read-only proactive diagnostics and recurring-issue tracker for Agent patrol.

Never imports proposal builders, order clients, or state mutation helpers.
Aggregates evidence from Health Center, Risk Incidents, and Trade Archive.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

_HEALTH_LINKS = {
    "market": "/admin/logs/errors",
    "account": "/admin/account",
    "ai": "/admin/llm",
    "execution": "/admin/logs/trades",
    "risk": "/admin/system/incidents",
    "protection": "/admin/account/emergency",
    "system": "/admin/logs/errors",
    "cost": "/admin/llm",
}

_HEALTH_GUIDANCE: dict[str, tuple[str, str, str]] = {
    "protection:check_stops": (
        "已有持仓缺少已核验止损或巡检报错，新增开仓/加仓可能被拦截",
        "立即核对交易所持仓与条件止损单，确认保护巡检服务正常",
        "在系统健康中心确认持仓保护恢复为 healthy 且巡检缺口与错误均为 0",
    ),
    "protection:watchdog_stale": (
        "超过 5 分钟未收到保护巡检心跳，无法确认云端止损是否完整",
        "检查保护巡检进程日志与网关调度器状态，并人工核对交易所止损单",
        "确认保护巡检年龄回到 300 秒以内且无未覆盖持仓",
    ),
    "execution:uncertain": (
        "存在状态不明的委托，可能引起重复下单或仓位偏差",
        "先在交易所核对对应委托成交结果，待对账确认后再恢复自动开仓",
        "在交易档案与健康中心确认待确认订单数归零",
    ),
    "execution:high_slippage": (
        "近 24 小时平均成交滑点偏高，持续侵蚀策略净收益",
        "复盘高滑点标的的挂单类型、盘口深度与自动追价参数，必要时收紧滑点容忍或标的池",
        "观察后续 24 小时交易档案平均滑点降至 25 bps 以下",
    ),
    "execution:rejected": (
        "近 24 小时存在交易所拒单，导致有效入场或平仓机会流失",
        "检查拒单原因（保证金、最小下单量、精度或仓位限制）并在交易档案核对关联委托",
        "确认后续周期不再出现同类拒单",
    ),
    "market:market_gap": (
        "行情取数出现断档或快照超时，交易周期会主动拦截新增风险",
        "检查行情采集服务、网络连通性与交易所接口限频日志",
        "在健康中心确认行情快照年龄小于 45 分钟且所有源近期成功返回",
    ),
    "market:market_slow": (
        "行情取数 P95 延迟超 3 秒，已触发轻度风控并将新增保证金额度减半",
        "排查本机到交易所的网络抖动或行情采集负载",
        "确认行情最高 P95 延迟回落至 3000 ms 以内且额度恢复 100%",
    ),
    "risk:cycle_missing": (
        "超过 45 分钟未产生有效交易周期记录，可能存在漏周期或进程卡顿",
        "检查交易主进程与调度器日志，确认主循环按计划完成扫描",
        "确认健康中心距最近周期回到正常调度间隔内",
    ),
    "risk:breaker": (
        "全局熔断已激活，新开仓与加仓已全部停止",
        "进入风控事件中心复盘熔断触发原因与市场波动，确认满足解除条件后再恢复",
        "在风控事件中心看到确认恢复事件且健康中心风控恢复正常",
    ),
    "risk:breaker_error": (
        "熔断状态文件损坏或不可读，系统按 fail-closed 停止新增风险",
        "检查数据目录熔断状态文件权限与完整性，必要时按恢复手册重建",
        "确认健康中心熔断状态可读且无报错",
    ),
    "system:heartbeat_stale": (
        "网关心跳超时，定时巡检、通知投递与后台守护任务可能停摆",
        "检查网关守护进程状态与最近错误日志，必要时重启服务",
        "确认网关心跳年龄恢复至 90 秒以内",
    ),
    "system:disk_low": (
        "数据盘剩余空间不足 1 GiB，可能导致追踪库与日志写入失败",
        "清理过期日志或历史备份归档并检查磁盘占用增长来源",
        "确认健康中心可用磁盘空间恢复至 1 GiB 以上",
    ),
    "system:backlog": (
        "通知投递队列积压，关键风控与保护告警可能延迟到达",
        "检查通知渠道凭据、Webhook 连通性与失败投递记录",
        "确认待处理与失败通知数回落至 20 条以内",
    ),
    "ai:model_errors": (
        "大模型调用失败率偏高，可能导致决策周期降级或遗漏机会",
        "核对主模型与备用模型配额、超时配置及错误日志",
        "观察近 24 小时模型调用成功率恢复正常阈值以上",
    ),
    "cost:cost_high": (
        "近 24 小时模型估算费用已达到预警阈值",
        "检查调用频率、提示词长度与缓存命中率，必要时调整调度周期或模型路由",
        "确认 24 小时估算费用回落至预算阈值以内",
    ),
}

_DEFAULT_GUIDANCE = (
    "对应子系统运行偏离健康基线，可能影响交易决策、执行或监控可信度",
    "前往对应运维看板核查原始指标与最近错误日志，再决定是否提交配置提案",
    "在系统健康中心确认该检查项恢复为 healthy 状态",
)


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
        return val if val.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _format_metrics(metrics: dict[str, Any]) -> str:
    parts = [f"{k}={v}" for k, v in metrics.items() if v is not None]
    return ", ".join(parts[:6]) if parts else "无附加指标"


def _health_findings(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for check in snapshot.get("checks") or []:
        if not isinstance(check, dict):
            continue
        state = str(check.get("state") or "unknown")
        area = str(check.get("area") or "system")
        reason = str(check.get("reason") or "missing")
        metrics = check.get("metrics") if isinstance(check.get("metrics"), dict) else {}
        if state == "healthy":
            continue
        # Harmless idle/no-data states on fresh accounts stay informational only.
        if state == "unknown" and reason in {"no_calls", "missing", "no_account", "no_price"}:
            continue
        if area == "risk" and reason in {"paused", "session_restricted"}:
            continue
        sev = "critical" if state == "critical" else ("warning" if state in {"blocked", "degraded", "unknown"} else "info")
        penalty = 22 if sev == "critical" else (12 if state == "blocked" else 8)
        key = f"{area}:{reason}"
        impact, rec, verify = _HEALTH_GUIDANCE.get(key, _DEFAULT_GUIDANCE)
        findings.append({
            "issue_key": f"health:{key}",
            "severity": sev,
            "category": "health_center",
            "title": f"健康检查异常：{area} ({reason})",
            "detail": f"状态={state} · {_format_metrics(metrics)}",
            "evidence": f"health_center[{area}] state={state}, reason={reason}, {_format_metrics(metrics)}",
            "impact": impact,
            "recommendation": rec,
            "verification": verify,
            "action_path": _HEALTH_LINKS.get(area, "/admin/system/health"),
            "penalty": penalty,
        })
    return findings


def _incident_findings(review_data: dict[str, Any], *, now_ms: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    items = [x for x in (review_data.get("items") or []) if isinstance(x, dict)]
    cutoff_24h = now_ms - 86_400_000
    open_items = [x for x in items if x.get("recovered_ms") is None]
    recent_24h = [x for x in items if int(x.get("last_ms") or 0) >= cutoff_24h]
    blocked_24h = sum(int(x.get("blocked_count") or 0) for x in recent_24h)
    summary = {
        "open_count": len(open_items),
        "incidents_24h": len(recent_24h),
        "blocked_intents_24h": blocked_24h,
        "stale": bool(review_data.get("stale")),
    }
    findings: list[dict[str, Any]] = []
    if open_items:
        top = open_items[0]
        peak = str(top.get("peak") or "moderate")
        sev = "critical" if peak in {"severe", "emergency"} else "warning"
        findings.append({
            "issue_key": f"incident:open:{top.get('last_reason') or top.get('initial_reason') or 'active'}",
            "severity": sev,
            "category": "risk_incidents",
            "title": f"存在 {len(open_items)} 起未恢复风控事件（最高 {peak}）",
            "detail": (
                f"当前主因={top.get('last_reason') or top.get('initial_reason')}，"
                f"已持续 {top.get('cycles', 0)} 个周期，累计拦截开仓/加仓意图 {top.get('blocked_count', 0)} 次"
            ),
            "evidence": (
                f"open_incidents={len(open_items)}, peak={peak}, reason={top.get('last_reason')}, "
                f"cycles={top.get('cycles')}, blocked={top.get('blocked_count')}"
            ),
            "impact": "受限期间新开仓与加仓会降额或被拦截，已有持仓保护与平仓不受影响",
            "recommendation": "进入风控事件中心逐周期核对触发原因与被拦截标的，解除根因后等待下轮自动核验恢复",
            "verification": "在风控事件中心看到对应事件出现「确认恢复」记录且未恢复事件数为 0",
            "action_path": "/admin/system/incidents",
            "penalty": 18 if sev == "critical" else 10,
        })
    elif len(recent_24h) >= 3 or blocked_24h >= 5:
        findings.append({
            "issue_key": "incident:frequent_24h",
            "severity": "warning",
            "category": "risk_incidents",
            "title": f"近 24 小时风控事件频发（{len(recent_24h)} 起 / 拦截 {blocked_24h} 次）",
            "detail": "虽已恢复，但短时间内多次触发降级或限制，说明上游数据源、盘口或保护链路存在间歇抖动",
            "evidence": f"incidents_24h={len(recent_24h)}, blocked_intents_24h={blocked_24h}",
            "impact": "间歇性风控受限会导致有效交易机会流失并增加执行不确定性",
            "recommendation": "对比近 24 小时各次事故的首次触发原因与持续时长，优先治理出现频次最高的上游故障源",
            "verification": "后续 24 小时风控事件数回落至 1 起以内",
            "action_path": "/admin/system/incidents",
            "penalty": 8,
        })
    return findings, summary


def _archive_findings(archive_data: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    quality = archive_data.get("quality") if isinstance(archive_data.get("quality"), dict) else {}
    orders = quality.get("orders") if isinstance(quality.get("orders"), dict) else {}
    slip = quality.get("slippage") if isinstance(quality.get("slippage"), dict) else {}
    wait = quality.get("fill_wait") if isinstance(quality.get("fill_wait"), dict) else {}
    costs = quality.get("costs") if isinstance(quality.get("costs"), dict) else {}
    non_filled = archive_data.get("non_filled") if isinstance(archive_data.get("non_filled"), list) else []

    blocked_nf = [x for x in non_filled if isinstance(x, dict) and x.get("outcome") in {"blocked", "rejected"}]
    summary = {
        "orders_24h": int(orders.get("total") or 0),
        "filled_24h": int(orders.get("filled") or 0),
        "fill_rate_pct": orders.get("fill_rate_pct"),
        "avg_slippage_bps": slip.get("avg_bps"),
        "avg_fill_wait_ms": wait.get("avg_ms"),
        "total_fee_usd": costs.get("total_fee_usd"),
        "funding_fee_usd": costs.get("funding_fee_usd"),
        "cost_drag_usd": costs.get("cost_drag_usd"),
        "cost_to_gross_pct": costs.get("cost_to_gross_pct"),
        "non_filled_blocked_24h": len(blocked_nf),
    }

    findings: list[dict[str, Any]] = []
    total_orders = int(orders.get("total") or 0)
    fill_rate = _dec(orders.get("fill_rate_pct"))
    if total_orders >= 6 and fill_rate is not None and fill_rate < Decimal("50"):
        findings.append({
            "issue_key": "execution:low_fill_rate_24h",
            "severity": "warning",
            "category": "execution_quality",
            "title": f"近 24 小时委托成交率偏低（{fill_rate}%）",
            "detail": f"共 {total_orders} 笔委托，仅 {orders.get('filled', 0)} 笔全部成交，撤单 {orders.get('canceled', 0)} 笔、拒单 {orders.get('rejected', 0)} 笔",
            "evidence": f"orders_24h={total_orders}, filled={orders.get('filled', 0)}, fill_rate_pct={fill_rate}%",
            "impact": "限价单难以成交会导致强趋势机会踏空，同时易在逆向波动时成交",
            "recommendation": "进入交易档案按标的对比成交率与等待时长，评估限价偏移、TTL 或委托模式",
            "verification": "后续 24 小时成交率提升至 50% 以上",
            "action_path": "/admin/logs/trades",
            "penalty": 10,
        })

    wait_samples = int(wait.get("samples") or 0)
    avg_wait_ms = wait.get("avg_ms")
    if wait_samples >= 3 and isinstance(avg_wait_ms, int) and avg_wait_ms >= 60_000:
        findings.append({
            "issue_key": "execution:slow_fill_wait_24h",
            "severity": "warning",
            "category": "execution_quality",
            "title": f"近 24 小时平均成交等待偏长（{avg_wait_ms / 1000:.1f}s）",
            "detail": f"基于 {wait_samples} 笔含真实成交时间戳的委托，P95 等待 {int(wait.get('p95_ms') or avg_wait_ms) / 1000:.1f}s",
            "evidence": f"fill_wait_samples={wait_samples}, avg_ms={avg_wait_ms}, p95_ms={wait.get('p95_ms')}",
            "impact": "成交等待过长会放大信号衰减与盘口漂移风险",
            "recommendation": "检查挂单距离与智能追价参数，关注高等待标的的流动性深度",
            "verification": "后续 24 小时平均成交等待降至 60 秒以内",
            "action_path": "/admin/logs/trades",
            "penalty": 8,
        })

    closed_n = int(costs.get("closed_positions") or 0)
    drag_pct = _dec(costs.get("cost_to_gross_pct"))
    if closed_n >= 3 and drag_pct is not None and drag_pct >= Decimal("30"):
        findings.append({
            "issue_key": "execution:high_cost_drag_24h",
            "severity": "warning",
            "category": "execution_quality",
            "title": f"近 24 小时执行损耗占毛利比例过高（{drag_pct}%）",
            "detail": (
                f"已平仓 {closed_n} 笔，毛盈亏 ${costs.get('gross_pnl_usd')}，净盈亏 ${costs.get('net_pnl_usd')}，"
                f"手续费 ${costs.get('total_fee_usd')}，资金费 ${costs.get('funding_fee_usd') or '0'}"
            ),
            "evidence": (
                f"closed={closed_n}, gross={costs.get('gross_pnl_usd')}, fee={costs.get('total_fee_usd')}, "
                f"funding={costs.get('funding_fee_usd')}, drag_pct={drag_pct}%"
            ),
            "impact": "手续费与资金费持续吞噬策略毛利，拉低长期净值斜率",
            "recommendation": "复盘高频小盈亏平仓与吃单占比，评估提高入场盈亏比门槛或减少低质量换手",
            "verification": "后续统计窗口执行损耗占毛利比例降至 30% 以下",
            "action_path": "/admin/logs/trades",
            "penalty": 10,
        })

    if len(blocked_nf) >= 5:
        top_codes: dict[str, int] = {}
        for item in blocked_nf:
            code = f"{item.get('reject_stage') or 'gate'}/{item.get('reject_code') or item.get('outcome')}"
            top_codes[code] = top_codes.get(code, 0) + 1
        top_summary = ", ".join(f"{k}×{v}" for k, v in sorted(top_codes.items(), key=lambda kv: -kv[1])[:3])
        findings.append({
            "issue_key": "execution:blocked_entries_spike_24h",
            "severity": "info",
            "category": "execution_quality",
            "title": f"近 24 小时有 {len(blocked_nf)} 笔入场意图被拦截或拒单",
            "detail": f"主要拦截原因：{top_summary}",
            "evidence": f"non_filled_blocked_24h={len(blocked_nf)}, top_reasons=[{top_summary}]",
            "impact": "提示风控闸门或前置条件近期频繁介入，需确认属于有效护盘还是参数过严",
            "recommendation": "在交易档案与决策漏斗核对被拦截样本的反事实结果，避免盲目放宽风控",
            "verification": "确认高频拦截项与当前风控策略预期一致",
            "action_path": "/admin/logs/trades",
            "penalty": 0,
        })

    return findings, summary


def collect_proactive_diagnostics(
    *,
    data_dir: Path | None = None,
    now_ts: float | None = None,
    health_fn: Any = None,
    incidents_fn: Any = None,
    archive_fn: Any = None,
) -> dict[str, Any]:
    """Collect structured read-only diagnostics from Health Center, Risk Incidents, and Trade Archive."""
    del data_dir  # Subsystems resolve configured data/trace paths consistently.
    now_ms = int((now_ts if now_ts is not None else 0) * 1000) if now_ts is not None else None
    if now_ms is None:
        import time

        now_ms = time.time_ns() // 1_000_000

    findings: list[dict[str, Any]] = []
    sections: dict[str, Any] = {}

    try:
        if health_fn is None:
            from astra_backend.health_center import health_snapshot as health_fn
        snap = health_fn()
        if isinstance(snap, dict):
            sections["health_center"] = {
                "state": snap.get("state"),
                "venue": snap.get("venue"),
                "environment": snap.get("environment"),
                "non_healthy_count": sum(
                    1 for c in (snap.get("checks") or []) if isinstance(c, dict) and c.get("state") != "healthy"
                ),
            }
            findings.extend(_health_findings(snap))
    except Exception as exc:
        _logger.debug("Proactive patrol skipped health_center: %s", type(exc).__name__)
        sections["health_center"] = {"state": "unavailable"}

    try:
        if incidents_fn is None:
            from astra_backend.risk_incidents import review as incidents_fn
        rev = incidents_fn(limit=20)
        if isinstance(rev, dict):
            inc_findings, inc_summary = _incident_findings(rev, now_ms=now_ms)
            sections["risk_incidents"] = inc_summary
            findings.extend(inc_findings)
    except Exception as exc:
        _logger.debug("Proactive patrol skipped risk_incidents: %s", type(exc).__name__)
        sections["risk_incidents"] = {"unavailable": True}

    try:
        if archive_fn is None:
            from astra_backend.trade_archive import archive_view as archive_fn
        arch = archive_fn(window="24h", limit=20)
        if isinstance(arch, dict):
            arch_findings, arch_summary = _archive_findings(arch)
            sections["execution_archive"] = arch_summary
            findings.extend(arch_findings)
    except Exception as exc:
        _logger.debug("Proactive patrol skipped trade_archive: %s", type(exc).__name__)
        sections["execution_archive"] = {"unavailable": True}

    return {"findings": findings, "sections": sections}


def normalize_finding(item: dict[str, Any]) -> dict[str, Any]:
    """Ensure every patrol finding has a stable issue_key and structured operational fields."""
    category = str(item.get("category") or "general")
    title = str(item.get("title") or "系统诊断异常")
    detail = str(item.get("detail") or "")
    issue_key = str(item.get("issue_key") or f"{category}:{title[:48]}").strip()
    return {
        "issue_key": issue_key,
        "severity": str(item.get("severity") or "warning"),
        "category": category,
        "title": title,
        "detail": detail,
        "evidence": str(item.get("evidence") or detail),
        "impact": str(item.get("impact") or _DEFAULT_GUIDANCE[0]),
        "recommendation": str(item.get("recommendation") or _DEFAULT_GUIDANCE[1]),
        "verification": str(item.get("verification") or _DEFAULT_GUIDANCE[2]),
        "action_path": str(item.get("action_path") or "/admin/system/health"),
    }


def enrich_with_recurrence(
    findings: list[dict[str, Any]],
    history: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Attach consecutive/recent recurrence metadata from prior patrol history."""
    normalized = [normalize_finding(f) for f in findings]
    past_sets: list[set[str]] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        raw_keys = entry.get("issue_keys")
        if isinstance(raw_keys, list):
            past_sets.append({str(k) for k in raw_keys if isinstance(k, str) and k})
        else:
            past_sets.append(set())

    active_keys = [f["issue_key"] for f in normalized]
    active_set = set(active_keys)
    recurring_keys: list[str] = []
    max_streak = 0

    for item in normalized:
        key = item["issue_key"]
        streak = 1
        for prev in past_sets:
            if key in prev:
                streak += 1
            else:
                break
        recent_runs = 1 + sum(1 for prev in past_sets if key in prev)
        status = "recurring" if streak >= 2 else ("reappeared" if recent_runs >= 2 else "new")
        item["recurrence"] = {
            "consecutive_runs": streak,
            "recent_runs": recent_runs,
            "status": status,
        }
        if streak >= 2:
            recurring_keys.append(key)
        max_streak = max(max_streak, streak)

    prev_keys = past_sets[0] if past_sets else set()
    resolved_since_last = sorted(prev_keys - active_set)

    tracker = {
        "active_count": len(normalized),
        "recurring_count": len(recurring_keys),
        "recurring_keys": recurring_keys,
        "resolved_since_last": resolved_since_last,
        "consecutive_max": max_streak,
    }
    return normalized, tracker
