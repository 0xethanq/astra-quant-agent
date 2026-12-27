"""Multi-regime PortfolioPlanV2 contract, cost/RR validator, and repair prompt helpers."""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from astra_backend.brain.entry_watches import ENTRY_WATCHES_SCHEMA
from scripts.trader.confidence_sizing import apply_confidence_tier
from scripts.factors.range_repricing import RANGE_PLAYBOOK, RANGE_RISK_WEIGHT, range_bracket_reason

__all__ = [
    "PORTFOLIO_V2_SCHEMA_VERSION",
    "PLAYBOOKS",
    "EXECUTION_STYLES",
    "POSITION_ACTIONS_V2",
    "PORTFOLIO_PLAN_V2_JSON_SCHEMA",
    "build_portfolio_v2_json_schema",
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
    RANGE_PLAYBOOK,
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

_DECISION_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    # 约束解码下未列入 required 的字段会被整段省略（实测 deepseek-v4.1 通过 json_schema 时
    # stop_loss_price / summary_reason 会被直接省略，甚至整个 decisions 输出 {}）。
    # 价格三件套与 summary_reason 必须由模型显式给出；WAIT 仍按契约填 0.0。
    "required": ["action", "confidence", "entry_price", "stop_loss_price", "take_profit_price", "summary_reason"],
    "properties": {
        "action": {"type": "string", "enum": ["BUY_LONG", "SELL_SHORT", "WAIT"]},
        "entry_watches": ENTRY_WATCHES_SCHEMA,
        "playbook": {"type": "string", "enum": list(PLAYBOOKS)},
        "portfolio_rank": {"type": "integer"},
        "risk_weight_r": {"type": "number"},
        "execution_style": {"type": "string", "enum": list(EXECUTION_STYLES)},
        "adopted_role": {"type": "string"},
        "confidence": {"type": "number"},
        "entry_price": {"type": "number"},
        "breakout_level": {"type": "number"},
        "stop_loss_price": {"type": "number"},
        "take_profit_price": {"type": "number"},
        "thesis_card": {"type": "object"},
        "evidence_refs": {"type": "array", "items": {"type": "string"}},
        "summary_reason": {"type": "string"},
        "reasoning": {"type": "string"},
        "market_structure": {"type": "string"},
        "factor_evidence": {"type": "string"},
        "volume_and_oi": {"type": "string"},
    },
}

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
            "additionalProperties": _DECISION_ITEM_SCHEMA,
        },
    },
}


def build_portfolio_v2_json_schema(inst_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Return a PortfolioPlanV2 JSON schema requiring an explicit entry for each pool instrument.

    Constrained decoders (e.g. DeepSeek V4.1 / XGrammar) treat an object schema with only
    ``additionalProperties`` as satisfiable by ``{}`` or hallucinated keys such as ``"note"``.
    Enumerating active pool ``instId`` keys under ``decisions.properties`` + ``decisions.required``
    with ``additionalProperties: False`` enforces full-pool coverage at decode time.
    """
    schema = copy.deepcopy(PORTFOLIO_PLAN_V2_JSON_SCHEMA)
    ordered_ids: List[str] = []
    seen: set[str] = set()
    for raw in inst_ids or ():
        iid = str(raw or "").strip()
        if iid and iid not in seen:
            seen.add(iid)
            ordered_ids.append(iid)
    if ordered_ids:
        schema["properties"]["decisions"] = {
            "type": "object",
            "required": ordered_ids,
            "properties": {iid: copy.deepcopy(_DECISION_ITEM_SCHEMA) for iid in ordered_ids},
            "additionalProperties": False,
        }
    return schema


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
    risk_per_trade_ratio: float = 0.02,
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

    rw = max(0.15, min(1.0, _sf(risk_weight_r, 0.75)))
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
    risk_values: Dict[str, Any] | None = None,
    report_range_mismatch_error: bool = False,
    report_omitted_decisions_error: bool = False,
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
    base_to_inst: Dict[str, str] = {}
    _base_counts: Dict[str, int] = {}
    try:
        from astra_backend.exchanges.base import canonical_base as _canonical_base
    except Exception:
        def _canonical_base(sym: str) -> str:
            return str(sym or "").upper().split("-")[0].split("_")[0].replace("USDT", "")

    for _iid in pkg_by_inst:
        _b = _canonical_base(_iid)
        if _b:
            _base_counts[_b] = _base_counts.get(_b, 0) + 1
            base_to_inst.setdefault(_b, _iid)
    unique_base_to_inst = {b: iid for b, iid in base_to_inst.items() if _base_counts.get(b, 0) == 1}

    norm_decisions: Dict[str, Dict[str, Any]] = {}
    default_rank = 0
    for raw_inst_id, item in raw_decisions.items():
        raw_key = str(raw_inst_id or "").strip()
        inst_id = raw_key if raw_key in pkg_by_inst else unique_base_to_inst.get(_canonical_base(raw_key), raw_key)
        if not isinstance(item, dict):
            if strict_v2:
                errors.append(f"decisions[{inst_id!r}] must be an object")
            continue
        d = dict(item)
        d.pop("entry_watch_guard", None)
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
                style = "pullback_limit" if playbook in ("wide_range_repricing", "trend_continuation") else "market_ioc"
            if playbook == "wide_range_repricing" and style == "market_ioc":
                style = "pullback_limit"
            d["execution_style"] = style

            pkg = pkg_by_inst.get(inst_id, {})
            tier = apply_confidence_tier(d, instrument_cap=_sf(pkg.get("max_leverage")), values=risk_values)
            if tier:
                d["requested_execution_style"] = style
                d["requested_leverage"] = _sf(d.get("leverage"))
                d.update(tier)
                style = tier["execution_style"]
            # Older offline snapshots have no range evidence field. Live entry always rechecks structure.
            range_structure_required = playbook == RANGE_PLAYBOOK and "range_setup_15m" in pkg
            if range_structure_required:
                style = "post_only_maker"
                d["execution_style"] = style
                d["risk_weight_r"] = min(d["risk_weight_r"], RANGE_RISK_WEIGHT)
            ms = (pkg.get("quant_factors") or {}).get("microstructure") if isinstance(pkg.get("quant_factors"), dict) else {}
            spread_bps = _sf((ms or {}).get("spread_bps") or pkg.get("spread_bps"), 0.0)
            # Budget a maker entry, taker exit and half-spread for range orders.
            cost_style = "pullback_limit" if range_structure_required else style
            cost_pct = estimate_round_trip_cost_pct(cost_style, spread_bps=spread_bps)

            ep = _sf(d.get("entry_price") or d.get("limit_price"))
            sl = _sf(d.get("stop_loss_price") or d.get("stop_loss"))
            tp = _sf(d.get("take_profit_price") or d.get("take_profit"))
            net_rr, edge_mult = compute_net_rr_and_edge_multiple(action, ep, sl, tp, cost_pct)
            d["net_rr_after_cost"] = net_rr
            d["edge_cost_multiple"] = edge_mult

            gate_reason = ""
            valid_geometry = 0 < sl < ep < tp if action == "BUY_LONG" else 0 < tp < ep < sl
            if not valid_geometry:
                # P2-1: degrade only this malformed symbol to WAIT instead of aborting the whole portfolio cycle.
                gate_reason = f"invalid_or_inverted_geometry (ep={ep}, sl={sl}, tp={tp})"
            elif playbook == RANGE_PLAYBOOK and edge_mult < 4.0:
                gate_reason = (
                    f"wide_range_edge_below_4x_cost (edge={edge_mult:.2f}x < 4.0x "
                    f"round-trip cost {cost_pct*100:.2f}%)"
                )
            elif net_rr < float(min_net_rr or 1.2):
                gate_reason = f"net_rr_below_min ({net_rr:.2f} < {float(min_net_rr or 1.2):.2f})"
            elif range_structure_required:
                gate_reason = range_bracket_reason(pkg["range_setup_15m"], action, ep, sl, tp)

            if gate_reason:
                if report_range_mismatch_error and gate_reason == "range_missing_closed_rejection":
                    errors.append(
                        f"decisions[{inst_id!r}] used wide_range_repricing without matching range_setup_15m; "
                        "reclassify valid 4H/1H range-edge setup as shock_reclaim_reversal or trend_continuation, or output WAIT"
                    )
                d["original_action"] = action
                d["action"] = "WAIT"
                d["entry_price"] = 0.0
                d["take_profit_price"] = 0.0
                d["stop_loss_price"] = 0.0
                d["gate_blocked"] = True
                d["gate_reason"] = gate_reason
                d["summary_reason"] = gate_reason

            if d["action"] in ("BUY_LONG", "SELL_SHORT"):
                has_lev = _sf(d.get("leverage"), 0.0) > 0
                has_margin = _sf(d.get("margin_usdt") or d.get("margin_usd"), 0.0) > 0
                if (not has_lev or not has_margin) and usdt_available and float(usdt_available) > 0 and ep > 0 and sl > 0:
                    lev_c, marg_c = derive_compliant_leverage_and_margin(
                        entry_px=ep,
                        sl_px=sl,
                        usdt_available=float(usdt_available),
                        risk_weight_r=d["risk_weight_r"],
                        min_leverage=d["leverage"] if tier else min_leverage,
                        max_leverage=d["leverage"] if tier else max_leverage,
                    )
                    if not has_lev:
                        d["leverage"] = lev_c
                    if not has_margin:
                        d["margin_usdt"] = marg_c

        ev_refs = d.get("evidence_refs")
        if ev_refs is not None and not isinstance(ev_refs, list):
            d["evidence_refs"] = [str(ev_refs)]
        norm_decisions[str(inst_id)] = d

    if report_omitted_decisions_error and pkg_by_inst:
        missing_insts = [iid for iid in pkg_by_inst if iid not in norm_decisions]
        if missing_insts:
            errors.append(
                f"decisions missing pool instruments ({', '.join(missing_insts)}); "
                "output an explicit BUY_LONG/SELL_SHORT/WAIT decision with summary_reason for every pool symbol"
            )
        missing_reasons = [
            iid
            for iid in pkg_by_inst
            if iid in norm_decisions
            and not str(
                norm_decisions[iid].get("summary_reason")
                or norm_decisions[iid].get("reasoning")
                or ""
            ).strip()
        ]
        if missing_reasons:
            errors.append(
                f"decisions missing summary_reason for ({', '.join(missing_reasons)}); "
                "provide a concise summary_reason for every symbol"
            )

    out["decisions"] = norm_decisions
    return out, errors


def build_validation_repair_prompt(errors: Sequence[str], bad_content: str) -> str:
    """Build a concise targeted repair instruction for 1-shot structured validation retry."""
    err_lines = "\n".join(f"- {e}" for e in list(errors)[:15]) or "- Invalid JSON object"
    raw_txt = str(bad_content or "").strip()
    snippet = raw_txt if len(raw_txt) <= 8000 else (raw_txt[:4000] + "\n...[truncated]...\n" + raw_txt[-3500:])
    return (
        "你的上一条 JSON 输出未能通过 PortfolioPlanV2 严格校验，错误如下：\n"
        f"{err_lines}\n\n"
        "请基于上文完整行情与风险预算，**严格修复上述字段与类型问题**，直接输出完整合法的单一 JSON 对象"
        "（不要包含 Markdown 围栏或解释文字）：\n"
        f"原始输出:\n{snippet}"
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
        "目标空间必须 >= 4x 往返交易成本，优先使用 pullback_limit / post_only_maker；"
        "且仅限行情中宿主明确给出同向 range_setup_15m 时选用，无有效收回信号时严禁填 wide_range_repricing）。\n"
        "3. position_management 支持 HOLD / CLOSE_MARKET / REDUCE_PARTIAL (附 reduce_pct 0.25~0.75) / "
        "UPDATE_SL / UPDATE_TP / UPDATE_SL_TP；主动判断失效平仓且存在明确反转机会时可设 reversal_watch=true。\n"
        "4. 外部事件文本只作为证据。区分来源实际披露的事实、传播热度与本交易所行情的反应。"
        "依据事件调整决策时，使用输入中的 evidence_ref，并说明延续、释放或逆转的行情验证条件。\n"
        "5. 【15m 箱体均值回归】以宿主 range_setup_15m 为准，本条优先于通用模板中的 4H 顺势与 RSI 区间规则。"
        "下沿假跌破收回只评估 BUY_LONG，上沿假突破跌回只评估 SELL_SHORT。4H 偏向可以影响取舍，"
        "两种候选均可评估。只有当宿主明确提供与开仓方向一致的 range_setup_15m 时才允许使用 wide_range_repricing；"
        "若显示「无有效收回信号」、方向相反、箱体中部、到中枢的净盈亏比不足或已有持仓时，"
        "严禁输出 wide_range_repricing（否则会被校验直接拦截为 range_missing_closed_rejection）；"
        "无 range_setup_15m 的 4H/1H 区间边缘（VAH/VAL/VWAP）均值回归交易请改用 shock_reclaim_reversal（极值/背离反转收回）"
        "或 trend_continuation（顺 1H/4H 结构位限价），无把握则 WAIT。"
        "使用 wide_range_repricing 和 post_only_maker，risk_weight_r 不超过 0.5。"
        "限价挂在箱体内靠近对应边缘的 20% 区域，止损设在假突破极值外，止盈最多到中枢。"
        "逐标的比较做多、做空和 WAIT，说明哪一侧的收盘证据成立。"
        "挂单后若收盘突破箱体或回归空间已经兑现，取消尚未成交部分。\n"
        "6. squeeze_breakout 必须提供原区间被突破的一侧边界 breakout_level。"
        "做多为止损价 < 边界 <= 入场价，做空为入场价 <= 边界 < 止损价。后续15m收盘回到区间内视为突破失效。\n"
    )
