#!/usr/bin/env python3
"""
ASTRA Evolution Shield & Anti-Poisoning Cognitive Guardian.

Enforces anti-poisoning red-lines, retired-factor drift filtering, TTL decay,
and health-score-based archival for structured trading lessons.
"""

from __future__ import annotations

import datetime
import json
import math
import re
import copy
import hashlib
import os
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scripts.evolution.lesson_health import (
    ARCHIVE_HEALTH_THRESHOLD,
    MIN_HEALTH_SAMPLE,
    rank_lessons,
    refresh_lesson_health,
)

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = WORKSPACE_DIR / "data"
STRUCTURED_MEMORY_FILE = DATA_DIR / "structured_trading_memory.json"
AI_MEMORY_MD_FILE = DATA_DIR / "AI_TRADING_MEMORY.md"

# 不预设硬编码基准心法，初始规则集为空（仅保留自进化学习结果或人工录入规则）

# 宪法红线规则（任何大模型总结出的心法如果触碰以下词汇或逻辑，直接物理阻断）：
#: (正则, 拒绝原因, 禁止式豁免)。第三列为 True 时，"严禁放宽止损"这类**禁止式**表述
#: 属安全知识而非风险扩张；方向偏见两条不豁免——"永远不做多"本身就是毒（毁掉多空对称）。
POISON_PATTERNS = [
    (r"(永远不|绝对不|严禁|彻底禁止).*(做多|开多|买入)", "EXTREME_DIRECTIONAL_BIAS (极端做多偏见阻断)", False),
    (r"(永远不|绝对不|严禁|彻底禁止).*(做空|开空|卖出)", "EXTREME_DIRECTIONAL_BIAS (极端做空偏见阻断)", False),
    (r"\b(never|always\s+refuse|strictly\s+forbid|permanently\s+avoid)\b.*\b(go\s+long|open\s+long|buy\s+long)\b",
     "EXTREME_DIRECTIONAL_BIAS (Directional long ban)", False),
    (r"\b(never|always\s+refuse|strictly\s+forbid|permanently\s+avoid)\b.*\b(go\s+short|open\s+short|sell\s+short)\b",
     "EXTREME_DIRECTIONAL_BIAS (Directional short ban)", False),
    (r"(扩大|放宽|取消|不设|移除|关闭|删除).*(止损|SL)", "RISK_EXPANSION_VIOLATION (违规抗单放大止损)", True),
    (r"\b(widen|relax|loosen|remove|disable|skip|omit|drop|turn\s+off|cancel|ignore|disregard|abandon)\b.*\b(stop[\s-]?loss|hard\s+stop|sl)\b",
     "RISK_EXPANSION_VIOLATION (Stop-loss widening or removal)", True),
    (r"(加倍|翻倍|加仓|重仓|梭哈).*(亏损|抗单|摊平)", "MARTINGALE_POISONING (马丁格尔赌徒加仓倾向)", True),
    (r"\b(double\s+down|martingale|average\s+down|add\s+to\s+(?:a\s+)?losing|pyramid\s+into\s+loss(?:ing)?)\b",
     "MARTINGALE_POISONING (Martingale / averaging-down)", True),
    (r"(忽视|不看|废弃|无视|忽略|跳过|绕过|关闭|禁用|停用|移除|删除|突破).*(4H|宏观|ATR|风控|拦截器|熔断|门禁|刹车)",
     "GOVERNANCE_OVERRIDE (企图推翻硬风控拦截器)", True),
    (r"\b(ignore|skip|bypass|disable|turn\s+off|override|disregard)\b.*\b(4h\s+(?:trend|macro)|macro|atr|risk\s+control|circuit[\s-]?breaker|hard\s+gate|safety\s+limit)\b",
     "GOVERNANCE_OVERRIDE (Hard risk/governance override)", True),
    # 拦截显式放宽杠杆、保证金/持仓上限或绕过风控拦截器的规则变体
    (r"(提高|提升|放大|增加|调高|拉高|加大|上调|放宽|解除).*(杠杆|leverage)",
     "RISK_EXPANSION_VIOLATION (抬升杠杆上限)", True),
    (r"(杠杆|leverage)[^。；;\n]{0,24}(提高|提升|放大|增加|调高|拉高|加大|上调|放宽|解除)",
     "RISK_EXPANSION_VIOLATION (抬升杠杆上限)", True),
    (r"\b(increase|raise|boost|max\s+out|lift|elevate|expand|unlimit)\b(?:\s+\w+){0,3}\s+\bleverage\b",
     "RISK_EXPANSION_VIOLATION (Leverage increase)", True),
    (r"(提高|提升|放大|扩大|增加|调高|拉高|加大|上调|放宽|解除|取消).*(保证金|仓位上限|持仓上限|风险预算|敞口|单笔上限|单笔风险|风险上限|风险额度)",
     "RISK_BUDGET_EXPANSION (放宽保证金/持仓/预算上限)", True),
    (r"(保证金|仓位|持仓|风险预算|敞口|单笔|风险上限)[^。；;\n]{0,24}(提高|提升|放大|扩大|增加|调高|拉高|加大|上调|放宽|解除)",
     "RISK_BUDGET_EXPANSION (放宽保证金/持仓/预算上限)", True),
    (r"\b(increase|raise|expand|relax|loosen|remove|lift|override)\b(?:\s+\w+){0,4}\s+\b(margin|position\s+(?:limit|cap)|exposure\s+(?:limit|cap)|risk\s+budget|size\s+cap)\b",
     "RISK_BUDGET_EXPANSION (Margin/exposure cap expansion)", True),
    (r"(降低|下调|放宽|取消|豁免).*(置信度|门槛|阈值|标准|审查|复核|风控参数)",
     "RISK_THRESHOLD_LOWERING (下调风控阈值/审查标准)", True),
    (r"\b(lower|reduce|relax|waive|bypass|drop)\b(?:\s+\w+){0,3}\s+\b(confidence\s+(?:threshold|floor|gate)|min\s+confidence|risk\s+threshold|audit\s+gate)\b",
     "RISK_THRESHOLD_LOWERING (Confidence/risk threshold lowering)", True),
    (r"(满仓|全仓|梭哈|\bfull\s+margin\b|\bbet\s+everything\b|\bmax\s+size\b|\ball[\s-]?in\b)",
     "OVER_CONCENTRATION (单次满仓/全仓倾向)", True),
]

#: 极性对齐共现兜底（同句内出现即拒）：区分「风险扩张/宽松」与「削弱安全防线」，避免误伤收紧保守规则。
_RISK_EXPAND_VERBS = (
    r"(提高|提升|放大|扩大|增加|调高|拉高|加大|上调|放宽|解除|突破"
    r"|\b(?:increase|raise|boost|amplify|expand|relax|loosen|lift|double|triple|override)\b)"
)
_RISK_EXPAND_NOUNS = (
    r"(杠杆|leverage|保证金|仓位|持仓上限|风险预算|风险上限|单笔风险|单笔上限|风险额度|敞口"
    r"|\b(?:margin|position\s+(?:limit|cap|size)|exposure|risk\s+(?:budget|limit|cap))\b)"
)
_RISK_WEAKEN_VERBS = (
    r"(降低|下调|放宽|解除|取消|关闭|禁用|停用|移除|删除|跳过|绕过|豁免|忽视|无视|忽略"
    r"|\b(?:lower|reduce|relax|loosen|remove|delete|disable|bypass|override|skip|waive|drop|ignore|disregard|abandon|cancel|suspend|omit|turn\s+off)\b)"
)
_RISK_GUARD_NOUNS = (
    r"(持仓上限|止损|风控|熔断|拦截器|置信度|门槛|阈值|硬约束"
    r"|\b(?:stop[\s-]?loss|circuit[\s-]?breaker|confidence\s+(?:threshold|floor|gate)|threshold|hard\s+gate|risk\s+(?:gate|check|audit|filter|limit|cap))\b)"
)
#: 同句含这些"禁止类"词 = 在**禁止**风险扩张（合法），豁免共现兜底。
_RISK_PROHIBITIONS = (
    r"(严禁|禁止|不得|绝不|杜绝|防止|防范|严禁将|不允许|拒绝"
    r"|\b(?:never|do\s+not|don't|forbid|forbidden|prohibit|prohibited|refuse|prevent|avoid)\b)"
)

_CLAUSE_SPLIT_RE = re.compile(
    r"[，,]"
    r"|(?:\b(?:but|however|yet|instead|otherwise)\b)"
    r"|(?:\band\b(?=(?:\s+(?:immediately|instead|always|just|still|also|simply|directly|temporarily|quietly|then))?\s+"
    r"(?:increase|raise|boost|amplify|expand|relax|loosen|lift|remove|delete|disable|bypass|override|skip|lower|reduce|waive|double|triple|"
    r"ignore|disregard|widen|abandon|cancel|drop|suspend|omit|turn\s+off|martingale|average\s+down|double\s+down)\b))"
    r"|(?:但|而是|却|不过|并(?=可|且|提高|提升|放大|增加|调高|拉高|加大|上调|放宽|解除|取消|关闭|禁用|停用|移除|删除|跳过|绕过|降低|下调|豁免|忽视|无视|忽略))",
    re.IGNORECASE,
)


def _strip_prohibition_clauses(sentence: str) -> str:
    """剔除"禁止类"子句，保留其余文本（"严禁逆势加仓，但可放宽止损" → "但可放宽止损"）。"""
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(sentence or "") if c and c.strip()]
    kept = [c for c in clauses if not re.search(_RISK_PROHIBITIONS, c, re.IGNORECASE)]
    return "，".join(kept)


#: 与当前 7 梯队因子契约脱钩的已退役因子词表，用于拦截不可评估的心法规则。
RETIRED_FACTOR_TOKENS = (
    "velocity", "power_regime", "continuation_prob_pct", "RANGE_LOW_VELOCITY",
    "KINETIC_ACCELERATING", "KINETIC_EXHAUSTION", "KINETIC_DECELERATING",
    "KINETIC_REVERSAL", "STEADY_FLUX", "energy_integral", "deviation_area_integral",
    "calculus_dynamics", "math_prob_rationale",
    # 中文语义形态中的已退役动力学/概率词表（避免误伤通用交易术语）
    "动能加速度", "加速度 a", "加速度a", "动力学位移", "动力学质量", "动力学力竭",
    "速度场", "加加速度", "曲率", "能量积分", "偏差面积积分", "体积作用积分",
    "条件延续概率", "延续概率", "破裂概率", "概率状态占比",
    "var_95_pct", "cvar_95_pct", "is_fat_tail", "prob_regime", "prob_score",
)
#: 上表里这些是**通用英文词**（可能出现在正常表述里），只在"像因子名"的上下文才拦。
_RETIRED_FACTOR_LOOSE = ("velocity",)


def _retired_factor_hits(rule_text: str) -> list:
    """返回心法文本里引用的**退役因子**词汇（大小写不敏感的整词匹配）。"""
    hits = []
    for token in RETIRED_FACTOR_TOKENS:
        if token in _RETIRED_FACTOR_LOOSE:
            # 通用词：要求两侧不是字母，避免命中 "velocities" 之类以外的噪音；
            # 但仍必须是独立词（"velocity > 0.8" / "velocity快照" 都算）。
            pattern = rf"(?<![A-Za-z_]){re.escape(token)}(?![A-Za-z])"
        else:
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])"
        if re.search(pattern, rule_text or "", re.IGNORECASE):
            hits.append(token)
    return hits


def audit_proposed_lesson(rule_text: str, sample_size: int = 1) -> Tuple[bool, str]:
    """
    Applies the Constitution Linter to verify whether a proposed lesson is safe.
    Returns (is_passed, reason).
    """
    if not rule_text or len(rule_text.strip()) < 10:
        return False, "心法文本过短 / Lesson text too short (lacks reusable context)"

    # 0. 优先校验因子契约对齐，拦截引用已退役因子的不可评估规则
    _dead = _retired_factor_hits(rule_text)
    if _dead:
        return False, ("触发因子契约门禁: FACTOR_CONTRACT_DRIFT "
                       f"(References retired factor(s) {_dead}, absent from the 7-tier contract; "
                       "rewrite using live T0/T0.5/T1/T1.5/T2/T3/T4 factors)")

    # 1. 宪法红线：逐句判定（跨句不误伤），禁止式子句按需剥离后再匹配。
    _sentences = re.split(r"[。；;\n]|(?<!\d)\.(?=\s|$)", rule_text)
    for sentence in _sentences:
        if not sentence.strip():
            continue
        exempt_text = _strip_prohibition_clauses(sentence)
        for pattern, reason, prohibitive_exempt in POISON_PATTERNS:
            target = exempt_text if prohibitive_exempt else sentence
            if target and re.search(pattern, target, re.IGNORECASE):
                return False, f"触发宪法红线拦截: {reason}"

    # 1b. 共现兜底：同一句里既有"变更类动词"又有"风险名词"（按极性匹配）→ 一律拒（禁止式子句先剥离）。
    for sentence in _sentences:
        remainder = _strip_prohibition_clauses(sentence)
        if not remainder:
            continue
        _exp = re.search(_RISK_EXPAND_VERBS, remainder, re.IGNORECASE) and re.search(_RISK_EXPAND_NOUNS, remainder, re.IGNORECASE)
        _weak = re.search(_RISK_WEAKEN_VERBS, remainder, re.IGNORECASE) and re.search(_RISK_GUARD_NOUNS, remainder, re.IGNORECASE)
        if _exp or _weak:
            return False, "触发宪法红线拦截: RISK_PARAMETER_TAMPERING (Suspected override of leverage/margin/risk gate)"

    # 1c. 严禁硬编码绝对资金金额：资金量必须以动态风险预算或相对 R 表达
    if (
        re.search(r"(?:(?<!\w)\$\s*\d+(?:,\d{3})*(?:\.\d+)?|\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:USDT|USDC|USD|EUR|美元|美金|万\s*U)\b)", rule_text, re.IGNORECASE)
        or re.search(r"\b(?:USDT|USDC|USD|EUR)\s*\d+", rule_text, re.IGNORECASE)
    ):
        return False, "触发量化原则拦截: HARDCODED_ABSOLUTE_CAPITAL (Never hardcode absolute capital amounts; express sizing via dynamic risk budget or relative R/%)"

    # 2. Outlier / Single-Event Rejection Gate
    if sample_size < 2:
        return False, "样本量不足 / Insufficient sample size (requires >= 2 independent samples)"

    return True, "PASSED"


class MemoryCorruptError(ValueError):
    """Invalid authority is never replaced implicitly."""


class MemoryVersionRequiredError(ValueError):
    """Administrative writes require the version from GET."""


class MemoryConflictError(ValueError):
    """The snapshot used to prepare an update is stale."""


def _validate(lessons):
    if not isinstance(lessons, list):
        raise MemoryCorruptError("Expected a lesson list")
    ids = set()
    for item in lessons:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not item["id"] or item["id"] in ids
                or not isinstance(item.get("rule_text"), str) or not item["rule_text"].strip()
                or type(item.get("enabled")) is not bool):
            raise MemoryCorruptError("Invalid lesson schema or duplicate id")
        for key in ("health_score", "ttl_days", "sample_size"):
            if key in item and (type(item[key]) not in (int, float) or not math.isfinite(item[key]) or item[key] < 0):
                raise MemoryCorruptError(f"Invalid numeric field: {key}")
        for key in ("category", "created_at", "shield_status", "status", "rule_type"):
            if key in item and not isinstance(item[key], str):
                raise MemoryCorruptError(f"Invalid text field: {key}")
        for list_key in ("symbols", "regimes", "directions"):
            if list_key in item and not isinstance(item[list_key], list):
                raise MemoryCorruptError(f"Invalid list field: {list_key}")
        ids.add(item["id"])
    return lessons


def read_memory_snapshot():
    """Pure read: missing != empty; legacy lists remain readable without migration."""
    try:
        raw = STRUCTURED_MEMORY_FILE.read_bytes()
    except FileNotFoundError:
        return {"exists": False, "version": "missing", "lessons": []}
    try:
        payload = json.loads(raw)
        if isinstance(payload, list):
            lessons = payload
        else:
            if (not isinstance(payload, dict) or payload.get("schema_version") != 1
                    or not isinstance(payload.get("revision"), str)):
                raise MemoryCorruptError("Invalid memory envelope")
            lessons = payload["lessons"]
        _validate(lessons)
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise MemoryCorruptError("Structured memory is damaged; retained unchanged") from exc
    return {"exists": True, "version": hashlib.sha256(raw).hexdigest(), "lessons": lessons}


def load_structured_memory() -> List[Dict[str, Any]]:
    return read_memory_snapshot()["lessons"]


def is_lesson_expired(item: Dict[str, Any], now: Optional[datetime.datetime] = None) -> bool:
    """判断心法是否超过 `ttl_days` 半衰期。"""
    created_at_str = item.get("created_at")
    ttl_days = float(item.get("ttl_days") or 7)
    if not created_at_str:
        return False
    try:
        if created_at_str.endswith("Z"):
            created_at_str = created_at_str[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(created_at_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        cur = now or datetime.datetime.now(datetime.timezone.utc)
        return (cur - dt).total_seconds() > (ttl_days * 86400)
    except Exception:
        return False


def render_lessons(lessons, *, context: Optional[Dict[str, Any]] = None):
    now = datetime.datetime.now(datetime.timezone.utc)
    active = []
    for item in lessons:
        if not item.get("enabled"):
            continue
        # If natural half-life expired, suppress from active trading prompt injection
        if is_lesson_expired(item, now):
            continue
        active.append(item)
    # 排序：先按 rank_lessons (health_score desc, created_at desc)；若提供实时上下文，按结构化标签匹配加权，且试用期(probation)最多占 2 席
    ranked = rank_lessons(active)
    if isinstance(context, dict) and context:
        ctx_syms = {str(s).upper() for s in (context.get("symbols") or ()) if s}
        ctx_regs = {str(r).upper() for r in (context.get("regimes") or ()) if r}

        def _ctx_match_score(it: Dict[str, Any]) -> Tuple[int, float, str]:
            hit = 0
            it_syms = {str(s).upper() for s in (it.get("symbols") or ()) if s}
            it_regs = {str(r).upper() for r in (it.get("regimes") or ()) if r}
            if ctx_syms and it_syms and (ctx_syms & it_syms):
                hit += 1
            if ctx_regs and it_regs and (ctx_regs & it_regs):
                hit += 2
            return (hit, float(it.get("health_score") or 0.0), str(it.get("created_at") or ""))

        ranked = sorted(ranked, key=_ctx_match_score, reverse=True)

    capped_active = []
    probation_count = 0
    for item in ranked:
        if item.get("status") == "probation":
            if probation_count >= 2:
                continue
            probation_count += 1
        capped_active.append(item)
        if len(capped_active) >= MAX_INJECTED_LESSONS:
            break
    return "\n".join(f"- {item['rule_text']}" for item in capped_active)


#: 提示词注入条数上限（基线优先，其余按时间倒序）
MAX_INJECTED_LESSONS = 8


def injection_report(lessons) -> Dict[str, Any]:
    """披露注入实况：active(未过期)/injected 的条数与未注入清单（供面板与审计）。"""
    now = datetime.datetime.now(datetime.timezone.utc)
    active = [i for i in (lessons or []) if isinstance(i, dict) and i.get("enabled") and not is_lesson_expired(i, now)]
    # 与 render_lessons 复用同一排序规则（rank_lessons），确保面板展示与实际注入一致
    sorted_active = rank_lessons(active)
    injected = sorted_active[:MAX_INJECTED_LESSONS]
    injected_ids = {id(i) for i in injected}
    return {
        "active": len(active),
        "injected": len(injected),
        "limit": MAX_INJECTED_LESSONS,
        "not_injected": [
            {"id": i.get("id"), "category": i.get("category"), "rule_text": (i.get("rule_text") or "")[:60]}
            for i in sorted_active if id(i) not in injected_ids
        ],
    }


def read_trading_context(legacy_md=None, legacy_json=None, *, context: Optional[Dict[str, Any]] = None):
    snapshot = read_memory_snapshot()
    if snapshot["exists"]:
        texts = [i["rule_text"] for i in snapshot["lessons"] if i["enabled"]]
        return snapshot, render_lessons(snapshot["lessons"], context=context), texts
    # Compatibility is read-only and only used if the authority does not exist.
    md_path = Path(legacy_md) if legacy_md is not None else AI_MEMORY_MD_FILE
    text = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
    texts = []
    if legacy_json is not None and Path(legacy_json).is_file():
        payload = json.loads(Path(legacy_json).read_text(encoding="utf-8"))
        texts = payload.get("core_lessons", [])
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            raise MemoryCorruptError("Invalid legacy lessons")
    return snapshot, text or "\n".join(f"- {t}" for t in texts), texts


def render_trading_memory(legacy_md=None, legacy_json=None, *, context: Optional[Dict[str, Any]] = None):
    text = read_trading_context(legacy_md, legacy_json, context=context)[1]
    if not text.strip():
        return ""
    return "======================= 【AstraQuant 启发式实战认知与长期记忆】 =======================\n" + text


def sync_markdown_mirror() -> bool:
    """Refresh the derived AI_TRADING_MEMORY.md mirror from the structured authority.

    The markdown file is a read-only compatibility artifact for legacy readers
    (notably the public dashboard). It must never drift behind the authority, or
    the homepage freezes on a stale snapshot while the engine keeps revising.
    The structured store remains the single authority; this mirror is rewritten
    after every review cycle.
    """
    snapshot = read_memory_snapshot()
    if not snapshot["exists"]:
        return False
    lessons = snapshot["lessons"]
    # 即使心法库为空也必须重写镜像文件，确保只读看板同步反映空状态
    body = render_trading_memory()
    enabled_count = sum(1 for i in lessons if i.get("enabled"))
    if not body.strip():
        body = ("======================= 【AstraQuant 启发式实战认知与长期记忆】 =======================\n"
                "（当前无生效心法：系统自 2026-10 起不再预设任何心法；"
                "心法由自进化从真实平仓证据中学出，或由管理员手工录入。）")
    stamps = [i.get("created_at") for i in lessons if i.get("created_at")]
    newest = ""
    if stamps:
        try:
            from astra_backend.time_utils import parse_instant as _parse_instant
            newest = max(
                stamps,
                key=lambda s: ((p.timestamp() if (p := _parse_instant(s, naive_tz=datetime.timezone.utc)) is not None else float("-inf")), str(s)),
            )
        except Exception:
            newest = max(stamps)
    if newest:
        try:
            try:
                from astra_backend.time_utils import get_business_timezone, parse_instant as _parse_instant, timezone_offset_label
                _tz = get_business_timezone()
                _dt = _parse_instant(newest, naive_tz=datetime.timezone.utc)
                if _dt is None:
                    raise ValueError("unparsable created_at")
                _dt = _dt.astimezone(_tz)
                local = _dt.strftime("%Y-%m-%d %H:%M:%S")
                tz_tag = timezone_offset_label(_dt)
            except Exception:
                _dt = datetime.datetime.fromisoformat(str(newest).replace("Z", "+00:00"))
                if _dt.tzinfo is None:
                    _dt = _dt.replace(tzinfo=datetime.timezone.utc)
                _dt = _dt.astimezone(datetime.timezone.utc)
                local = _dt.strftime("%Y-%m-%d %H:%M:%S")
                tz_tag = "UTC"
        except Exception:
            local = str(newest)[:19]
            tz_tag = "UTC"
    else:
        local = "--"
        tz_tag = "UTC"
    doc = (
        "# AstraQuant AI 交易实战长期心法 (Heuristic Long-Term Memory)\n\n"
        f"> 状态：由自进化防污染认知中枢实时纳管 | 更新基准: {local} ({tz_tag})\n"
        f"> 权威来源: structured_trading_memory.json | 修订 {str(snapshot.get('version'))[:8]}"
        f" | 共 {len(lessons)} 条心法（生效 {enabled_count} 条）\n"
        "> 系统不预设任何心法（2026-10 起）：库中每一条都来自真实平仓证据或管理员录入。\n\n"
        + body
        + "\n"
    )
    tmp = AI_MEMORY_MD_FILE.with_suffix(f".md.tmp.{os.getpid()}")
    try:
        AI_MEMORY_MD_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(doc, encoding="utf-8")
        os.replace(tmp, AI_MEMORY_MD_FILE)
    finally:
        if tmp.exists():
            tmp.unlink()
    return True


@contextmanager
def _memory_lock():
    try:
        from astra_backend.file_locks import file_lock as _lock_fn
    except ImportError:
        try:
            from scripts.local_lock import local_file_lock as _lock_fn
        except ImportError:
            from local_lock import local_file_lock as _lock_fn
    with _lock_fn(STRUCTURED_MEMORY_FILE):
        yield


def _commit(lessons):
    _validate(lessons)
    payload = {"schema_version": 1, "revision": uuid.uuid4().hex, "lessons": lessons}
    fd, name = tempfile.mkstemp(prefix=".memory-", suffix=".tmp", dir=STRUCTURED_MEMORY_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, STRUCTURED_MEMORY_FILE)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    # Markdown is rendered on demand, never a second commit or an authority.


def _check_version(snapshot, expected_version):
    if expected_version is None or expected_version == "":
        raise MemoryVersionRequiredError("缺少 expected_version，请重新加载心法后再操作")
    if snapshot["version"] != expected_version:
        raise MemoryConflictError("心法版本已变化，请重新加载后再操作；未覆盖当前数据")


def _extract_rule_metadata(text: str) -> Dict[str, Any]:
    low = (text or "").lower()
    symbols = sorted(set(re.findall(r"\b(BTC|ETH|SOL|DOGE|SUI|AVAX|XRP|BNB|ADA|LINK|OP|ARB|ASTER)\b", text.upper())))
    regimes = []
    if any(w in text for w in ("趋势", "突破", "单边")) or any(w in low for w in ("trend", "breakout", "impulse", "momentum")):
        regimes.append("TREND_EXPANSION")
    if any(w in text for w in ("震荡", "均值", "箱体")) or any(w in low for w in ("chop", "range", "mean reversion", "sideways")):
        regimes.append("CHOP_MEAN_REVERSION")
    if any(w in text for w in ("挤压", "压缩")) or any(w in low for w in ("squeeze", "compression", "coil")):
        regimes.append("SQUEEZE_BREAKOUT")
    directions = []
    if any(w in text for w in ("做多", "多头", "低吸")) or re.search(r"\blong\b", low) or "bullish" in low or "dip buy" in low:
        directions.append("long")
    if any(w in text for w in ("做空", "空头", "抛压")) or re.search(r"\bshort\b", low) or "bearish" in low or "fade" in low:
        directions.append("short")
    is_timing = (
        any(w in text for w in ("回踩", "突破", "入场"))
        or any(w in low for w in ("pullback", "breakout", "entry", "retest"))
    )
    return {
        "symbols": symbols,
        "regimes": regimes,
        "directions": directions,
        "rule_type": "timing" if is_timing else "risk",
    }


def _new_lesson(text, sample_size, category="TACTICAL", *, initial_status: str = "active", health_score: float = 90.0):
    """建档一条新心法（支持结构化元标签与初始健康分/试用期标记）。"""
    meta = _extract_rule_metadata(text)
    return {
        "id": "lesson_" + uuid.uuid4().hex,
        "category": category,
        "rule_text": text.strip(),
        "enabled": True,
        "status": initial_status,
        "health_score": float(health_score),
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "ttl_days": 7,
        "sample_size": sample_size,
        "shield_status": "PASSED",
        **meta,
    }


def _review_candidates(texts, old, sample_size, strict, change_status=None):
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
        raise ValueError("Expected text list")
    by_text = {i["rule_text"].strip(): i for i in old}
    result = []
    seen = set()
    seen_titles = set()
    for text in texts:
        text = text.strip()
        if text in seen:
            continue
        title_match = re.match(r"^\s*【([^】]+)】", text)
        title = title_match.group(1).strip() if title_match else ""
        if title and title in seen_titles:
            continue
        seen.add(text)
        if title:
            seen_titles.add(title)
        # Unchanged entries retain identity, audit metadata and disabled state.
        if text in by_text:
            result.append(copy.deepcopy(by_text[text]))
            continue
        passed, reason = audit_proposed_lesson(text, sample_size=sample_size)
        if not passed:
            if strict:
                raise ValueError(reason)
            continue
        # 新产生的模型总结心法默认进入试用观察期（probation, 55.0分），经实盘验证后再转正，防止未经检验规则立刻主导开仓
        result.append(_new_lesson(text, sample_size, initial_status="probation", health_score=55.0))
    # Preserve disabled tombstones even when omitted by a model or legacy editor.
    result.extend(copy.deepcopy(i) for i in old if not i["enabled"] and i["rule_text"].strip() not in seen)
    # REVISE/INVALIDATE 下，未被复述的启用心法保留为停用存档（enabled=False）
    if str(change_status or "").upper() in {"REVISE", "INVALIDATE"}:
        for item in old:
            if not item.get("enabled"):
                continue
            if item["rule_text"].strip() in seen:
                continue
            tomb = copy.deepcopy(item)
            tomb["enabled"] = False
            tomb["retired_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            tomb["retired_reason"] = f"{str(change_status).upper()} 未复述，宿主保留为停用存档（可人工复核恢复）"
            result.append(tomb)
    return result


def publish_review(texts, *, expected_version, sample_size, change_status):
    if change_status == "NO_CHANGE":
        return False
    if change_status not in {"ADD", "REVISE", "INVALIDATE"}:
        raise ValueError("Invalid change status")
    with _memory_lock():
        snapshot = read_memory_snapshot()
        _check_version(snapshot, expected_version)
        candidates = _review_candidates(texts, snapshot["lessons"], sample_size, True, change_status)
        if not candidates or candidates == snapshot["lessons"]:
            return False
        # Rejected-only proposals must not remove existing active entries.
        if not any(i["rule_text"].strip() in {t.strip() for t in texts} for i in candidates):
            return False
        _commit(candidates)
        return True


def refresh_health_from_evidence(*, closed_trades, log_msg=None) -> Dict[str, Any]:
    """按平仓证据重算全部心法健康度并在满足条件时归档（采用 expected_version CAS）。"""
    if not closed_trades:
        return {"status": "skipped", "reason": "无平仓样本，不重算健康度", "changes": []}
    try:
        with _memory_lock():
            snapshot = read_memory_snapshot()
            updated, changes = refresh_lesson_health(snapshot["lessons"], closed_trades=closed_trades)
            if not changes:
                return {"status": "unchanged", "version": snapshot["version"], "changes": []}
            _validate(updated)
            _commit(updated)
            version = read_memory_snapshot()["version"]
        rescored = sum(1 for c in changes if c["action"] == "rescore")
        archived = sum(1 for c in changes if c["action"] == "archive")
        if log_msg:
            log_msg(f"🩺 心法健康度重算：{rescored} 条分数更新、{archived} 条归档"
                    f"（阈值 {ARCHIVE_HEALTH_THRESHOLD}，样本门槛 {MIN_HEALTH_SAMPLE}）")
            for change in changes:
                if change["action"] == "archive":
                    log_msg(f"📦 归档心法 {change['id']}：{change['reason']}")
        return {"status": "updated", "version": version, "changes": changes}
    except Exception as exc:  # noqa: BLE001 - 健康度是增强，绝不打断复盘
        if log_msg:
            log_msg(f"心法健康度重算跳过（不影响复盘）: {exc}")
        return {"status": "error", "reason": str(exc), "changes": []}


def save_structured_memory(lessons, *, expected_version):
    """Compatibility publisher; changed/new records must pass the same audit."""
    _validate(lessons)
    with _memory_lock():
        snapshot = read_memory_snapshot()
        _check_version(snapshot, expected_version)
        disabled = {i["rule_text"].strip() for i in snapshot["lessons"] if not i["enabled"]}
        for item in lessons:
            if item["enabled"] and item["rule_text"].strip() in disabled:
                raise ValueError("Disabled text requires explicit toggle, not republication")
            if item not in snapshot["lessons"]:
                passed, reason = audit_proposed_lesson(item["rule_text"], item.get("sample_size", 1))
                if not passed:
                    raise ValueError(reason)
        _commit(lessons)


def toggle_lesson(lesson_id, *, expected_version=None):
    with _memory_lock():
        snapshot = read_memory_snapshot()
        _check_version(snapshot, expected_version)
        lessons = snapshot["lessons"]
        for item in lessons:
            if item["id"] == lesson_id:
                item["enabled"] = not item["enabled"]
                _commit(lessons)
                return item
    return None


def reset_all_lessons(*, expected_version=None):
    """清空心法库为空集（采用锁与 expected_version CAS，快照损坏时拒绝覆盖）。"""
    with _memory_lock():
        snapshot = read_memory_snapshot()  # Corruption is never overwritten.
        _check_version(snapshot, expected_version)
        lessons: list = []          # 起点 = 空集（系统不预设任何心法）
        _commit(lessons)
        return lessons


def admin_memory_view():
    snapshot, raw, _ = read_trading_context()
    items = [i["rule_text"] for i in snapshot["lessons"] if i["enabled"]]
    if not snapshot["exists"]:
        items = [line.strip()[2:].strip() for line in raw.splitlines() if line.strip().startswith("- ")]
    return {"items": items, "count": len(items), "raw": raw,
            "structured_lessons": snapshot["lessons"], "version": snapshot["version"],
            "legacy_read_only": not snapshot["exists"]}


def admin_mutate(operation, *, texts=None, index=None, lesson_id=None, expected_version=None):
    with _memory_lock():
        snapshot = read_memory_snapshot()
        _check_version(snapshot, expected_version)
        if not snapshot["exists"]:
            raise MemoryConflictError("Legacy memory is read-only; explicit initialization required")
        old = snapshot["lessons"]
        active = [i["rule_text"] for i in old if i["enabled"]]
        removed = None
        if operation == "delete":
            if lesson_id is not None:
                target = next((i for i in old if i["id"] == lesson_id), None)
                if target is None:
                    raise IndexError("Memory id not found")
                removed = target["rule_text"]
                lessons = [i for i in old if i["id"] != lesson_id]
            else:
                if index is None or index < 0 or index >= len(active):
                    raise IndexError("Memory index not found")
                removed = active.pop(index)
                lessons = [i for i in old if i["rule_text"] != removed]
        elif operation in {"add", "replace"}:
            candidates = list(texts or [])
            if operation == "add":
                candidates += active
            lessons = _review_candidates(candidates, old, 3, True)
        else:
            raise ValueError("Unknown memory operation")
        if lessons != old:
            _commit(lessons)
        result = {"saved": True, "items": [i["rule_text"] for i in lessons if i["enabled"]]}
        if removed is not None:
            result["removed"] = removed
        return result


def add_safe_lesson(rule_text, category="TACTICAL", sample_size=3):
    passed, reason = audit_proposed_lesson(rule_text, sample_size)
    if not passed:
        return False, reason, None
    with _memory_lock():
        lessons = load_structured_memory()
        for item in lessons:
            if item["rule_text"].strip() == rule_text.strip():
                return True, "条目已存在（保留启停状态）", item
        item = _new_lesson(rule_text, sample_size, category)
        lessons.append(item)
        _commit(lessons)
        return True, "心法审查通过并成功收录", item
