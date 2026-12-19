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
    parity: Dict[str, Any],
    llm_cost: Dict[str, Any],
    funnel: Dict[str, Any],
    graduation: Dict[str, Any],
    findings: List[Dict[str, str]],
) -> str:
    lines: List[str] = [
        f"### 每日只读巡检简报（{generated_at_str}）",
        f"- **综合状态**：`{status.upper()}` · 健康分 **{health_score}/100**（纯只读巡检，未执行任何写盘或调参）",
    ]
    if findings:
        lines.append("- **重点关注项**：")
        for f in findings[:6]:
            lines.append(f"  - [{f['severity'].upper()}] {f['title']}：{f['detail']}")
    else:
        lines.append("- **重点关注项**：无关键异常或风控冲突。")

    ops_firing = int(ops_alerts.get("firing_count") or 0)
    conf_crit = int(conflicts.get("critical_count") or 0)
    conf_warn = int(conflicts.get("warning_count") or 0)
    lines.append(f"- **运维告警与冲突**：活跃运维告警 {ops_firing} 条；策略冲突 critical={conf_crit} / warning={conf_warn}")

    if parity.get("has_report"):
        lines.append(
            f"- **实盘/回放对账**：核查 {parity.get('checked_cycles', 0)} 轮，意图一致率 {parity.get('intent_match_rate_pct', '--')}%，"
            f"漂移告警 {parity.get('drift_alerts_count', 0)} 项"
        )
    else:
        lines.append("- **实盘/回放对账**：暂无对账报告")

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
    parity = _safe_call(
        c_map.get("parity") or (lambda: execute_read_tool("inspect_parity_audit", {})),
        {"has_report": False},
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

    findings: List[Dict[str, str]] = []
    penalty = 0

    for rule in ops_alerts.get("rules") or []:
        if isinstance(rule, dict) and rule.get("firing"):
            sev = str(rule.get("severity") or "warning")
            penalty += 25 if sev == "critical" else 10
            findings.append({
                "severity": sev,
                "category": "ops_alert",
                "title": str(rule.get("title") or rule.get("rule_id") or "运维告警"),
                "detail": str(rule.get("detail") or ""),
            })

    for c in conflicts.get("conflicts") or []:
        if isinstance(c, dict):
            sev = str(c.get("severity") or "warning")
            penalty += 20 if sev == "critical" else 8
            findings.append({
                "severity": sev,
                "category": "strategy_conflict",
                "title": str(c.get("title") or c.get("code") or "策略冲突"),
                "detail": str(c.get("detail") or ""),
            })

    if parity.get("has_report") and int(parity.get("drift_alerts_count") or 0) > 0:
        penalty += 12
        findings.append({
            "severity": "warning",
            "category": "parity",
            "title": "实盘与回放一致性漂移",
            "detail": f"漂移告警 {parity.get('drift_alerts_count')} 项，一致率 {parity.get('intent_match_rate_pct', '--')}%",
        })

    ready_features = [f["key"] for f in (graduation.get("features") or []) if isinstance(f, dict) and f.get("status") == "ready"]
    if ready_features:
        findings.append({
            "severity": "info",
            "category": "feature_graduation",
            "title": "进阶能力具备开启证据",
            "detail": f"以下默认关闭开关已满足证据门槛：{', '.join(ready_features)}",
        })

    health_score = max(0, min(100, 100 - penalty))
    has_crit = any(f["severity"] == "critical" for f in findings)
    has_warn = any(f["severity"] == "warning" for f in findings)
    status = "critical" if has_crit else ("warning" if has_warn else "healthy")
    gen_str = _dt.datetime.fromtimestamp(ts, tz=BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")

    digest_md = _build_deterministic_markdown(
        generated_at_str=gen_str,
        status=status,
        health_score=health_score,
        ops_alerts=ops_alerts,
        conflicts=conflicts,
        parity=parity,
        llm_cost=llm_cost,
        funnel=funnel,
        graduation=graduation,
        findings=findings,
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
            "parity": {
                "has_report": bool(parity.get("has_report")),
                "intent_match_rate_pct": parity.get("intent_match_rate_pct"),
                "drift_alerts_count": parity.get("drift_alerts_count", 0),
            },
            "graduation": graduation.get("summary") or {},
        },
    }

    _atomic_write_json(out_dir / PATROL_LATEST_FILENAME, report)

    hist_path = out_dir / PATROL_HISTORY_FILENAME
    history: List[Dict[str, Any]] = []
    if hist_path.is_file():
        try:
            raw_h = json.loads(hist_path.read_text(encoding="utf-8"))
            if isinstance(raw_h, list):
                history = [x for x in raw_h if isinstance(x, dict)]
        except Exception:
            history = []
    history.insert(0, {
        "generated_at": ts,
        "generated_at_bj": gen_str,
        "status": status,
        "health_score": health_score,
        "findings_count": len(findings),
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
