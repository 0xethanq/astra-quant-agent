"""心法经验健康度计算。

基于平仓证据析出心法适用样本（标的、方向、离场机制），按胜率与期望值计算并向 50 分回归的
健康度 `health_score`；样本不足时返回 `None` 且不改变启用状态，低分且样本达标时
标记归档（`enabled=False`）。
"""

from __future__ import annotations

import copy
import datetime
from typing import Any, Dict, List, Optional, Tuple

#: 给心法打分所需的最低样本量。低于此值**不打分**（保留原分），
#: 与 `self_improvement_engine.DETERMINISTIC_MIN_SAMPLE` 同一量级。
MIN_HEALTH_SAMPLE = 10

#: 归档阈值：健康分低于此值**且**样本达标 ⇒ 归档（停用留痕）。
#: 设在 52.0（50.0 为盈亏平衡收缩锚点），避免 n=10~15 时因向 50 收缩误杀 60% 胜率正期望规则。
ARCHIVE_HEALTH_THRESHOLD = 52.0

#: 归档判定所需的更高样本门槛（需至少 15 笔规则生效后的独立样本）。
ARCHIVE_MIN_SAMPLE = 15

#: 方向词 → long / short（心法正文是中文散文，故按词表析出）。
_LONG_WORDS = ("做多", "多头", "追多", "低吸", "回踩买", "买入", "看涨")
_SHORT_WORDS = ("做空", "空头", "高空", "抛压", "反弹空", "卖出", "看跌")

#: 离场机制词 → 机制标签（与 `close_evidence._EXIT_CAUSE_LABELS` 同口径）。
_EXIT_WORDS = {
    "硬止损": "hard_stop", "保护失效": "protection_fail", "时间止损": "time_stop",
    "阶梯锁利": "ratchet_lock", "阶梯减险": "risk_cut", "吊灯追踪": "chandelier_trail",
    "4H吊灯": "chandelier_trail", "结构失效": "structure_invalidation",
    "箱体回归止盈": "range_target", "移动止盈": "momentum_tp",
    "分批止盈": "scale_out", "保本": "breakeven", "主动退出": "ai_close",
}

_SIDE_ALIASES = {"多": "long", "空": "short", "long": "long", "short": "short"}


def _num(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def extract_cohort(rule_text, *, available_insts) -> Dict[str, Any]:
    """从心法正文析出它**适用的人群**（标的 / 方向 / 离场机制）。

    只析出**正文里真的点名**的维度：没点名的维度不加过滤（"所有人"）。
    这样"点名 BTC 的心法用 BTC 样本评价"、"只说顺势追多的心法用多头样本评价"，
    而一条泛泛的心法就用全样本 —— 不硬套一个不存在的 cohort。

    返回 `{"insts": [...], "side": "long|short|", "exit_causes": [...]}`。
    """
    text = str(rule_text or "")
    cohort: Dict[str, Any] = {"insts": [], "side": "", "exit_causes": []}

    insts = []
    for inst in sorted({str(i) for i in (available_insts or []) if i}):
        # 用词边界匹配，避免 `ETH` 命中 `ETHFI` 之类的子串假名
        if _contains_symbol(text, inst):
            insts.append(inst)
    cohort["insts"] = insts

    long_hit = any(w in text for w in _LONG_WORDS)
    short_hit = any(w in text for w in _SHORT_WORDS)
    # 多空都提到 ⇒ 这条心法本身是双向的，不加方向过滤（否则会把它按错的一半评价）
    if long_hit != short_hit:
        cohort["side"] = "long" if long_hit else "short"

    cohort["exit_causes"] = sorted({label for word, label in _EXIT_WORDS.items()
                                    if word in text})
    return cohort


def _contains_symbol(text, inst) -> bool:
    """标的必须是**独立词**出现（`ETH` 不该命中 `ETHFI`）。"""
    import re
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(inst)}(?![A-Za-z0-9])", text))


def _side_of(row) -> str:
    return _SIDE_ALIASES.get(str(row.get("side") or "").strip().lower(), "")


def _parse_ts(val: Any) -> Optional[float]:
    """解析 ISO UTC 或北京时间 `YYYY-MM-DD HH:MM:SS` 时间戳；无有效时间返回 None。"""
    s = str(val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            # 台账 `YYYY-MM-DD HH:MM:SS` 默认北京时间 (UTC+8)，纯日期按 UTC 零点
            if len(s) > 10:
                dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
            else:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def select_cohort(closed_trades, cohort, *, created_after: Any = None) -> List[Dict[str, Any]]:
    """按 cohort 过滤平仓样本（各维度 AND）；有 `created_after` 时排除规则生效前开仓的历史单。"""
    insts = {str(i) for i in (cohort.get("insts") or [])}
    side = str(cohort.get("side") or "")
    causes = {str(c) for c in (cohort.get("exit_causes") or [])}
    after_ts = _parse_ts(created_after)
    out = []
    for row in closed_trades or []:
        if not isinstance(row, dict):
            continue
        if after_ts is not None:
            trade_ts = _parse_ts(row.get("open_time") or row.get("time"))
            if trade_ts is not None and trade_ts < after_ts:
                continue
        if insts and str(row.get("inst") or "") not in insts:
            continue
        if side and _side_of(row) != side:
            continue
        if causes and str(row.get("exit_cause") or "") not in causes:
            continue
        if _num(row.get("net_pnl")) is None:
            continue
        out.append(row)
    return out


def score_cohort(rows) -> Optional[Dict[str, Any]]:
    """用一组平仓样本打分（胜率 ＋ 期望值，按样本量向 50 分回归）。

    期望值口径：`每笔平均净利 ÷ 每笔平均绝对净利` ∈ [-1, 1] ——
    与金额绝对规模无关，故不同标的/不同保证金的心法可横向比较。
    """
    nets = [_num(r.get("net_pnl")) for r in rows]
    nets = [n for n in nets if n is not None]
    n = len(nets)
    if n <= 0:
        return None
    wins = sum(1 for x in nets if x > 0)
    win_rate = wins / n * 100.0
    total = sum(nets)
    avg_abs = sum(abs(x) for x in nets) / n
    expectancy_norm = (total / n / avg_abs) if avg_abs > 0 else 0.0

    raw = 50.0 + (win_rate - 50.0) * 0.5 + expectancy_norm * 30.0
    raw = max(0.0, min(100.0, raw))
    # 样本越少越不敢给极端分：恰好达标时只信一半偏离
    confidence = min(1.0, n / (2.0 * MIN_HEALTH_SAMPLE))
    health = 50.0 + (raw - 50.0) * confidence

    # 证据可观测性折价：人群样本大多是"仅价格"(PRICE_ONLY/NONE) 时，
    # 这条心法赖以成立的因子根本不可观测 ⇒ 得分偏离减半（低置信）。
    observable = sum(1 for r in rows
                     if str(r.get("snapshot_observability") or "") in ("DYNAMICS_OBSERVED", "PARTIAL"))
    low_confidence = bool(rows) and (observable / len(rows)) < 0.5
    if low_confidence:
        health = 50.0 + (health - 50.0) * 0.5

    return {
        "health_score": round(max(0.0, min(100.0, health)), 1),
        "raw_score": round(max(0.0, min(100.0, raw)), 1),
        "sample_size": n,
        "win_rate_pct": round(win_rate, 1),
        "net_pnl": round(total, 2),
        "expectancy_norm": round(expectancy_norm, 4),
        "low_confidence": low_confidence,
        "effective_ttl_days": 21 if (n >= 12 and health >= 75.0) else (4 if health < 58.0 else 10),
    }


def score_lesson_against_trades(rule_text, *, closed_trades, min_sample: int = MIN_HEALTH_SAMPLE,
                                created_at: Any = None) -> Optional[Dict[str, Any]]:
    """给一条心法算健康分；**证据不足返回 `None`**（调用方必须保留原分）。

    `None` 的三种情况：没有平仓样本、析不出任何 cohort、cohort 样本 < `min_sample`。
    这三种都**不是**"健康"或"不健康"，而是**未知** —— 因此绝不改分、更不归档。
    """
    rows = [r for r in closed_trades or [] if isinstance(r, dict)] if isinstance(
        closed_trades, (list, tuple)) else []
    if not rows:
        return None
    insts = {str(r.get("inst") or "") for r in rows if r.get("inst")}
    cohort = extract_cohort(rule_text, available_insts=insts)
    subset = select_cohort(rows, cohort, created_after=created_at)
    if len(subset) < max(1, int(min_sample or 1)):
        return None
    scored = score_cohort(subset)
    if not scored:
        return None
    scored["cohort"] = cohort
    scored["basis"] = _describe_basis(cohort)
    return scored


def _describe_basis(cohort) -> str:
    """把 cohort 说成人话，供面板与报告展示（"依据什么样本打的这个分"）。"""
    parts = []
    if cohort.get("insts"):
        parts.append("/".join(cohort["insts"]))
    if cohort.get("side"):
        parts.append("多头" if cohort["side"] == "long" else "空头")
    if cohort.get("exit_causes"):
        parts.append("＋".join(cohort["exit_causes"]))
    return "·".join(parts) if parts else "全样本"


def rank_key(item) -> tuple:
    """注入/展示排序键：按健康分降序，同分时按创建时间排序（缺失记为 0）。"""
    item = item if isinstance(item, dict) else {}
    health = _num(item.get("health_score"))
    return (
        health if health is not None else 0.0,
        str(item.get("created_at") or ""),
    )


def rank_lessons(lessons) -> List[Dict[str, Any]]:
    """按 `rank_key` 降序排好（`render_lessons` 与 `injection_report` 共用一份，
    避免两处排序逻辑漂移 —— 面板说注入了 A，提示词里却是 B）。"""
    return sorted([i for i in (lessons or []) if isinstance(i, dict)],
                  key=rank_key, reverse=True)


def decide_archive(item, scored) -> Tuple[bool, str]:
    """根据健康分与样本量决定是否归档（证据不足时不改变状态）。"""
    item = item if isinstance(item, dict) else {}
    if not scored:
        return False, "证据不足，不改变状态"
    if int(scored.get("sample_size") or 0) < ARCHIVE_MIN_SAMPLE:
        return False, f"样本 {scored.get('sample_size')} < {ARCHIVE_MIN_SAMPLE}，不改变状态"
    health = _num(scored.get("health_score"))
    if health is None:
        return False, "无健康分，不改变状态"
    raw_score = _num(scored.get("raw_score"))
    if health >= ARCHIVE_HEALTH_THRESHOLD or (raw_score is not None and raw_score >= ARCHIVE_HEALTH_THRESHOLD):
        return False, f"健康分 {health} ≥ {ARCHIVE_HEALTH_THRESHOLD}，保持启用"
    return True, (f"健康分 {health} < {ARCHIVE_HEALTH_THRESHOLD}（样本 "
                  f"{scored.get('sample_size')} 笔，依据 {scored.get('basis')}）："
                  "归档为停用存档，可人工复核恢复")


def refresh_lesson_health(lessons, *, closed_trades,
                          min_sample: int = MIN_HEALTH_SAMPLE,
                          trace_store: Any = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """重算全部心法健康度并给出归档决定（**纯函数**，不写盘）。

    返回 `(新列表, 变更明细)`。变更明细每条含
    `{id, action, old_health, new_health, sample_size, basis, reason}`，
    供审计日志与面板如实披露"谁的分变了、为什么、依据多少样本"。

    **绝不删除条目**：归档 = `enabled=False` ＋ `shield_status="archived"` ＋ 留痕字段。
    """
    updated: List[Dict[str, Any]] = []
    changes: List[Dict[str, Any]] = []
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    for item in lessons or []:
        if not isinstance(item, dict):
            continue
        fresh = copy.deepcopy(item)
        scored = score_lesson_against_trades(
            fresh.get("rule_text"), closed_trades=closed_trades, min_sample=min_sample,
            created_at=fresh.get("created_at"))
        if trace_store is not None and fresh.get("id"):
            try:
                from astra_backend.evolution.causal_lessons import evaluate_causal_lesson_impact

                causal = evaluate_causal_lesson_impact(
                    str(fresh["id"]),
                    trace_store=trace_store,
                    min_samples_per_arm=max(3, int(min_sample) // 2),
                )
                fresh["causal_impact"] = causal
                if causal.get("sufficient_evidence") and causal.get("expectancy_delta_r") is not None:
                    wr_t = float((causal.get("treated") or {}).get("win_rate_pct") or 50.0)
                    delta_r = float(causal["expectancy_delta_r"])
                    causal_score = round(max(0.0, min(100.0, 50.0 + (wr_t - 50.0) * 0.4 + delta_r * 20.0)), 1)
                    t_n = int((causal.get("treated") or {}).get("sample_size") or 0)
                    scored = {
                        "health_score": causal_score,
                        "raw_score": causal_score,
                        "sample_size": t_n,
                        "basis": f"causal_trace(treated={t_n},delta_r={delta_r:+.3f}R)",
                        "effective_ttl_days": 21 if (t_n >= 10 and causal_score >= 75.0) else (4 if causal_score < 58.0 else 10),
                    }
            except Exception:
                fresh.setdefault("causal_impact", None)
        if scored:
            old_health = _num(fresh.get("health_score"))
            fresh["health_score"] = scored["health_score"]
            fresh["sample_size"] = scored["sample_size"]
            fresh["health_basis"] = scored["basis"]
            fresh["health_scored_at"] = now_str
            # 健康弹性半衰期 + 试用期晋升：高分高样本延寿至 21d，低分缩至 4d；达 65 分且样本充足退出 probation
            if "effective_ttl_days" in scored:
                fresh["ttl_days"] = int(scored["effective_ttl_days"])
            if fresh.get("status") == "probation" and scored["health_score"] >= 65.0 and scored["sample_size"] >= 8:
                fresh["status"] = "active"
            elif fresh.get("enabled", True) and scored["health_score"] < 60.0 and scored["sample_size"] >= min_sample:
                fresh["status"] = "probation"
            if old_health is None or abs(old_health - scored["health_score"]) >= 0.05:
                changes.append({
                    "id": fresh.get("id"), "action": "rescore",
                    "old_health": old_health, "new_health": scored["health_score"],
                    "sample_size": scored["sample_size"], "basis": scored["basis"],
                    "reason": "按平仓证据重算",
                })
            should_archive, reason = decide_archive(fresh, scored)
            if should_archive and fresh.get("enabled", True):
                fresh["enabled"] = False
                fresh["shield_status"] = "archived"
                fresh["archived_at"] = now_str
                fresh["archived_reason"] = reason
                changes.append({
                    "id": fresh.get("id"), "action": "archive",
                    "old_health": old_health, "new_health": scored["health_score"],
                    "sample_size": scored["sample_size"], "basis": scored["basis"],
                    "reason": reason,
                })
        updated.append(fresh)

    return updated, changes
