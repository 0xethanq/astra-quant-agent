"""Scheduled read-only daily Copilot patrol digest.

Architectural invariant: strictly read-only. Never imports proposal builders or
mutation helpers; gathers deterministic diagnostics from read-only subsystems
and persists a compact daily health digest (with zero LLM token cost by default).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os

_logger = logging.getLogger(__name__)
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astra_backend.config import env_bool

BJ_TZ = _dt.timezone(_dt.timedelta(hours=8))
PATROL_LATEST_FILENAME = "copilot_patrol_latest.json"
PATROL_HISTORY_FILENAME = "copilot_patrol_history.json"
_MAX_HISTORY = 30


def _env_bool(name: str, default: bool) -> bool:
    return env_bool(name, default)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)


def _resolve_data_dir(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    from astra_backend.config import resolve_data_dir

    return resolve_data_dir(ROOT)


def load_latest_patrol(data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    path = _resolve_data_dir(data_dir) / PATROL_LATEST_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _evaluate_execution_quality(data_dir: Path) -> Dict[str, Any]:
    """Strictly read-only diagnostic for entry cancel/adverse-selection, sizing skew, and exit bleed."""
    out: Dict[str, Any] = {
        "entry_intents_checked": 0,
        "entry_cancel_rate_pct": None,
        "loser_to_winner_risk_ratio": None,
        "ai_close_loss_count": 0,
        "ai_close_win_rate_pct": None,
        "counter_trend_loss_usdt": 0.0,
        "alerts": [],
    }
    # 1. Inspect recent entry order_intents cancel rate from astra_trace.db (read-only)
    trace_db = data_dir / "astra_trace.db"
    if trace_db.is_file():
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{trace_db}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT state FROM order_intents WHERE intent_kind = 'entry' "
                    "AND state IN ('filled', 'canceled') ORDER BY created_ms DESC LIMIT 30"
                ).fetchall()
            finally:
                conn.close()
            if len(rows) >= 12:
                canceled = sum(1 for (st,) in rows if st == "canceled")
                cancel_rate = round(canceled / len(rows) * 100.0, 1)
                out["entry_intents_checked"] = len(rows)
                out["entry_cancel_rate_pct"] = cancel_rate
                if cancel_rate > 45.0:
                    out["alerts"].append({
                        "severity": "warning",
                        "category": "execution_quality",
                        "title": "被动入场撤单率偏高（存在逆向选择风险）",
                        "detail": f"近 {len(rows)} 笔入场委托撤单率达 {cancel_rate:.1f}%（阈值 45%），建议检查限价路由与 TTL 配置",
                        "penalty": 12,
                    })
        except Exception as exc:
            _logger.debug("Skipped trace execution quality check: %s", exc)

    # 2. Inspect recent closed trades from trading_ledger.json for sizing skew & exit bleed
    ledger_path = data_dir / "trading_ledger.json"
    if ledger_path.is_file():
        try:
            raw = json.loads(ledger_path.read_text(encoding="utf-8"))
            closed = [r for r in raw if isinstance(r, dict) and str(r.get("status") or "").lower() == "closed"][:30] if isinstance(raw, list) else []
            if len(closed) >= 10:
                import statistics

                def _sf(v: Any) -> float:
                    try:
                        return float(v or 0.0)
                    except (TypeError, ValueError):
                        return 0.0

                win_risks: List[float] = []
                loss_risks: List[float] = []
                ai_wins = 0
                ai_total = 0
                ct_net = 0.0
                ct_count = 0
                for r in closed:
                    net = _sf(r.get("net_pnl") if r.get("net_pnl") is not None else r.get("pnl"))
                    op = _sf(r.get("open_px") or r.get("entry_px"))
                    cp = _sf(r.get("close_px"))
                    gp = abs(_sf(r.get("gross_pnl")))
                    sl = _sf(r.get("initial_stop_px"))
                    notional = gp / (abs(cp - op) / op) if (op > 0 and cp > 0 and abs(cp - op) / op > 0.001 and gp > 0) else 0.0
                    plan_risk = notional * abs(op - sl) / op if (notional > 0 and op > 0 and sl > 0) else _sf(r.get("margin"))
                    if plan_risk > 0:
                        if net > 0:
                            win_risks.append(plan_risk)
                        elif net < 0:
                            loss_risks.append(plan_risk)
                    if str(r.get("exit_cause") or "").lower() == "ai_close":
                        ai_total += 1
                        if net > 0:
                            ai_wins += 1
                    reg = str(r.get("market_regime") or "").upper()
                    side = str(r.get("side_code") or r.get("side") or "").lower()
                    is_ct = ("BEAR" in reg and side in ("long", "多")) or ("BULL" in reg and side in ("short", "空"))
                    if is_ct:
                        ct_count += 1
                        ct_net += net

                if len(win_risks) >= 5 and len(loss_risks) >= 5:
                    w_med = statistics.median(win_risks)
                    l_med = statistics.median(loss_risks)
                    if w_med > 0:
                        ratio = round(l_med / w_med, 2)
                        out["loser_to_winner_risk_ratio"] = ratio
                        if ratio > 1.35:
                            out["alerts"].append({
                                "severity": "warning",
                                "category": "sizing_skew",
                                "title": "亏损单风险敞口显著大于盈利单",
                                "detail": f"近 {len(closed)} 笔闭单中，亏损单风险中位数为盈利单的 {ratio:.2f} 倍（阈值 1.35x）",
                                "penalty": 10,
                            })
                if ai_total >= 5:
                    ai_wr = round(ai_wins / ai_total * 100.0, 1)
                    out["ai_close_loss_count"] = ai_total - ai_wins
                    out["ai_close_win_rate_pct"] = ai_wr
                    if ai_wr < 25.0:
                        out["alerts"].append({
                            "severity": "warning",
                            "category": "trade_quality",
                            "title": "AI 主动平仓胜率异常偏低",
                            "detail": f"近 {len(closed)} 笔闭单中 ai_close 共 {ai_total} 笔，胜率仅 {ai_wr:.1f}%",
                            "penalty": 10,
                        })
                out["counter_trend_loss_usdt"] = round(ct_net, 2)
                if ct_count >= 5 and ct_net < -50.0:
                    out["alerts"].append({
                        "severity": "warning",
                        "category": "trade_quality",
                        "title": "逆 4H 趋势交易持续失血",
                        "detail": f"近 {len(closed)} 笔闭单中逆势单共 {ct_count} 笔，累计净亏 {ct_net:+.2f}U",
                        "penalty": 10,
                    })
        except Exception as exc:
            _logger.debug("Skipped ledger execution quality check: %s", exc)
    return out


def _safe_call(fn: Callable[[], Any], fallback: Any) -> Any:
    try:
        return fn()
    except Exception as exc:
        return {**fallback, "error": f"{type(exc).__name__}: {exc}"} if isinstance(fallback, dict) else fallback


def _build_deterministic_markdown(
    *,
    generated_at_str: str,
    status: str,
    health_score: int,
    ops_alerts: Dict[str, Any],
    conflicts: Dict[str, Any],
    llm_cost: Dict[str, Any],
    funnel: Dict[str, Any],
    graduation: Dict[str, Any],
    findings: List[Dict[str, Any]],
    issue_tracker: Optional[Dict[str, Any]] = None,
    proactive_sections: Optional[Dict[str, Any]] = None,
) -> str:
    lines: List[str] = [
        f"### 每日只读巡检简报（{generated_at_str}）",
        f"- **综合状态**：`{status.upper()}` · 健康分 **{health_score}/100**（纯只读巡检，未执行任何写盘或调参）",
    ]
    tracker = issue_tracker or {}
    if int(tracker.get("recurring_count") or 0) > 0:
        lines.append(
            f"- **连续复发追踪**：{tracker['recurring_count']} 项问题已连续多次出现（最长连续 {tracker.get('consecutive_max', 2)} 轮）"
        )
    resolved = tracker.get("resolved_since_last") or []
    if resolved:
        lines.append(f"- **较上轮已解除**：{', '.join(str(x) for x in resolved[:5])}")
    if findings:
        lines.append("- **重点关注项**：")
        for f in findings[:6]:
            rec_info = f.get("recurrence") if isinstance(f.get("recurrence"), dict) else {}
            streak = int(rec_info.get("consecutive_runs") or 1)
            streak_tag = f" [连续 {streak} 轮]" if streak >= 2 else ""
            lines.append(f"  - [{str(f['severity']).upper()}]{streak_tag} {f['title']}：{f['detail']}")
            if f.get("recommendation"):
                lines.append(f"    - 建议：{f['recommendation']}")
    else:
        lines.append("- **重点关注项**：无关键异常或风控冲突。")

    psec = proactive_sections or {}
    hc = psec.get("health_center") if isinstance(psec.get("health_center"), dict) else {}
    if hc.get("state") and hc.get("state") != "unavailable":
        lines.append(
            f"- **统一健康中心**：总状态 `{hc.get('state')}` · 非正常项 {hc.get('non_healthy_count', 0)}"
        )
    inc = psec.get("risk_incidents") if isinstance(psec.get("risk_incidents"), dict) else {}
    if inc and not inc.get("unavailable"):
        lines.append(
            f"- **风控事件中心**：未恢复 {inc.get('open_count', 0)} 起 · 近 24h 事故 {inc.get('incidents_24h', 0)} 起 · 拦截意图 {inc.get('blocked_intents_24h', 0)} 次"
        )
    arch = psec.get("execution_archive") if isinstance(psec.get("execution_archive"), dict) else {}
    if arch and not arch.get("unavailable"):
        slip_txt = f"{arch['avg_slippage_bps']} bps" if arch.get("avg_slippage_bps") is not None else "暂无样本"
        fee_txt = f"${arch['total_fee_usd']}" if arch.get("total_fee_usd") is not None else "暂无样本"
        lines.append(
            f"- **24h 交易执行质量**：委托 {arch.get('orders_24h', 0)} / 成交 {arch.get('filled_24h', 0)} · "
            f"平均滑点 {slip_txt} · 手续费 {fee_txt} · 拦截决策 {arch.get('non_filled_blocked_24h', 0)} 条"
        )

    ops_firing = int(ops_alerts.get("firing_count") or 0)
    conf_crit = int(conflicts.get("critical_count") or 0)
    conf_warn = int(conflicts.get("warning_count") or 0)
    lines.append(f"- **运维告警与冲突**：活跃运维告警 {ops_firing} 条；策略冲突 critical={conf_crit} / warning={conf_warn}")

    cb = llm_cost.get("cost_breakdown") if isinstance(llm_cost.get("cost_breakdown"), dict) else {}
    totals = cb.get("totals") if isinstance(cb.get("totals"), dict) else {}
    if totals:
        lines.append(
            f"- **24h 大模型遥测**：调用 {totals.get('total_calls', 0)} 次（失败 {totals.get('failed_calls', 0)}），"
            f"估算费用 ${float(totals.get('estimated_cost_usd') or 0.0):.4f}"
        )

    opened = funnel.get("opened_signals")
    cycles_n = funnel.get("cycles_analyzed")
    if cycles_n is not None:
        lines.append(f"- **近周期开单漏斗**：扫描 {cycles_n} 轮，开仓信号 {opened or 0} 次")

    grad_sum = graduation.get("summary") if isinstance(graduation.get("summary"), dict) else {}
    if grad_sum:
        lines.append(
            f"- **默认关闭能力毕业就绪**：可开启 {grad_sum.get('ready_count', 0)} 项 · 已开启 {grad_sum.get('enabled_count', 0)} 项 · 待积累样本 {grad_sum.get('needs_data_count', 0)} 项"
        )
    return "\n".join(lines)


def run_copilot_patrol(
    *,
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
    notify: Optional[bool] = None,
    publish_fn: Optional[Callable[..., str]] = None,
    collectors: Optional[Dict[str, Callable[[], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run a strictly read-only daily diagnostic patrol and persist the digest."""
    ts = float(now_ts if now_ts is not None else time.time())
    out_dir = _resolve_data_dir(data_dir)
    if not _env_bool("ASTRA_COPILOT_PATROL_ENABLED", True) and collectors is None:
        return {"enabled": False, "generated_at": ts}

    from astra_backend.agent.proactive_diagnostics import collect_proactive_diagnostics, enrich_with_recurrence
    from astra_backend.agent.tools_read import execute_read_tool
    from astra_backend.feature_graduation import evaluate_feature_graduation
    from astra_backend.ops_alerts import run_ops_alert_evaluation

    c_map = collectors or {}
    ops_alerts = _safe_call(
        c_map.get("ops_alerts") or (lambda: run_ops_alert_evaluation(data_dir=out_dir, notify=False, now=ts)),
        {"firing_count": 0, "critical_count": 0, "rules": []},
    )
    conflicts = _safe_call(
        c_map.get("conflicts") or (lambda: execute_read_tool("audit_strategy_conflicts", {})),
        {"ok": True, "critical_count": 0, "warning_count": 0, "conflicts": []},
    )
    llm_cost = _safe_call(
        c_map.get("llm_cost") or (lambda: execute_read_tool("inspect_llm_cost_breakdown", {"hours": 24})),
        {"ok": False},
    )
    funnel = _safe_call(
        c_map.get("funnel") or (lambda: execute_read_tool("diagnose_order_funnel", {"cycles": 24})),
        {},
    )
    graduation = _safe_call(
        c_map.get("graduation") or (lambda: evaluate_feature_graduation(data_dir=out_dir, run_golden=False, now_ts=ts)),
        {"summary": {}, "features": []},
    )
    execution_quality = _safe_call(
        c_map.get("execution_quality") or (lambda: _evaluate_execution_quality(out_dir)),
        {"alerts": []},
    )
    proactive = (
        _safe_call(
            c_map.get("proactive") or (lambda: collect_proactive_diagnostics(data_dir=out_dir, now_ts=ts)),
            {"findings": [], "sections": {}},
        )
        if (collectors is None or "proactive" in c_map)
        else {"findings": [], "sections": {}}
    )

    raw_findings: List[Dict[str, Any]] = []
    penalty = 0

    for rule in ops_alerts.get("rules") or []:
        if isinstance(rule, dict) and rule.get("firing"):
            sev = str(rule.get("severity") or "warning")
            penalty += 25 if sev == "critical" else 10
            rule_id = str(rule.get("rule_id") or rule.get("title") or "alert")
            raw_findings.append({
                "issue_key": f"ops_alert:{rule_id}",
                "severity": sev,
                "category": "ops_alert",
                "title": str(rule.get("title") or rule_id),
                "detail": str(rule.get("detail") or ""),
                "evidence": f"ops_alert[{rule_id}] firing=true, {rule.get('detail') or ''}",
                "impact": "触发系统级运维告警，需核实对应链路是否已降级或失联",
                "recommendation": "前往系统健康中心与错误日志核查告警根因",
                "verification": "确认该告警规则停止触发且监控指标回到阈值内",
                "action_path": "/admin/system/health",
            })

    for c in conflicts.get("conflicts") or []:
        if isinstance(c, dict):
            sev = str(c.get("severity") or "warning")
            penalty += 20 if sev == "critical" else 8
            code = str(c.get("code") or c.get("title") or "conflict")
            raw_findings.append({
                "issue_key": f"strategy_conflict:{code}",
                "severity": sev,
                "category": "strategy_conflict",
                "title": str(c.get("title") or code),
                "detail": str(c.get("detail") or ""),
                "evidence": f"strategy_conflict[{code}] {c.get('detail') or ''}",
                "impact": "风控参数、提示词或委托路由存在逻辑冲突，可能导致策略无法正常开仓或保护失效",
                "recommendation": "检查冲突参数并通过 Agent 生成可预览的修正提案，经审批后应用",
                "verification": "重新运行策略冲突体检确认冲突计数归零",
                "action_path": "/admin/strategy/settings",
            })

    for eq_alert in execution_quality.get("alerts") or []:
        if isinstance(eq_alert, dict):
            sev = str(eq_alert.get("severity") or "warning")
            penalty += int(eq_alert.get("penalty") or 10)
            cat = str(eq_alert.get("category") or "execution_quality")
            title = str(eq_alert.get("title") or "交易执行质量预警")
            raw_findings.append({
                "issue_key": f"{cat}:{title[:40]}",
                "severity": sev,
                "category": cat,
                "title": title,
                "detail": str(eq_alert.get("detail") or ""),
                "evidence": str(eq_alert.get("detail") or ""),
                "impact": "执行或仓位质量偏差会直接拖累净收益表现",
                "recommendation": "前往交易档案拆解高损耗标的与平仓原因，评估是否需要调整路由或退出参数",
                "verification": "观察后续统计窗口对应指标恢复至正常区间",
                "action_path": "/admin/logs/trades",
            })

    for pf in proactive.get("findings") or []:
        if isinstance(pf, dict):
            penalty += int(pf.get("penalty") or 0)
            raw_findings.append(pf)

    ready_features = [f["key"] for f in (graduation.get("features") or []) if isinstance(f, dict) and f.get("status") == "ready"]
    if ready_features:
        raw_findings.append({
            "issue_key": "feature_graduation:ready",
            "severity": "info",
            "category": "feature_graduation",
            "title": "进阶能力具备开启证据",
            "detail": f"以下默认关闭开关已满足证据门槛：{', '.join(ready_features)}",
            "evidence": f"ready_features={ready_features}",
            "impact": "仅供参考，不会自动开启任何开关",
            "recommendation": "可在策略工作台核对回放与影子证据后再决定是否人工审批开启",
            "verification": "在功能毕业报告中复核样本覆盖与风控边界",
            "action_path": "/admin/strategy",
        })

    hist_path = out_dir / PATROL_HISTORY_FILENAME
    history: List[Dict[str, Any]] = []
    if hist_path.is_file():
        try:
            raw_h = json.loads(hist_path.read_text(encoding="utf-8"))
            if isinstance(raw_h, list):
                history = [x for x in raw_h if isinstance(x, dict)]
        except Exception:
            history = []

    findings, issue_tracker = enrich_with_recurrence(raw_findings, history)

    health_score = max(0, min(100, 100 - penalty))
    has_crit = any(f["severity"] == "critical" for f in findings)
    has_warn = any(f["severity"] == "warning" for f in findings)
    status = "critical" if has_crit else ("warning" if has_warn else "healthy")
    gen_str = _dt.datetime.fromtimestamp(ts, tz=BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    proactive_sections = proactive.get("sections") if isinstance(proactive.get("sections"), dict) else {}

    digest_md = _build_deterministic_markdown(
        generated_at_str=gen_str,
        status=status,
        health_score=health_score,
        ops_alerts=ops_alerts,
        conflicts=conflicts,
        llm_cost=llm_cost,
        funnel=funnel,
        graduation=graduation,
        findings=findings,
        issue_tracker=issue_tracker,
        proactive_sections=proactive_sections,
    )

    llm_polished = False
    if _env_bool("ASTRA_COPILOT_PATROL_USE_LLM", False) and collectors is None:
        try:
            from astra_backend.llm import invoke_chat

            resp = invoke_chat(
                messages=[
                    {
                        "role": "system",
                        "content": "你是只读运维巡检摘要助手。请基于以下真实诊断简报，提炼 3 条以内简明中文行动建议；禁止虚构数据，禁止输出下单指令。",
                    },
                    {"role": "user", "content": digest_md},
                ],
                temperature=0.1,
                timeout=30,
            )
            txt = str((resp or {}).get("content") or "").strip()
            if txt:
                digest_md = f"{digest_md}\n\n#### AI 巡检要点\n{txt}"
                llm_polished = True
        except Exception:
            llm_polished = False

    report: Dict[str, Any] = {
        "enabled": True,
        "read_only": True,
        "generated_at": ts,
        "generated_at_bj": gen_str,
        "status": status,
        "health_score": health_score,
        "llm_polished": llm_polished,
        "findings_count": len(findings),
        "findings": findings,
        "issue_tracker": issue_tracker,
        "digest_md": digest_md,
        "sections": {
            "ops_alerts": {
                "firing_count": int(ops_alerts.get("firing_count") or 0),
                "critical_count": int(ops_alerts.get("critical_count") or 0),
            },
            "conflicts": {
                "critical_count": int(conflicts.get("critical_count") or 0),
                "warning_count": int(conflicts.get("warning_count") or 0),
            },
            "graduation": graduation.get("summary") or {},
            "execution_quality": {
                "entry_intents_checked": execution_quality.get("entry_intents_checked", 0),
                "entry_cancel_rate_pct": execution_quality.get("entry_cancel_rate_pct"),
                "loser_to_winner_risk_ratio": execution_quality.get("loser_to_winner_risk_ratio"),
                "ai_close_win_rate_pct": execution_quality.get("ai_close_win_rate_pct"),
                "counter_trend_loss_usdt": execution_quality.get("counter_trend_loss_usdt", 0.0),
                "alerts_count": len(execution_quality.get("alerts") or []),
            },
            **proactive_sections,
        },
    }

    _atomic_write_json(out_dir / PATROL_LATEST_FILENAME, report)

    history.insert(0, {
        "generated_at": ts,
        "generated_at_bj": gen_str,
        "status": status,
        "health_score": health_score,
        "findings_count": len(findings),
        "issue_keys": [f["issue_key"] for f in findings],
    })
    _atomic_write_json(hist_path, history[:_MAX_HISTORY])

    should_notify = bool(notify) if notify is not None else _env_bool("ASTRA_COPILOT_PATROL_NOTIFY", False)
    if should_notify:
        pub = publish_fn
        if pub is None:
            from astra_gateway.publisher import publish as pub
        try:
            report["notified_event_id"] = pub(
                event_type="patrol.daily_digest",
                title=f"📋 每日只读巡检简报（{status.upper()} · {health_score}/100）",
                message=digest_md,
                payload={"status": status, "health_score": health_score, "findings_count": len(findings)},
                priority=45 if status == "healthy" else 65,
            )
        except Exception as exc:
            _logger.warning("Failed to publish copilot patrol notification: %s", exc)

    return report


def main() -> int:
    from astra_backend.config import load_dotenv, load_encrypted_secrets
    from astra_backend.logging_setup import get_stdout_logger

    load_dotenv(ROOT / ".env")
    load_encrypted_secrets()
    rep = run_copilot_patrol()
    get_stdout_logger(__name__).info(
        "%s",
        json.dumps({
            "enabled": rep.get("enabled"),
            "status": rep.get("status"),
            "health_score": rep.get("health_score"),
            "findings_count": rep.get("findings_count", 0),
        }, ensure_ascii=False),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
