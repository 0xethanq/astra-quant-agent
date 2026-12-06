"""Multi-regime PortfolioPlanV2 contract, cost/RR validator, and repair prompt helpers."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "PORTFOLIO_V2_SCHEMA_VERSION",
    "PLAYBOOKS",
    "EXECUTION_STYLES",
    "POSITION_ACTIONS_V2",
    "PORTFOLIO_PLAN_V2_JSON_SCHEMA",
    "estimate_round_trip_cost_pct",
    "compute_net_rr_and_edge_multiple",
    "derive_compliant_leverage_and_margin",
    "validate_and_normalize_portfolio_plan_v2",
    "build_validation_repair_prompt",
    "build_v2_system_addendum",
]

PORTFOLIO_V2_SCHEMA_VERSION = "llm_portfolio_v2"

PLAYBOOKS = (
    "trend_continuation",
    "squeeze_breakout",
    "shock_continuation",
    "shock_reclaim_reversal",
    "wide_range_repricing",
)

EXECUTION_STYLES = (
    "market_ioc",
    "pullback_limit",
    "post_only_maker",
)

POSITION_ACTIONS_V2 = (
    "HOLD",
    "CLOSE_MARKET",
    "REDUCE_PARTIAL",
    "UPDATE_SL",
    "UPDATE_TP",
    "UPDATE_SL_TP",
)

PORTFOLIO_PLAN_V2_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": [
        "schema_version",
        "macro_assessment",
        "regime_conflicts",
        "position_management",
        "pending_orders_management",
        "decisions",
    ],
    "properties": {
        "schema_version": {"type": "string"},
        "macro_assessment": {"type": "string"},
        "regime_conflicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "instId": {"type": "string"},
                    "continuation_case": {"type": "string"},
                    "reversal_case": {"type": "string"},
                    "decisive_evidence": {"type": "string"},
                    "flip_trigger": {"type": "string"},
                },
            },
        },
        "position_management": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["instId", "action"],
                "properties": {
                    "instId": {"type": "string"},
                    "action": {"type": "string", "enum": list(POSITION_ACTIONS_V2)},
                    "reduce_pct": {"type": "number"},
                    "suggested_sl_price": {"type": "number"},
                    "suggested_tp1_price": {"type": "number"},
                    "suggested_tp2_price": {"type": "number"},
                    "confidence": {"type": "number"},
                    "reversal_watch": {"type": "boolean"},
                    "invalidation_triggered": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
            },
        },
        "pending_orders_management": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["ordId", "instId", "action"],
                "properties": {
                    "ordId": {"type": "string"},
                    "instId": {"type": "string"},
                    "action": {"type": "string", "enum": ["KEEP", "CANCEL"]},
                    "reason": {"type": "string"},
                },
            },
        },
        "decisions": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "required": ["action", "confidence"],
                "properties": {
                    "action": {"type": "string", "enum": ["BUY_LONG", "SELL_SHORT", "WAIT"]},
                    "playbook": {"type": "string", "enum": list(PLAYBOOKS)},
                    "portfolio_rank": {"type": "integer"},
                    "risk_weight_r": {"type": "number"},
                    "execution_style": {"type": "string", "enum": list(EXECUTION_STYLES)},
                    "confidence": {"type": "number"},
                    "entry_price": {"type": "number"},
                    "stop_loss_price": {"type": "number"},
                    "take_profit_price": {"type": "number"},
                    "thesis_card": {"type": "object"},
                    "evidence_refs": {"type": "array", "items": {"type": "string"}},
                    "summary_reason": {"type": "string"},
                    "market_structure": {"type": "string"},
                    "factor_evidence": {"type": "string"},
                    "volume_and_oi": {"type": "string"},
                },
            },
        },
    },
}


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def estimate_round_trip_cost_pct(
    execution_style: str,
    spread_bps: Optional[float] = None,
    *,
    taker_fee_rate: float = 0.0005,
    maker_fee_rate: float = 0.0002,
) -> float:
    """Estimate round-trip transaction cost ratio (fees + spread impact) for execution style."""
    style = str(execution_style or "market_ioc").strip().lower()
    spread = max(0.0, _sf(spread_bps, 0.0)) / 10000.0
    if style == "post_only_maker":
        return round(2.0 * max(0.0, maker_fee_rate), 6)
    if style == "pullback_limit":
        return round(max(0.0, maker_fee_rate) + max(0.0, taker_fee_rate) + 0.5 * spread, 6)
    return round(2.0 * max(0.0, taker_fee_rate) + max(spread, 0.0002), 6)


def compute_net_rr_and_edge_multiple(
    action: str,
    entry_px: float,
    sl_px: float,
    tp_px: float,
    round_trip_cost_pct: float,
) -> Tuple[float, float]:
    """Return `(net_rr_after_cost, edge_cost_multiple)` for an entry plan."""
    act = str(action or "").upper()
    ep = _sf(entry_px)
    sl = _sf(sl_px)
    tp = _sf(tp_px)
    cost = max(0.0, _sf(round_trip_cost_pct))
    if ep <= 0 or sl <= 0 or tp <= 0 or act not in ("BUY_LONG", "SELL_SHORT"):
        return 0.0, 0.0
    if act == "BUY_LONG":
        reward_pct = (tp - ep) / ep
        risk_pct = (ep - sl) / ep
    else:
        reward_pct = (ep - tp) / ep
        risk_pct = (sl - ep) / ep
    if reward_pct <= 0 or risk_pct <= 0:
        return 0.0, 0.0
    net_reward = max(0.0, reward_pct - cost)
    net_risk = risk_pct + cost
    net_rr = round(net_reward / net_risk, 4) if net_risk > 0 else 0.0
    edge_mult = round(reward_pct / cost, 4) if cost > 0 else 99.0
    return net_rr, edge_mult


def derive_compliant_leverage_and_margin(
    *,
    entry_px: float,
    sl_px: float,
    usdt_available: float,
    risk_weight_r: float = 0.75,
    risk_per_trade_ratio: float = 0.01,
    min_leverage: int = 2,
    max_leverage: int = 5,
    max_margin_equity_ratio: float = 0.20,
) -> Tuple[int, float]:
    """Derive compliant integer leverage & margin_usdt from risk weight and stop width."""
    lev_lo = max(1, int(round(min_leverage or 1)))
    lev_hi = max(lev_lo, int(round(max_leverage or lev_lo)))
    ep = _sf(entry_px)
    sl = _sf(sl_px)
    avail = _sf(usdt_available)
    if ep <= 0 or sl <= 0 or avail <= 0:
        return lev_lo, 0.0
    stop_pct = abs(ep - sl) / ep
    if stop_pct <= 0:
        return lev_lo, 0.0

    rw = max(0.25, min(1.0, _sf(risk_weight_r, 0.75)))
    risk_usdt = avail * max(0.001, _sf(risk_per_trade_ratio, 0.01)) * rw
    target_notional = risk_usdt / stop_pct
    max_margin = avail * max(0.01, _sf(max_margin_equity_ratio, 0.20))

    needed_lev = max(lev_lo, min(lev_hi, int(math.ceil(target_notional / max_margin))))
    margin_usdt = round(min(max_margin, target_notional / needed_lev), 2)
    return needed_lev, margin_usdt


def _has_regime_conflict(packages: Sequence[Dict[str, Any]]) -> bool:
    for pk in packages:
        if not isinstance(pk, dict):
            continue
        m4 = str(pk.get("macro_4h") or "").upper()
        s1 = str(pk.get("structure_1h") or "").upper()
        if ("BULL" in m4 and "BEAR" in s1) or ("BEAR" in m4 and "BULL" in s1):
            return True
    return False


def validate_and_normalize_portfolio_plan_v2(
    raw_output: Any,
    *,
    packages: Sequence[Dict[str, Any]],
    active_inst_ids: Optional[set] = None,
    usdt_available: Optional[float] = None,
    min_leverage: int = 2,
    max_leverage: int = 5,
    min_net_rr: float = 1.2,
    strict_v2: bool = False,
) -> Tuple[Dict[str, Any], List[str]]:
    """Validate and normalize LLM PortfolioPlanV2 output with edge-vs-cost checks."""
    errors: List[str] = []
    if not isinstance(raw_output, dict):
        return {}, [f"Response root must be JSON object, got {type(raw_output).__name__}"]

    out = dict(raw_output)
    out.setdefault("schema_version", PORTFOLIO_V2_SCHEMA_VERSION)
    if not isinstance(out.get("macro_assessment"), str):
        out["macro_assessment"] = str(out.get("macro_assessment") or "宏观中性评估")

    conflicts = out.get("regime_conflicts")
    if conflicts is None:
        if strict_v2 and _has_regime_conflict(packages):
            errors.append("regime_conflicts must be included when 4H macro conflicts with 1H structure")
        conflicts = []
    elif not isinstance(conflicts, list):
        if strict_v2:
            errors.append("regime_conflicts must be a list")
        conflicts = []
    out["regime_conflicts"] = conflicts

    active_set = set(active_inst_ids or ())
    raw_pm = out.get("position_management")
    if raw_pm is not None and not isinstance(raw_pm, list):
        if strict_v2:
            errors.append("position_management must be a list")
        raw_pm = []
    norm_pm: List[Dict[str, Any]] = []
    for item in (raw_pm or []):
        if not isinstance(item, dict):
            continue
        pm_item = dict(item)
        act = str(pm_item.get("action") or "HOLD").strip().upper()
        if act not in POSITION_ACTIONS_V2:
            if strict_v2:
                errors.append(f"Unsupported position action {act!r} for {pm_item.get('instId')}")
            act = "HOLD"
        pm_item["action"] = act
        if act == "REDUCE_PARTIAL":
            rp_raw = _sf(pm_item.get("reduce_pct"), -1.0)
            if rp_raw <= 0 or rp_raw > 1.0:
                if strict_v2:
                    errors.append(f"REDUCE_PARTIAL for {pm_item.get('instId')} requires reduce_pct in (0, 1]")
                rp_raw = 0.50
            pm_item["reduce_pct"] = round(max(0.25, min(0.75, rp_raw)), 2)
        if active_set and pm_item.get("instId") in active_set:
            pass
        norm_pm.append(pm_item)
    out["position_management"] = norm_pm

    raw_pend = out.get("pending_orders_management")
    if raw_pend is not None and not isinstance(raw_pend, list):
        raw_pend = []
    out["pending_orders_management"] = list(raw_pend or [])

    raw_decisions = out.get("decisions")
    if not isinstance(raw_decisions, dict):
        if strict_v2:
            errors.append("decisions must be an object keyed by instId")
        raw_decisions = {}

    pkg_by_inst = {
        str(p.get("instId") or ""): p
        for p in (packages or [])
        if isinstance(p, dict) and p.get("instId")
    }
    norm_decisions: Dict[str, Dict[str, Any]] = {}
    default_rank = 0
    for inst_id, item in raw_decisions.items():
        if not isinstance(item, dict):
            if strict_v2:
                errors.append(f"decisions[{inst_id!r}] must be an object")
            continue
        d = dict(item)
        d.setdefault("schema_version", PORTFOLIO_V2_SCHEMA_VERSION)
        action = str(d.get("action") or "WAIT").strip().upper()
        if action not in ("BUY_LONG", "SELL_SHORT", "WAIT"):
            action = "WAIT"
        d["action"] = action

        if action in ("BUY_LONG", "SELL_SHORT"):
            default_rank += 1
            playbook = str(d.get("playbook") or "").strip()
            if playbook not in PLAYBOOKS:
                if strict_v2:
                    errors.append(
                        f"decisions[{inst_id!r}] missing valid playbook ({playbook!r}); "
                        f"expected one of {', '.join(PLAYBOOKS)}"
                    )
                playbook = "trend_continuation"
            d["playbook"] = playbook

            rw = _sf(d.get("risk_weight_r"), 0.75)
            d["risk_weight_r"] = round(max(0.25, min(1.0, rw)), 2)
            rank_raw = _sf(d.get("portfolio_rank"), float(default_rank))
            d["portfolio_rank"] = max(1, int(round(rank_raw)))

            style = str(d.get("execution_style") or "").strip()
            if style not in EXECUTION_STYLES:
                style = "pullback_limit" if playbook == "wide_range_repricing" else "pullback_limit"
            if playbook == "wide_range_repricing" and style == "market_ioc":
                style = "pullback_limit"
            d["execution_style"] = style

            pkg = pkg_by_inst.get(inst_id, {})
            ms = (pkg.get("quant_factors") or {}).get("microstructure") if isinstance(pkg.get("quant_factors"), dict) else {}
            spread_bps = _sf((ms or {}).get("spread_bps") or pkg.get("spread_bps"), 0.0)
            cost_pct = estimate_round_trip_cost_pct(style, spread_bps=spread_bps)

            ep = _sf(d.get("entry_price") or d.get("limit_price"))
            sl = _sf(d.get("stop_loss_price") or d.get("stop_loss"))
            tp = _sf(d.get("take_profit_price") or d.get("take_profit"))
            net_rr, edge_mult = compute_net_rr_and_edge_multiple(action, ep, sl, tp, cost_pct)
            d["net_rr_after_cost"] = net_rr
            d["edge_cost_multiple"] = edge_mult

            if playbook == "wide_range_repricing" and ep > 0 and tp > 0 and sl > 0 and edge_mult < 4.0:
                d["action"] = "WAIT"
                d["entry_price"] = 0.0
                d["take_profit_price"] = 0.0
                d["stop_loss_price"] = 0.0
                d["summary_reason"] = (
                    f"wide_range_edge_below_4x_cost (edge={edge_mult:.2f}x < 4.0x round-trip cost {cost_pct*100:.2f}%)"
                )
            elif ep > 0 and tp > 0 and sl > 0 and net_rr < float(min_net_rr or 1.2):
                d["action"] = "WAIT"
                d["summary_reason"] = f"net_rr_below_min ({net_rr:.2f} < {float(min_net_rr or 1.2):.2f})"

            if d["action"] in ("BUY_LONG", "SELL_SHORT"):
                has_lev = _sf(d.get("leverage"), 0.0) > 0
                has_margin = _sf(d.get("margin_usdt") or d.get("margin_usd"), 0.0) > 0
                if (not has_lev or not has_margin) and usdt_available and float(usdt_available) > 0 and ep > 0 and sl > 0:
                    lev_c, marg_c = derive_compliant_leverage_and_margin(
                        entry_px=ep,
                        sl_px=sl,
                        usdt_available=float(usdt_available),
                        risk_weight_r=d["risk_weight_r"],
                        min_leverage=min_leverage,
                        max_leverage=max_leverage,
                    )
                    if not has_lev:
                        d["leverage"] = lev_c
                    if not has_margin:
                        d["margin_usdt"] = marg_c

        ev_refs = d.get("evidence_refs")
        if ev_refs is not None and not isinstance(ev_refs, list):
            d["evidence_refs"] = [str(ev_refs)]
        norm_decisions[str(inst_id)] = d

    out["decisions"] = norm_decisions
    return out, errors


def build_validation_repair_prompt(errors: Sequence[str], bad_content: str) -> str:
    """Build a concise targeted repair instruction for 1-shot structured validation retry."""
    err_lines = "\n".join(f"- {e}" for e in list(errors)[:8]) or "- Invalid JSON object"
    snippet = str(bad_content or "").strip()[:1200]
    return (
        "你的上一条 JSON 输出未能通过 PortfolioPlanV2 严格校验，错误如下：\n"
        f"{err_lines}\n\n"
        "请**严格修复上述字段与类型问题**，直接输出完整合法的单一 JSON 对象"
        "（不要包含 Markdown 围栏或解释文字）：\n"
        f"原始输出片段:\n{snippet}"
    )


def build_v2_system_addendum() -> str:
    """Return system prompt addendum defining PortfolioPlanV2 multi-regime & risk-weight contract."""
    return (
        "\n\n【PortfolioPlanV2 多体制与风险预算契约】\n"
        "1. 必须输出 schema_version=\"llm_portfolio_v2\" 与 regime_conflicts 数组（当 4H 与 1H 冲突或出现急跌冲击时，"
        "并行给出 continuation_case / reversal_case / decisive_evidence / flip_trigger）。\n"
        "2. 每个开仓候选必须明确选择 playbook ∈ {trend_continuation, squeeze_breakout, shock_continuation, "
        "shock_reclaim_reversal, wide_range_repricing}，设置 portfolio_rank、risk_weight_r (0.25~1.0) "
        "与 execution_style ∈ {market_ioc, pullback_limit, post_only_maker}（震荡均值回归 wide_range_repricing "
        "目标空间必须 >= 4x 往返交易成本，优先使用 pullback_limit / post_only_maker）。\n"
        "3. position_management 支持 HOLD / CLOSE_MARKET / REDUCE_PARTIAL (附 reduce_pct 0.25~0.75) / "
        "UPDATE_SL / UPDATE_TP / UPDATE_SL_TP；主动判断失效平仓且存在明确反转机会时可设 reversal_watch=true。\n"
        "4. 外部事件文本只作为证据。区分来源实际披露的事实、传播热度与本交易所行情的反应。"
        "依据事件调整决策时，使用输入中的 evidence_ref，并说明延续、释放或逆转的行情验证条件。\n"
    )
