"""Native in-process operational SLO alert evaluator and Alertmanager webhook bridge.

Evaluates the same snapshot emitted by ``astra_backend.metrics.build_snapshot()`` so
self-hosted deployments without Prometheus/Alertmanager still receive timely,
deduplicated firing & recovery notifications across all 6 configured channels.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from astra_backend.config import env_bool, env_float
from astra_backend.metrics import build_snapshot

OPS_ALERTS_STATE_KEY = "ops.alerts.state"
DEFAULT_COOLDOWN_SECONDS = 1800.0
DEFAULT_LLM_FAIL_RATE_PCT = 25.0
DEFAULT_DELIVERY_BACKLOG_LIMIT = 20
DEFAULT_WATCHDOG_STALE_SECONDS = 300.0
DEFAULT_PARITY_STALE_SECONDS = 36.0 * 3600.0
DEFAULT_WS_STALE_SECONDS = 120.0


def _env_float(name: str, default: float) -> float:
    return env_float(name, default)


def _env_bool(name: str, default: bool) -> bool:
    return env_bool(name, default)


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None


def evaluate_snapshot_rules(
    snapshot: Dict[str, Any],
    *,
    now: Optional[float] = None,
    llm_fail_rate_pct: Optional[float] = None,
    llm_daily_usd_cap: Optional[float] = None,
    ws_sidecar_enabled: Optional[bool] = None,
    delivery_backlog_limit: int = DEFAULT_DELIVERY_BACKLOG_LIMIT,
    watchdog_stale_s: float = DEFAULT_WATCHDOG_STALE_SECONDS,
    parity_stale_s: float = DEFAULT_PARITY_STALE_SECONDS,
    ws_stale_s: float = DEFAULT_WS_STALE_SECONDS,
) -> List[Dict[str, Any]]:
    """Evaluate all built-in operational SLO rules against a metrics snapshot.

    Returns a deterministic list of rule evaluation dicts with keys:
    ``rule_id``, ``severity``, ``firing``, ``title``, ``detail``, ``value``.
    """
    gen_ts = float(now if now is not None else (snapshot.get("generated_at") or time.time()))
    fail_rate_thresh = float(
        llm_fail_rate_pct
        if llm_fail_rate_pct is not None
        else _env_float("ASTRA_OPS_ALERT_LLM_FAIL_RATE_PCT", DEFAULT_LLM_FAIL_RATE_PCT)
    )
    daily_usd_cap = float(
        llm_daily_usd_cap
        if llm_daily_usd_cap is not None
        else _env_float("ASTRA_OPS_ALERT_LLM_DAILY_USD", 0.0)
    )
    ws_enabled = (
        bool(ws_sidecar_enabled)
        if ws_sidecar_enabled is not None
        else _env_bool("ASTRA_WS_SIDECAR_ENABLED", False)
    )

    rules: List[Dict[str, Any]] = []

    # 1. Protection watchdog errors or staleness
    pw = snapshot.get("protection_watchdog") if isinstance(snapshot.get("protection_watchdog"), dict) else {}
    pw_errors = int(_num(pw.get("errors_count")) or 0)
    pw_ts = _num(pw.get("ts"))
    pw_age = round(max(0.0, gen_ts - pw_ts), 1) if pw_ts is not None else None
    pw_firing = pw_errors > 0 or (pw_age is not None and pw_age > watchdog_stale_s)
    pw_reasons: List[str] = []
    if pw_errors > 0:
        pw_reasons.append(f"修复/续期错误={pw_errors}")
    if pw_age is not None and pw_age > watchdog_stale_s:
        pw_reasons.append(f"看门狗停滞 {int(pw_age)}s > {int(watchdog_stale_s)}s")
    rules.append({
        "rule_id": "watchdog_coverage_gap",
        "severity": "critical",
        "firing": pw_firing,
        "title": "云端保护看门狗异常",
        "detail": "；".join(pw_reasons) if pw_reasons else "云端保护巡检正常",
        "value": {"errors_count": pw_errors, "age_s": pw_age},
    })

    # 2. Circuit breaker active
    cb = snapshot.get("circuit_breaker") if isinstance(snapshot.get("circuit_breaker"), dict) else {}
    cb_raw_active = bool(cb.get("active"))
    cb_exp = _num(cb.get("expires_at_ts")) or 0.0
    cb_active = bool(cb_raw_active and (cb_exp <= 0 or gen_ts < cb_exp))
    cb_reason = str(cb.get("reason") or "").strip()
    rules.append({
        "rule_id": "circuit_breaker_tripped",
        "severity": "critical",
        "firing": cb_active,
        "title": "风控熔断器已触发",
        "detail": cb_reason or ("开仓已被风控熔断拦截" if cb_active else "熔断器未触发"),
        "value": {"active": cb_active, "remaining_s": round(max(0.0, cb_exp - gen_ts), 1) if cb_active and cb_exp > 0 else 0.0},
    })

    # 3. Unprotected order intents
    eb = snapshot.get("execution_backlog") if isinstance(snapshot.get("execution_backlog"), dict) else {}
    unprotected = int(_num(eb.get("unprotected_intents")) or 0)
    rules.append({
        "rule_id": "unprotected_intents_backlog",
        "severity": "critical",
        "firing": unprotected > 0,
        "title": "存在未受保护的委托意图",
        "detail": f"检测到 {unprotected} 条 missing/failed/unverified/degraded 委托意图，请核查交易所持仓与云端止损单" if unprotected > 0 else "无未受保护委托意图",
        "value": {"unprotected_intents": unprotected},
    })

    # 4. Gateway notification delivery backlog
    deliveries = eb.get("deliveries") if isinstance(eb.get("deliveries"), dict) else {}
    backlog_count = sum(int(_num(deliveries.get(k)) or 0) for k in ("pending", "retry", "failed"))
    rules.append({
        "rule_id": "delivery_backlog_high",
        "severity": "warning",
        "firing": backlog_count > delivery_backlog_limit,
        "title": "通知投递队列积压",
        "detail": f"pending/retry/failed 共积压 {backlog_count} 条（阈值 {delivery_backlog_limit}）" if backlog_count > delivery_backlog_limit else f"投递队列正常（{backlog_count} 条）",
        "value": {"backlog": backlog_count, "limit": delivery_backlog_limit},
    })

    # 5. LLM call failure rate
    ms = snapshot.get("model_stats") if isinstance(snapshot.get("model_stats"), dict) else {}
    total_calls = int(_num(ms.get("total_calls")) or 0)
    ok_calls = int(_num(ms.get("successful_calls")) or 0)
    failed_calls = max(0, total_calls - ok_calls)
    fail_pct = round((failed_calls / total_calls) * 100.0, 2) if total_calls > 0 else 0.0
    llm_fail_firing = total_calls >= 4 and fail_pct >= fail_rate_thresh
    rules.append({
        "rule_id": "llm_failure_rate_high",
        "severity": "warning",
        "firing": llm_fail_firing,
        "title": "大模型调用失败率偏高",
        "detail": f"累计失败率 {fail_pct:.1f}%（失败 {failed_calls}/{total_calls}，阈值 {fail_rate_thresh:.1f}%）" if llm_fail_firing else f"调用健康（{ok_calls}/{total_calls} 成功）",
        "value": {"total_calls": total_calls, "failed_calls": failed_calls, "fail_rate_pct": fail_pct},
    })

    # 6. LLM cost threshold (opt-in when ASTRA_OPS_ALERT_LLM_DAILY_USD > 0)
    est_cost = float(_num(ms.get("total_estimated_cost_usd")) or 0.0)
    cost_firing = daily_usd_cap > 0 and est_cost >= daily_usd_cap
    rules.append({
        "rule_id": "llm_cost_threshold_exceeded",
        "severity": "warning",
        "firing": cost_firing,
        "title": "大模型估算费用达到预警阈值",
        "detail": f"当前累计估算费用 ${est_cost:.4f} >= 阈值 ${daily_usd_cap:.2f}" if cost_firing else (
            f"当前累计估算费用 ${est_cost:.4f}（阈值 ${daily_usd_cap:.2f}）" if daily_usd_cap > 0 else "未设置费用阈值（关闭）"
        ),
        "value": {"estimated_cost_usd": round(est_cost, 6), "threshold_usd": daily_usd_cap},
    })

    # 7. Parity audit drift or staleness
    pa = snapshot.get("parity_audit") if isinstance(snapshot.get("parity_audit"), dict) else {}
    drift_cnt = int(_num(pa.get("drift_alerts_count")) or 0)
    checked_cycles = int(_num(pa.get("checked_cycles")) or 0)
    pa_ts = _num(pa.get("ts"))
    pa_age = round(max(0.0, gen_ts - pa_ts), 1) if pa_ts is not None else None
    pa_stale = bool(pa_age is not None and checked_cycles > 0 and pa_age > parity_stale_s)
    pa_firing = drift_cnt > 0 or pa_stale
    pa_parts: List[str] = []
    if drift_cnt > 0:
        pa_parts.append(f"检测到 {drift_cnt} 项实盘/回放漂移（一致率 {pa.get('intent_match_rate_pct', '--')}%）")
    if pa_stale and pa_age is not None:
        pa_parts.append(f"一致性审计已 {round(pa_age / 3600.0, 1)}h 未刷新")
    rules.append({
        "rule_id": "parity_drift_or_stale",
        "severity": "warning",
        "firing": pa_firing,
        "title": "实盘与回放一致性异常",
        "detail": "；".join(pa_parts) if pa_parts else "实盘与回放一致性审计正常",
        "value": {"drift_alerts_count": drift_cnt, "age_s": pa_age},
    })

    # 8. WebSocket sidecar staleness (only active when ASTRA_WS_SIDECAR_ENABLED=1)
    ws = snapshot.get("market_stream_health") if isinstance(snapshot.get("market_stream_health"), dict) else {}
    ws_written = _num(ws.get("written_at_ms"))
    ws_age = round(max(0.0, gen_ts - ws_written / 1000.0), 1) if ws_written is not None else None
    ws_firing = bool(ws_enabled and (ws_age is None or ws_age > ws_stale_s))
    ws_detail = "WS 旁车未启用（跳过）"
    if ws_enabled:
        if ws_age is None:
            ws_detail = "WS 旁车已开启但尚未生成 market_stream_health.json"
        elif ws_age > ws_stale_s:
            ws_detail = f"WS 行情旁车快照已陈旧 {int(ws_age)}s > {int(ws_stale_s)}s（已自动降级回退 REST）"
        else:
            ws_detail = f"WS 行情旁车正常（快照延迟 {int(ws_age)}s）"
    rules.append({
        "rule_id": "ws_sidecar_stale",
        "severity": "warning",
        "firing": ws_firing,
        "title": "WS 行情旁车心跳滞后",
        "detail": ws_detail,
        "value": {"enabled": ws_enabled, "age_s": ws_age},
    })

    # 9. Cross-venue shared signal bus stale / follower offline
    ss = snapshot.get("shared_signal") if isinstance(snapshot.get("shared_signal"), dict) else {}
    ss_role = str(ss.get("role") or "off").strip().lower()
    ss_active = bool(ss.get("active"))
    ss_paused = bool(ss.get("paused"))
    ss_age = _num(ss.get("signal_age_seconds"))
    ss_max_age = float(_num(ss.get("max_age_seconds")) or 600.0)
    ss_stale_subs = [
        str(sub.get("venue") or "unknown")
        for sub in (ss.get("subscribers") or [])
        if isinstance(sub, dict) and sub.get("stale")
    ]
    ss_firing = False
    ss_detail = "共享信号总线未启用（跳过）"
    if ss_active and ss_role == "subscriber":
        if ss_paused:
            ss_detail = "共享信号从站已暂停消费"
        elif not bool(ss.get("signal_fresh")):
            ss_firing = True
            if ss_age is None:
                ss_detail = "共享信号从站尚未收到主站信号文件"
            else:
                ss_detail = f"共享信号已过期 {int(ss_age)}s > {int(ss_max_age)}s"
        else:
            ss_detail = f"共享信号从站同步正常（延迟 {int(ss_age or 0)}s）"
    elif ss_active and ss_role == "publisher":
        if ss_stale_subs:
            ss_firing = True
            ss_detail = f"从站心跳失联/滞后：{', '.join(ss_stale_subs)}"
        else:
            sub_cnt = int(_num(ss.get("subscriber_count")) or 0)
            ss_detail = f"共享信号主站运行正常（在线从站 {sub_cnt} 个）"
    rules.append({
        "rule_id": "shared_signal_stale_or_offline",
        "severity": "warning",
        "firing": ss_firing,
        "title": "跨所共享信号总线异常",
        "detail": ss_detail,
        "value": {
            "role": ss_role,
            "active": ss_active,
            "age_s": ss_age,
            "stale_subscribers": ss_stale_subs,
        },
    })

    return rules


def _load_alert_state(store: Any) -> Dict[str, Dict[str, Any]]:
    if store is None:
        return {}
    try:
        raw = store.get_state(OPS_ALERTS_STATE_KEY)
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_alert_state(store: Any, state: Dict[str, Dict[str, Any]]) -> None:
    if store is None:
        return
    try:
        store.set_state(OPS_ALERTS_STATE_KEY, json.dumps(state, ensure_ascii=False))
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to persist ops alerts state: %s", exc)


def run_ops_alert_evaluation(
    *,
    snapshot: Optional[Dict[str, Any]] = None,
    data_dir: Optional[Path] = None,
    store: Any = None,
    publish_fn: Optional[Callable[..., str]] = None,
    now: Optional[float] = None,
    cooldown_seconds: Optional[float] = None,
    notify: bool = True,
    ws_sidecar_enabled: Optional[bool] = None,
    llm_fail_rate_pct: Optional[float] = None,
    llm_daily_usd_cap: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate ops alert rules, persist transition state, and emit deduplicated alerts."""
    now_ts = float(now if now is not None else time.time())
    if not _env_bool("ASTRA_OPS_ALERTS_ENABLED", True) and snapshot is None:
        return {"enabled": False, "evaluated_at": now_ts, "rules": [], "notified": []}

    snap = snapshot if snapshot is not None else build_snapshot(data_dir=data_dir, now=now_ts)
    rules = evaluate_snapshot_rules(
        snap,
        now=now_ts,
        llm_fail_rate_pct=llm_fail_rate_pct,
        llm_daily_usd_cap=llm_daily_usd_cap,
        ws_sidecar_enabled=ws_sidecar_enabled,
    )

    if store is None:
        try:
            from astra_gateway.publisher import DB_PATH
            from astra_gateway.store import GatewayStore
            db_path = (Path(data_dir) / "astra_gateway.db") if data_dir is not None else DB_PATH
            store = GatewayStore(db_path)
        except Exception:
            store = None

    if publish_fn is None:
        from astra_gateway.publisher import publish as publish_fn

    cooldown = float(
        cooldown_seconds
        if cooldown_seconds is not None
        else _env_float("ASTRA_OPS_ALERT_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)
    )
    prev_state = _load_alert_state(store)
    next_state: Dict[str, Dict[str, Any]] = {}
    notified: List[Dict[str, Any]] = []

    for rule in rules:
        rid = str(rule["rule_id"])
        firing = bool(rule["firing"])
        prev = prev_state.get(rid) if isinstance(prev_state.get(rid), dict) else {}
        prev_status = str(prev.get("state") or "ok")
        last_notified = float(_num(prev.get("last_notified_ts")) or 0.0)
        since_ts = float(_num(prev.get("since_ts")) or now_ts)

        if firing:
            is_new = prev_status != "firing"
            cooldown_elapsed = (now_ts - last_notified) >= max(0.0, cooldown)
            should_notify = notify and (is_new or cooldown_elapsed)
            if should_notify:
                icon = "🚨" if rule["severity"] == "critical" else "⚠️"
                title = f"{icon} 运维告警：{rule['title']}"
                message = f"规则：{rid}\n级别：{rule['severity']}\n详情：{rule['detail']}"
                priority = 95 if rule["severity"] == "critical" else 70
                event_id = publish_fn(
                    event_type="ops.alert",
                    title=title,
                    message=message,
                    payload={"rule_id": rid, "severity": rule["severity"], "status": "firing", "value": rule["value"]},
                    priority=priority,
                )
                last_notified = now_ts
                notified.append({"rule_id": rid, "action": "firing", "event_id": event_id})
            next_state[rid] = {
                "state": "firing",
                "severity": rule["severity"],
                "since_ts": now_ts if is_new else since_ts,
                "last_notified_ts": last_notified,
                "detail": rule["detail"],
            }
        else:
            if prev_status == "firing" and notify:
                title = f"✅ 运维告警恢复：{rule['title']}"
                message = f"规则：{rid}\n状态：已恢复正常\n详情：{rule['detail']}"
                event_id = publish_fn(
                    event_type="ops.alert",
                    title=title,
                    message=message,
                    payload={"rule_id": rid, "severity": rule["severity"], "status": "resolved", "value": rule["value"]},
                    priority=55,
                )
                notified.append({"rule_id": rid, "action": "resolved", "event_id": event_id})
            next_state[rid] = {
                "state": "ok",
                "severity": rule["severity"],
                "since_ts": now_ts if prev_status == "firing" else since_ts,
                "last_notified_ts": last_notified,
                "detail": rule["detail"],
            }

    if notify:
        _save_alert_state(store, next_state)

    firing_count = sum(1 for r in rules if r["firing"])
    critical_count = sum(1 for r in rules if r["firing"] and r["severity"] == "critical")
    return {
        "enabled": _env_bool("ASTRA_OPS_ALERTS_ENABLED", True),
        "evaluated_at": now_ts,
        "firing_count": firing_count,
        "critical_count": critical_count,
        "rules": [
            {
                **r,
                "state": next_state.get(str(r["rule_id"]), {}).get("state", "firing" if r["firing"] else "ok"),
                "since_ts": next_state.get(str(r["rule_id"]), {}).get("since_ts"),
                "last_notified_ts": next_state.get(str(r["rule_id"]), {}).get("last_notified_ts"),
            }
            for r in rules
        ],
        "notified": notified,
    }


def format_alertmanager_webhook(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert an Alertmanager v4 webhook JSON payload into normalized ops.alert entries."""
    alerts = payload.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        return []
    out: List[Dict[str, Any]] = []
    for item in alerts[:20]:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or payload.get("status") or "firing").strip().lower()
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        annotations = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        alertname = str(labels.get("alertname") or "UnknownAlert").strip()
        severity = str(labels.get("severity") or "warning").strip().lower()
        summary = str(annotations.get("summary") or alertname).strip()
        desc = str(annotations.get("description") or "").strip()
        if status == "resolved":
            title = f"✅ Alertmanager 恢复：{summary}"
            priority = 55
        else:
            icon = "🚨" if severity == "critical" else "⚠️"
            title = f"{icon} Alertmanager 告警：{summary}"
            priority = 95 if severity == "critical" else 70
        lines = [f"告警名：{alertname}", f"状态：{status}", f"级别：{severity}"]
        if desc:
            lines.append(f"详情：{desc}")
        out.append({
            "event_type": "ops.alert",
            "title": title,
            "message": "\n".join(lines),
            "priority": priority,
            "payload": {
                "source": "alertmanager",
                "alertname": alertname,
                "status": status,
                "severity": severity,
                "labels": labels,
            },
        })
    return out
