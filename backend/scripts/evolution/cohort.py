"""Observable cohort gating, poisoned-state reset, and deterministic fallback insights."""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_TEXTISH_KEYS = (
    "observation",
    "detail",
    "text",
    "action",
    "content",
    "analysis",
    "finding",
    "summary",
    "description",
    "reason",
    "evidence",
)
DETERMINISTIC_MIN_SAMPLE = 10
MIN_LLM_LESSON_SAMPLE = 8
_DETERMINISTIC_PREFIX = "[本地台账推导]"


def coerce_display_str(item: Any) -> str:
    """Normalize dict/list/serialized-JSON evolution items into readable display strings."""
    if isinstance(item, str):
        s = item.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
            except Exception:
                return s
            if isinstance(parsed, (dict, list)):
                return coerce_display_str(parsed)
        return s
    if isinstance(item, dict):
        title = str(
            item.get("dimension") or item.get("title") or item.get("category") or item.get("action_type") or ""
        ).strip()
        body = ""
        for k in _TEXTISH_KEYS:
            v = item.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                body = str(v).strip()
                break
        if not body:
            parts = [
                f"{k}:{v}"
                for k, v in item.items()
                if not isinstance(v, (dict, list)) and str(v).strip() and k != "dimension"
            ]
            body = "；".join(parts)
        if title and body and not body.startswith(f"【{title}】"):
            return f"【{title}】{body}"
        return body or title
    if isinstance(item, list):
        return "；".join(filter(None, (coerce_display_str(x) for x in item)))
    return str(item).strip() if item is not None else ""


def time_stop_hours_default() -> float:
    """Return execution time-stop threshold in hours with safe 8.0h fallback."""
    try:
        from risk_constants import TIME_STOP_HOURS

        return float(TIME_STOP_HOURS)
    except Exception:
        try:
            from scripts.risk_constants import TIME_STOP_HOURS

            return float(TIME_STOP_HOURS)
        except Exception:
            return 8.0


def filter_lessons_by_observable_cohort_impl(
    change_status: str,
    proposed_lessons: List[str],
    existing_lessons: List[Dict[str, Any]],
    closed_trades: List[Dict[str, Any]],
    *,
    min_sample: int = MIN_LLM_LESSON_SAMPLE,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Tuple[str, List[str]]:
    """Reject newly proposed LLM rules unless supported by enough merged observable trades."""
    status = str(change_status or "NO_CHANGE").upper()
    if status == "NO_CHANGE" or not proposed_lessons:
        return status, list(proposed_lessons or [])

    from scripts.evolution.lesson_health import extract_cohort, select_cohort

    existing_texts = {
        str(item.get("rule_text") or "").strip()
        for item in (existing_lessons or [])
        if isinstance(item, dict) and item.get("enabled")
    }
    observable = [
        t
        for t in (closed_trades or [])
        if isinstance(t, dict) and str(t.get("snapshot_observability") or "") in ("DYNAMICS_OBSERVED", "PARTIAL")
    ]
    avail_insts = {str(t.get("inst") or "") for t in observable if t.get("inst")}

    kept: List[str] = []
    dropped: List[str] = []
    for text in proposed_lessons:
        clean = str(text or "").strip()
        if not clean:
            continue
        if clean in existing_texts:
            kept.append(clean)
            continue
        cohort = extract_cohort(clean, available_insts=avail_insts)
        matched = select_cohort(observable, cohort)
        merged_keys = {
            (
                str(r.get("inst") or ""),
                str(r.get("position_id") or r.get("trace_id") or r.get("open_time") or r.get("time") or idx),
                str(r.get("side") or "").strip().lower(),
            )
            for idx, r in enumerate(matched)
        }
        if len(merged_keys) < max(1, int(min_sample)):
            dropped.append(clean)
            if log_fn:
                log_fn(
                    f"🛡️ 拒绝小样本自进化规则（命中可观测归并持仓 {len(merged_keys)} < {min_sample}）: {clean[:60]}"
                )
        else:
            kept.append(clean)

    if dropped and status == "REVISE":
        for item in existing_lessons or []:
            if not isinstance(item, dict) or not item.get("enabled"):
                continue
            orig = str(item.get("rule_text") or "").strip()
            try:
                hp = float(item.get("health_score") or 0.0)
            except (TypeError, ValueError):
                hp = 0.0
            if orig and hp >= 70.0 and orig not in kept:
                kept.append(orig)
                if log_fn:
                    log_fn(
                        f"🛡️ REVISE 修订规则未过小样本门槛，保留既有高健康度心法(score={hp:.1f}): {orig[:60]}"
                    )

    if dropped and status == "ADD" and not [t for t in kept if t not in existing_texts]:
        return "NO_CHANGE", list(existing_texts)
    if dropped and not kept and existing_texts:
        return "NO_CHANGE", list(existing_texts)
    return status, kept


def archive_and_reset_poisoned_evolution_state_impl(
    data_dir: str,
    *,
    min_sample: int,
    target_instruments: List[str],
    atomic_write_json_fn: Callable[[str, Any], None],
) -> Dict[str, Any]:
    """Archive small-sample poisoned lessons and reset asset_multipliers.json to neutral 1.0."""
    target_dir = Path(data_dir)
    archive_dir = target_dir / ".archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
    report: Dict[str, Any] = {"archived_files": [], "removed_lessons": 0, "multipliers_reset": False}

    mult_path = target_dir / "asset_multipliers.json"
    if mult_path.is_file():
        bak = archive_dir / f"asset_multipliers.{ts_tag}.json"
        bak.write_bytes(mult_path.read_bytes())
        report["archived_files"].append(str(bak))
    neutral = {asset: 1.0 for asset in target_instruments}
    atomic_write_json_fn(
        str(mult_path),
        {
            "timestamp": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "multipliers": neutral,
            "updated_by": "anti_poisoning_reset",
        },
    )
    report["multipliers_reset"] = True

    from scripts import evolution_shield as memory_service

    orig_struct = memory_service.STRUCTURED_MEMORY_FILE
    orig_md = memory_service.AI_MEMORY_MD_FILE
    try:
        memory_service.STRUCTURED_MEMORY_FILE = target_dir / "structured_trading_memory.json"
        memory_service.AI_MEMORY_MD_FILE = target_dir / "AI_TRADING_MEMORY.md"
        if memory_service.STRUCTURED_MEMORY_FILE.is_file():
            bak_m = archive_dir / f"structured_trading_memory.{ts_tag}.json"
            bak_m.write_bytes(memory_service.STRUCTURED_MEMORY_FILE.read_bytes())
            report["archived_files"].append(str(bak_m))
            snap = memory_service.read_memory_snapshot()
            kept_lessons = [item for item in snap.get("lessons", []) if int(item.get("sample_size") or 0) >= int(min_sample)]
            report["removed_lessons"] = len(snap.get("lessons", [])) - len(kept_lessons)
            if report["removed_lessons"] > 0:
                memory_service.save_structured_memory(kept_lessons, expected_version=snap["version"])
        if memory_service.AI_MEMORY_MD_FILE.is_file():
            bak_md = archive_dir / f"AI_TRADING_MEMORY.{ts_tag}.md"
            bak_md.write_bytes(memory_service.AI_MEMORY_MD_FILE.read_bytes())
            report["archived_files"].append(str(bak_md))
        memory_service.sync_markdown_mirror()
    finally:
        memory_service.STRUCTURED_MEMORY_FILE = orig_struct
        memory_service.AI_MEMORY_MD_FILE = orig_md
    return report


def derive_deterministic_insights_impl(
    closed_trades: List[Dict[str, Any]],
    snapshot_audit: Optional[Dict[str, Any]] = None,
    *,
    time_stop_hours: Optional[float] = None,
    clamp_fn: Callable[[Any, float, float, float], float],
    log_msg_fn: Callable[[str], None],
    logger: Any,
) -> List[str]:
    """Build deterministic ledger-backed insights when all LLM review attempts fail."""
    trades = [t for t in (closed_trades or []) if isinstance(t, dict)]
    if not trades:
        return [f"{_DETERMINISTIC_PREFIX} 账本内没有可观测的已平仓交易，无法形成认知。"]

    threshold = float(time_stop_hours if time_stop_hours is not None else time_stop_hours_default())
    net_pnls = [clamp_fn(t.get("net_pnl"), -1e12, 1e12, 0.0) for t in trades]
    fees = [clamp_fn(t.get("fee"), -1e12, 1e12, 0.0) for t in trades]
    wins = [p for p in net_pnls if p > 0]
    losses = [p for p in net_pnls if p <= 0]
    total = len(trades)
    win_rate = round(len(wins) / total * 100, 1)
    net_total = sum(net_pnls)
    fee_total = sum(fees)
    insights: List[str] = []

    if total < DETERMINISTIC_MIN_SAMPLE:
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 样本仅 {total} 笔（< {DETERMINISTIC_MIN_SAMPLE} 笔），"
            f"证据不足，本轮不形成结构性结论；胜率 {win_rate}%、净利 {net_total:+.2f} USDT。"
        )
        return insights

    insights.append(
        f"{_DETERMINISTIC_PREFIX} 样本 {total} 笔：胜率 {win_rate}%、净利 {net_total:+.2f} USDT、手续费 {fee_total:.2f} USDT。"
    )

    if wins and losses:
        avg_win = sum(wins) / len(wins)
        avg_loss = abs(sum(losses) / len(losses))
        if avg_win > 0 and avg_loss > avg_win:
            insights.append(
                f"{_DETERMINISTIC_PREFIX} **赢小输大**：均盈 {avg_win:.2f} vs 均亏 -{avg_loss:.2f}"
                f"（单笔亏损是单笔盈利的 {avg_loss / avg_win:.2f} 倍）——胜率再高也撑不住这个结构。"
            )
        else:
            insights.append(
                f"{_DETERMINISTIC_PREFIX} 均盈 {avg_win:.2f} / 均亏 -{avg_loss:.2f}（盈亏幅度比 {avg_win / avg_loss:.2f}）。"
            )

    stop_like = sum(1 for t in trades if any(k in str(t.get("exit_reason") or "") for k in ("止损", "保本")))
    tp_like = sum(1 for t in trades if "止盈" in str(t.get("exit_reason") or ""))
    if stop_like or tp_like:
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 离场结构：止损/保本类 {stop_like} 笔（{stop_like / total * 100:.0f}%）、"
            f"止盈类 {tp_like} 笔（{tp_like / total * 100:.0f}%）。"
        )

    durations: List[float] = []
    from astra_backend.time_utils import parse_instant as _parse_instant

    for t in trades:
        try:
            opened = _parse_instant(t.get("open_time"))
            closed = _parse_instant(t.get("time"))
            if opened is None or closed is None:
                continue
            hours = (closed - opened).total_seconds() / 3600.0
            if hours >= 0:
                durations.append(hours)
        except (TypeError, ValueError) as exc:
            logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    if durations:
        durations.sort()
        median = durations[len(durations) // 2]
        over = sum(1 for h in durations if h > threshold)
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 持仓时长：中位 {median:.1f}h、最长 {durations[-1]:.1f}h；"
            f"超过 {threshold:.0f}h 时间止损阈值的 {over} 笔（{over / len(durations) * 100:.0f}%）。"
        )

    by_inst: Dict[str, List[float]] = {}
    for t, pnl in zip(trades, net_pnls):
        inst = str(t.get("inst") or "?").strip() or "?"
        by_inst.setdefault(inst, []).append(pnl)
    ranked = sorted(by_inst.items(), key=lambda kv: sum(kv[1]))
    if len(ranked) >= 2:
        worst_inst, worst_pnls = ranked[0]
        best_inst, best_pnls = ranked[-1]
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 单标的期望：最差 {worst_inst} {len(worst_pnls)} 笔 "
            f"{sum(worst_pnls):+.2f} USDT；最好 {best_inst} {len(best_pnls)} 笔 {sum(best_pnls):+.2f} USDT。"
        )

    if isinstance(snapshot_audit, dict) and snapshot_audit.get("total"):
        observable = int(snapshot_audit.get("DYNAMICS_OBSERVED") or 0)
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 数理快照可观测性：{observable}/{snapshot_audit.get('total')} "
            "笔含完整动力学字段（不可观测的样本不得用于因果归因）。"
        )

    try:
        from scripts.evolution.exit_quality import analyze_exit_quality, render_exit_quality_brief

        _exit_quality = analyze_exit_quality(closed_trades=trades)
        insights.append(f"{_DETERMINISTIC_PREFIX} " + render_exit_quality_brief(_exit_quality).replace("\n", " "))
    except Exception as _eq_exc:
        log_msg_fn(f"离场质量分析跳过（不影响复盘）: {_eq_exc}")

    return insights
