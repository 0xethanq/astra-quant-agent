"""Candidate validation, pricing and portfolio eligibility."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Tuple
from scripts import order_risk
from scripts.factors.opportunity_bundle import OpportunityCandidate

def _sf(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _canonical_base(raw: Any) -> str:
    try:
        from astra_backend.editions import canonical_usdt_base

        return canonical_usdt_base(raw)
    except Exception:
        text = str(raw or "").strip().upper()
        for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
            if text.endswith(suffix):
                return text[: -len(suffix)]
        if text.endswith("USDT") and len(text) > 4:
            return text[:-4]
        return text


def _spec_values(spec: Optional[Mapping[str, Any]]) -> Tuple[float, float, float]:
    s = spec or {}
    ct_val = max(1e-9, _sf(s.get("ctVal"), 1.0))
    lot_sz = max(1e-9, _sf(s.get("lotSz") or s.get("minSz"), 1.0))
    min_sz = max(lot_sz, _sf(s.get("minSz"), lot_sz))
    return ct_val, lot_sz, min_sz


def select_execution_style(candidate: OpportunityCandidate, package: Mapping[str, Any]) -> str:
    """Choose execution style deterministically from playbook, timeframe, and spread."""
    explicit = str(candidate.recommended_execution_style or "").strip().lower()
    spread_bps = _sf(candidate.spread_bps or package.get("spread_bps"), 0.0)
    if candidate.playbook == "wide_range_repricing" or (
        candidate.timeframe == "15m" and candidate.playbook != "trend_reclaim_15m"
    ):
        return "post_only_maker"
    if candidate.playbook in {"S5_TREND_PULLBACK", "shock_confirm_fade"}:
        return "pullback_limit" if spread_bps <= 12.0 else "post_only_maker"
    if explicit in {"post_only_maker", "pullback_limit", "market_ioc"}:
        if explicit == "market_ioc" and spread_bps > 0 and spread_bps <= 3.0 and candidate.timeframe == "4h":
            return "post_only_maker"
        return explicit
    return "market_ioc"


def _compute_net_and_gross_rr(action: str, entry: float, stop: float, target: float, cost_bps: float) -> Tuple[float, float]:
    if entry <= 0 or stop <= 0 or target <= 0:
        return 0.0, 0.0
    is_long = action == "BUY_LONG"
    reward = (target - entry) / entry if is_long else (entry - target) / entry
    risk = (entry - stop) / entry if is_long else (stop - entry) / entry
    if reward <= 0 or risk <= 0:
        return 0.0, 0.0
    cost_pct = max(0.0, cost_bps) / 10_000.0
    gross_rr = round(reward / risk, 4)
    net_rr = round(max(0.0, reward - cost_pct) / (risk + cost_pct), 4)
    return gross_rr, net_rr


def _funnel_entry(
    cand: OpportunityCandidate,
    *,
    stage: str,
    selected: bool = False,
    reject_code: str = "",
    reject_detail: str = "",
    veto_verdict: str = "PENDING",
    risk_weight_r: float = 0.0,
    score: float = 0.0,
    execution_style: str = "",
    portfolio_rank: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "candidate_id": cand.candidate_id,
        "inst_id": cand.inst_id,
        "name": cand.name,
        "playbook": cand.playbook,
        "direction": cand.direction,
        "timeframe": cand.timeframe,
        "structure_state": cand.structure_state,
        "entry_price": cand.entry_price,
        "invalidation_price": cand.invalidation_price,
        "target_price": cand.target_price,
        "hold_horizon_hours": cand.hold_horizon_hours,
        "expected_gross_edge_bps": cand.expected_gross_edge_bps,
        "expected_net_edge_bps": cand.expected_net_edge_bps,
        "net_rr": cand.net_rr_after_cost,
        "confidence": cand.confidence,
        "shadow_only": cand.shadow_only,
        "veto_verdict": veto_verdict,
        "risk_weight_r": round(risk_weight_r, 4),
        "execution_style": execution_style or cand.recommended_execution_style,
        "funnel_stage": stage,
        "selected": selected,
        "reject_code": reject_code,
        "reject_detail": reject_detail,
        "score": round(score, 2),
        "portfolio_rank": portfolio_rank,
        "evidence": dict(cand.evidence or {}),
    }


def screen_candidates(
    *,
    bundle,
    playbook_policy,
    cooldown_inst_sides,
    pkg_by_inst,
    live_by_base,
    live_by_inst,
    closing_insts,
    pending_bases,
    pending_insts,
    net_edge_floor_bps,
    min_rr,
    max_rr,
    veto_reviews,
    strategy_mode,
    turnover_penalty_bps,
):
    # 3. Filter & score candidates through Funnel stages
    funnel: List[Dict[str, Any]] = []
    for sc in bundle.shadow_candidates:
        funnel.append(_funnel_entry(
            sc,
            stage="playbook_gate",
            reject_code="shadow_only",
            reject_detail="Playbook 当前处于 SHADOW_ONLY 影子验证阶段，不参与实盘分配",
            veto_verdict="SHADOW_ONLY",
        ))

    eligible: List[Tuple[float, OpportunityCandidate, Dict[str, Any]]] = []
    policy_map = playbook_policy or {}
    cd_set = cooldown_inst_sides or set()

    for cand in bundle.candidates:
        pkg = pkg_by_inst.get(cand.inst_id, {})
        pb_cfg = policy_map.get(cand.playbook) or {}
        pb_mult = _sf(pb_cfg.get("risk_multiplier"), 1.0)
        if cand.shadow_only or pb_cfg.get("shadow_only") or pb_cfg.get("disabled") or pb_mult <= 0.0:
            funnel.append(_funnel_entry(
                cand,
                stage="playbook_gate",
                reject_code="playbook_gated",
                reject_detail=f"Playbook {cand.playbook} 状态不允许开仓",
                veto_verdict="SHADOW_ONLY",
            ))
            continue

        base = _canonical_base(cand.inst_id)
        side = "long" if cand.direction == "BUY_LONG" else "short"
        if base in live_by_base or cand.inst_id in live_by_inst or cand.inst_id in closing_insts:
            funnel.append(_funnel_entry(
                cand,
                stage="position_guard",
                reject_code="already_in_position",
                reject_detail="该标的已有持仓或正在平旧仓，严格拆分平仓与新开仓",
            ))
            continue
        if base in pending_bases or cand.inst_id in pending_insts:
            funnel.append(_funnel_entry(
                cand,
                stage="position_guard",
                reject_code="pending_order_active",
                reject_detail="该标的已有在途未成交限价单",
            ))
            continue
        if (cand.inst_id, side) in cd_set:
            funnel.append(_funnel_entry(
                cand,
                stage="position_guard",
                reject_code="stop_cooldown",
                reject_detail="标的处于止损冷静期内",
            ))
            continue

        exec_style = select_execution_style(cand, pkg)
        suite = pb_cfg.get("suite") or {}
        if suite:
            from astra_backend.strategy_suite import factor_passes, quote_allowed

            features = {**pkg, **(pkg.get("features_4h") or {}), "btc_ret_14d_pct": bundle.btc_ret_14d_pct}
            if not factor_passes(suite, features, cand.direction):
                funnel.append(_funnel_entry(cand, stage="suite", reject_code="factor_score",
                                            reject_detail="套件因子缺失或加权分数不足"))
                continue
            if not quote_allowed(suite, cand.entry_price, pkg.get("bidPx"), pkg.get("askPx"), side == "long"):
                funnel.append(_funnel_entry(cand, stage="suite", reject_code="quote_limit",
                                            reject_detail="报价缺失或超出套件价差、滑点上限"))
                continue
            if suite.get("routing") == "maker_only":
                exec_style = "post_only_maker"
        cur_price = _sf(pkg.get("price"), cand.entry_price)
        eff_entry = cur_price if exec_style == "market_ioc" and cur_price > 0 else cand.entry_price
        eff_stop = cand.invalidation_price
        eff_target = cand.target_price
        # A resting limit does not restore a thesis already invalidated at the current price.
        stop_breached = (
            (cand.direction == "BUY_LONG" and min(cur_price, eff_entry) <= eff_stop)
            or (cand.direction == "SELL_SHORT" and max(cur_price, eff_entry) >= eff_stop)
        )
        if stop_breached:
            funnel.append(_funnel_entry(
                cand,
                stage="cost_rr_gate",
                reject_code="invalidation_already_breached",
                reject_detail=f"现价 {cur_price:g} 或入场价 {eff_entry:g} 已越过止损位 {eff_stop:g}，放弃开仓",
                execution_style=exec_style,
            ))
            continue

        gross_rr, net_rr = _compute_net_and_gross_rr(cand.direction, eff_entry, eff_stop, eff_target, cand.cost_bps)
        if cand.expected_net_edge_bps <= net_edge_floor_bps or net_rr < min_rr or (max_rr > 0 and gross_rr > max_rr):
            funnel.append(_funnel_entry(
                cand,
                stage="cost_rr_gate",
                reject_code="net_edge_or_rr_rejected",
                reject_detail=f"扣成本净收益 {cand.expected_net_edge_bps:.1f}bps / netRR={net_rr:.2f} 未达门限 [{min_rr:.2f}, {max_rr or 'inf'}]",
                execution_style=exec_style,
            ))
            continue

        ok_geo, geo_reason, _ = order_risk.validate_quote_geometry_and_rr(
            cand.direction, eff_entry, eff_target, eff_stop,
            confidence=cand.confidence, calibrated_confidence=cand.confidence, min_rr_floor=min_rr,
        )
        if not ok_geo:
            funnel.append(_funnel_entry(
                cand,
                stage="geometry_gate",
                reject_code="geometry_rejected",
                reject_detail=geo_reason or "报价几何校验未通过",
                execution_style=exec_style,
            ))
            continue

        veto_verdict = "APPROVE"
        veto_scale = 1.0
        veto_note = ""
        if veto_reviews is not None and strategy_mode != "quant_pure":
            rv = veto_reviews.get(cand.candidate_id) or veto_reviews.get(cand.inst_id) or {}
            veto_verdict = str(rv.get("verdict") or "VETO").strip().upper()
            veto_note = str(rv.get("summary_reason") or rv.get("reason") or "").strip()[:100]
            if veto_verdict not in {"APPROVE", "REDUCE", "VETO"}:
                veto_verdict = "VETO"
            if veto_verdict == "VETO":
                funnel.append(_funnel_entry(
                    cand,
                    stage="ai_veto",
                    reject_code="ai_vetoed",
                    reject_detail=veto_note or "AI 风险否决官拦截",
                    veto_verdict="VETO",
                    execution_style=exec_style,
                ))
                continue
            if veto_verdict == "REDUCE":
                veto_scale = 0.5

        base_score = (
            cand.expected_net_edge_bps * max(0.3, min(1.2, cand.confidence / 100.0)) * pb_mult * veto_scale
            - turnover_penalty_bps
        )
        eligible.append((
            base_score,
            cand,
            {
                "base": base,
                "side": side,
                "exec_style": exec_style,
                "suite_quote": {k: suite[k] for k in ("max_spread_bps", "max_drift_bps") if suite.get(k)}
                | ({"maker_only": True} if suite.get("routing") == "maker_only" else {}),
                "entry": eff_entry,
                "stop": eff_stop,
                "target": eff_target,
                "net_rr": net_rr,
                "pb_mult": pb_mult,
                "veto_verdict": veto_verdict,
                "veto_scale": veto_scale,
                "veto_note": veto_note,
            },
        ))
    return funnel, eligible
