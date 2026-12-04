"""CIO 终审输出的 adopted_role 归一化（纯函数，无门面状态依赖）。

规则：非空且非 "none" 时原样保留；为空且 action == "WAIT" 时归为 "REJECT_ALL"；
其余从 reasoning 文本按 trader_keys 顺序匹配首个角色别名。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

__all__ = ["build_alias_candidates", "resolve_adopted_role"]

#: 否定/驳回前缀：先剥离「驳回/否决/拒绝/不采纳 + 别名」片段，防止先序子串扫描把驳回对象当成采纳对象。
_NEGATION_RE = re.compile(
    r"(?:驳回|否决|拒绝|不采纳|未采纳|淘汰|放弃|reject(?:ed|ing)?|dismiss(?:ed)?|override[sd]?)"
    r"\s*(?:[:：]?\s*)(?:trader_[a-z_]+|交易员\s*[A-Za-z]|Trader\s+[A-Za-z]|稳健型|动能型|量化型)",
    re.IGNORECASE,
)

#: role_id 关键字 → 追加的别名（中文/英文/风格名）。
#: 顺序即 `reasoning` 文本反查时的试探顺序；键之间是互斥的（`if/elif` 语义）。
ROLE_KEYWORD_ALIASES: Dict[str, List[str]] = {
    "trend": ["交易员 A", "交易员A", "Trader A", "trader a", "稳健型"],
    "momentum": ["交易员 B", "交易员B", "Trader B", "trader b", "动能型"],
    "quant": ["交易员 C", "交易员C", "Trader C", "trader c", "量化型"],
}


def build_alias_candidates(role_key: str, role_name: str) -> List[str]:
    """某个交易员的别名候选：`[role_key, role_name]` + 按关键字追加的一支。

    **`if/elif` 链**：`trend`/`momentum`/`quant` 只命中第一个匹配的分支。
    role_id 里同时含多个关键字时（如 `trader_trend_quant`）只追加 `trend` 那一支 ——
    原样保留的既有行为。
    """
    candidates = [role_key, role_name]
    for keyword, aliases in ROLE_KEYWORD_ALIASES.items():
        if keyword in role_key:
            candidates.extend(aliases)
            break
    return candidates


def resolve_adopted_role(dec: Dict[str, Any], roles: Dict[str, Any],
                         trader_keys: List[str]) -> Optional[str]:
    """从单条决策里解析 `adopted_role`（不修改入参）。

    `roles` 形如 `{role_key: {"name": ...}}`；`trader_keys` 的顺序决定
    多个候选同时命中时谁赢（靠前者胜）。
    """
    act = str(dec.get("action", "")).upper()
    ar = dec.get("adopted_role")
    if ar is None or str(ar).strip() == "" or str(ar).strip().lower() == "none":
        if act == "WAIT":
            return "REJECT_ALL"
        # Attempt to resolve from reasoning text (strip explicit rejection clauses first)
        reasoning_text = _NEGATION_RE.sub(" ", str(dec.get("reasoning", "")))
        for r_k in trader_keys:
            r_name = roles.get(r_k, {}).get("name", "")
            for alias in build_alias_candidates(r_k, r_name):
                if alias and alias.lower() in reasoning_text.lower():
                    return r_k
        return None
    return str(ar).strip()


def normalize_decisions(decisions: Dict[str, Any], roles: Dict[str, Any],
                        trader_keys: List[str]) -> Dict[str, Any]:
    """对 `decisions` 里每个标的的 dict 决策原地写入归一化后的 `adopted_role`。

    - 非 dict 的决策项**原样跳过**；
    - 返回入参本身（与门面原有的"原地改"语义一致）。
    """
    for _sym, dec in decisions.items():
        if isinstance(dec, dict):
            dec["adopted_role"] = resolve_adopted_role(dec, roles, trader_keys)
    return decisions


def process_brain_output(brain_output: Dict[str, Any], roles: Dict[str, Any],
                         trader_keys: List[str]) -> None:
    """门面调用的入口：只在 `brain_output["decisions"]` 是 dict 时归一化。"""
    decisions = brain_output.get("decisions")
    if isinstance(decisions, dict):
        normalize_decisions(decisions, roles, trader_keys)
