"""Unified Portfolio Allocation Kernel for v1.0.1 (`candidate_portfolio_v3` & `quant_pure`).

Shared pure-computation core consumed identically by Live, Shadow Runner,
Strategy Replay, and Live-vs-Replay Parity Audit. Zero network I/O and zero
module-level env caching.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from scripts.factors.opportunity_bundle import OpportunityBundle, OpportunityCandidate, PositionReevalObject, resolve_position_side
from astra_backend.execution.smart_amend import evaluate_v3_pending_cancels, is_pending_entry, pending_entry_side
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk

__all__ = [
    "select_execution_style",
    "allocate_portfolio_v3",
    "build_reversal_bundle",
    "build_v3_candidate_decisions",
]


from astra_backend.brain.portfolio_screening import (
    _sf,
    _canonical_base,
    _spec_values,
    select_execution_style as select_execution_style,
    _compute_net_and_gross_rr as _compute_net_and_gross_rr,
    _funnel_entry,
    screen_candidates,
)


def build_reversal_bundle(watched, universe, **kwargs) -> OpportunityBundle:
    """Keep BTC macro guards in focused post-close scans without adding tradable symbols."""
    from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

    ids = {p["instId"] for p in watched}
    context = list(watched)
    for pkg in universe:
        if (isinstance(pkg, dict) and pkg.get("instId") and pkg["instId"] not in ids
                and _canonical_base(pkg["instId"]) == "BTC"):
            context.append(pkg)
            break
    bundle = evaluate_rule_pool_bundle(context, **kwargs)
    bundle.candidates = [c for c in bundle.candidates if c.inst_id in ids]
    bundle.shadow_candidates = [c for c in bundle.shadow_candidates if c.inst_id in ids]
    return bundle


def allocate_portfolio_v3(
    *,
    bundle: OpportunityBundle,
    packages: Sequence[Mapping[str, Any]],
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
    pending_orders: Sequence[Mapping[str, Any]] = (),
    equity_usdt: float,
    free_margin_usdt: Optional[float] = None,
    risk: Mapping[str, Any],
    playbook_policy: Optional[Mapping[str, Mapping[str, Any]]] = None,
    veto_reviews: Optional[Mapping[str, Mapping[str, Any]]] = None,
    position_reviews: Optional[Mapping[str, Mapping[str, Any]]] = None,
    strategy_mode: str = "candidate_portfolio_v3",
    instrument_specs: Optional[Mapping[str, Mapping[str, Any]]] = None,
    stops_by_key: Optional[Mapping[Tuple[str, str], float]] = None,
    cooldown_inst_sides: Optional[set[Tuple[str, str]]] = None,
    cadence_ms: int = 3_600_000,
    timestamp_ms: int = 0,
    macro_assessment: str = "",
) -> Dict[str, Any]:
    """Deterministically rank, veto-filter, size, and allocate candidates + position reevals."""
    pkg_by_inst: Dict[str, Mapping[str, Any]] = {
        str(p.get("instId")): p for p in packages if isinstance(p, Mapping) and p.get("instId")
    }
    if isinstance(live_positions, Mapping):
        live_list = [dict(v) for v in live_positions.values() if isinstance(v, Mapping)]
    else:
        live_list = [dict(v) for v in live_positions if isinstance(v, Mapping)]

    live_by_base: Dict[str, Dict[str, Any]] = {}
    live_by_inst: Dict[str, Dict[str, Any]] = {}
    for pos in live_list:
        iid = str(pos.get("instId") or "")
        base = str(pos.get("base") or _canonical_base(iid))
        if iid:
            live_by_inst[iid] = pos
        if base:
            live_by_base[base] = pos

    pending_insts: set[str] = set()
    pending_by_side = {"long": set(), "short": set()}
    for order in pending_orders:
        if not isinstance(order, Mapping) or not is_pending_entry(order):
            continue
        iid = str(order.get("instId") or order.get("symbol") or "").strip()
        base = _canonical_base(iid)
        if not base:
            continue
        pending_insts.add(iid)
        if base not in live_by_base:
            side = pending_entry_side(order)
            # Unknown direction must not release capacity on either side.
            for direction in (side,) if side else ("long", "short"):
                pending_by_side[direction].add(base)
    pending_bases = {_canonical_base(iid) for iid in pending_insts}

    # 1. Position thesis re-evaluation (strictly separates closing from any reverse open)
    pos_mgmt_list: List[Dict[str, Any]] = []
    reversal_watches: List[Dict[str, Any]] = []
    closing_insts: set[str] = set()
    closing_bases: set[str] = set()
    reeval_by_inst: Dict[str, PositionReevalObject] = {
        r.inst_id: r for r in (bundle.reevals or ())
    }
    for iid, _pos in live_by_inst.items():
        reeval = reeval_by_inst.get(iid)
        ai_rev = (
            (position_reviews.get(iid) or position_reviews.get(_canonical_base(iid)))
            if isinstance(position_reviews, Mapping)
            else None
        )
        ai_verdict = str((ai_rev or {}).get("verdict") or "").strip().upper()
        ai_note = str((ai_rev or {}).get("reason") or "").strip()[:120]
        if reeval is not None and reeval.recommended_action in {"CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE"}:
            closing_insts.add(iid)
            closing_bases.add(_canonical_base(iid))
            pos_mgmt_list.append({
                "instId": iid,
                "action": "CLOSE_MARKET",
                "confidence": 92.0,
                "invalidation_triggered": bool(reeval.invalidation_triggered),
                "reversal_watch": reeval.recommended_action == "REVERSE_AFTER_CLOSE",
                "hold_value_bps": reeval.hold_value_bps,
                "exit_value_bps": reeval.exit_value_bps,
                "reason": reeval.reason,
            })
            if reeval.recommended_action == "REVERSE_AFTER_CLOSE" and reeval.reverse_candidate:
                reversal_watches.append({
                    "instId": iid,
                    "closed_side": reeval.pos_side,
                    "invalidation_triggered": bool(reeval.invalidation_triggered),
                    "reason": reeval.reason,
                    "reverse_candidate": dict(reeval.reverse_candidate),
                })
        elif ai_verdict == "CLOSE_THESIS_INVALIDATED":
            closing_insts.add(iid)
            closing_bases.add(_canonical_base(iid))
            pos_mgmt_list.append({
                "instId": iid,
                "action": "CLOSE_MARKET",
                # A model-only close must not automatically get emergency priority.
                "confidence": 85.0,
                "invalidation_triggered": bool(reeval and reeval.invalidation_triggered),
                "reversal_watch": False,
                "reason": ai_note or "AI风控审查确认持仓假设失效",
            })
        elif ai_verdict == "REDUCE_PARTIAL":
            pos_mgmt_list.append({
                "instId": iid,
                "action": "REDUCE_PARTIAL",
                "confidence": 82.0,
                "invalidation_triggered": bool(reeval and reeval.invalidation_triggered),
                "reduce_pct": round(max(0.25, min(0.75, _sf((ai_rev or {}).get("reduce_pct"), 0.5))), 2),
                "reason": ai_note or "AI风控审查建议部分减仓降险",
            })
        else:
            pos_mgmt_list.append({
                "instId": iid,
                "action": "HOLD",
                "hold_value_bps": reeval.hold_value_bps if reeval else 0.0,
                "exit_value_bps": reeval.exit_value_bps if reeval else 0.0,
                "reason": (reeval.reason if reeval else ai_note) or "开仓逻辑仍成立",
            })

    # 2. Close instructions do not release exposure until the exchange confirms the fill.
    eq = max(0.0, float(equity_usdt or 0.0))
    eff_free_margin = float(free_margin_usdt) if free_margin_usdt is not None else max(
        0.0, eq - sum(_sf(pos.get("margin_locked") or pos.get("margin")) for pos in live_list),
    )
    risk_ratio = max(1e-6, _sf(risk.get("risk_ratio"), 0.015))
    max_risk_usdt = max(0.0, _sf(risk.get("risk_usdt"), 0.0))
    one_r = min(eq * risk_ratio, max_risk_usdt) if max_risk_usdt > 0 else (eq * risk_ratio)
    min_rr = max(0.5, _sf(risk.get("min_rr"), 1.6))
    max_rr = max(0.0, _sf(risk.get("max_rr"), 0.0))
    max_pos = max(1, int(_sf(risk.get("max_positions"), 3)))
    max_dir = max(1, int(_sf(risk.get("max_direction"), 2)))
    max_open_r = max(0.2, _sf(risk.get("max_portfolio_open_r"), 2.5))
    max_init_r = max(0.1, min(1.5, _sf(risk.get("max_initial_entry_r"), 1.0)))
    corr_cap_r = max(0.2, _sf(risk.get("max_correlated_r"), 2.0))
    margin_ratio = max(0.01, min(1.0, _sf(risk.get("margin_ratio"), 0.25)))
    max_lev = max(1.0, _sf(risk.get("leverage"), 5.0))
    net_edge_floor_bps = _sf(risk.get("net_edge_floor_bps"), 0.0)
    turnover_penalty_bps = max(0.0, _sf(risk.get("turnover_penalty_bps"), 4.0))

    live_factors_for_r: List[Dict[str, Any]] = []
    correlated_r_by_side = {"long": 0.0, "short": 0.0}
    stops_map = stops_by_key or {}
    for base, pos in live_by_base.items():
        iid = str(pos.get("instId") or "")
        p_side = resolve_position_side(pos)
        entry_px = _sf(pos.get("entry_price") or pos.get("avgPx"))
        amt = abs(_sf(pos.get("amount") or pos.get("pos") or pos.get("size_signed")))
        ct_val = _sf(pos.get("ct_val") or pos.get("ctVal"), _spec_values((instrument_specs or {}).get(base))[0])
        sl_px = _sf(stops_map.get((base, p_side)) or pos.get("trailingStopPx") or pos.get("initialStopPx") or pos.get("initial_sl_px"))
        live_factors_for_r.append({
            "instId": iid,
            "ctVal": ct_val,
            "position": {"side": p_side, "pos": amt, "avgPx": entry_px, "trailingStopPx": sl_px},
        })
        if one_r > 0 and entry_px > 0 and sl_px > 0:
            downside = max(0.0, entry_px - sl_px) if p_side == "long" else max(0.0, sl_px - entry_px)
            pos_r = (downside * amt * ct_val) / one_r
        else:
            pos_r = 1.0
        pkg = pkg_by_inst.get(iid, {})
        rs = pkg.get("relative_strength") if isinstance(pkg.get("relative_strength"), Mapping) else {}
        beta = max(0.5, min(1.5, abs(_sf(rs.get("btc_beta"), 1.0))))
        if p_side in correlated_r_by_side:
            correlated_r_by_side[p_side] += pos_r * beta

    open_risk_r = estimate_portfolio_open_risk_r(
        all_factors=live_factors_for_r,
        trackers=None,
        equity_usdt=eq,
        risk_per_trade_ratio=risk_ratio,
        max_risk_per_trade_usdt=max_risk_usdt,
        pending_inst_ids=pending_insts,
    ) if one_r > 0 else 0.0

    funnel, eligible = screen_candidates(
        bundle=bundle, playbook_policy=playbook_policy, cooldown_inst_sides=cooldown_inst_sides,
        pkg_by_inst=pkg_by_inst, live_by_base=live_by_base, live_by_inst=live_by_inst,
        closing_insts=closing_insts, pending_bases=pending_bases, pending_insts=pending_insts,
        net_edge_floor_bps=net_edge_floor_bps, min_rr=min_rr, max_rr=max_rr,
        veto_reviews=veto_reviews, strategy_mode=strategy_mode, turnover_penalty_bps=turnover_penalty_bps,
    )

    # 4. Correlation-aware greedy portfolio optimization within open-R & slot caps
    decisions: Dict[str, Dict[str, Any]] = {}
    selected_orders: List[Dict[str, Any]] = []
    live_active_count = len(live_by_base.keys() | pending_bases)
    remaining = list(eligible)
    rank_idx = 0

    while remaining:
        scored_pool: List[Tuple[float, float, OpportunityCandidate, Dict[str, Any]]] = []
        for base_score, cand, meta in remaining:
            side = meta["side"]
            corr_pen = correlated_r_by_side[side] * 10.0 * cand.btc_beta
            adj_score = base_score - corr_pen
            scored_pool.append((adj_score, cand.confidence, cand, meta))
        scored_pool.sort(key=lambda row: (-row[0], -row[1], row[2].inst_id))
        adj_score, _, cand, meta = scored_pool[0]
        remaining = [(bs, c, m) for bs, c, m in remaining if c.candidate_id != cand.candidate_id]

        # Skip duplicate instrument if a higher-scoring playbook for the same symbol was already selected
        if cand.inst_id in decisions:
            funnel.append(_funnel_entry(
                cand,
                stage="portfolio_allocator",
                reject_code="duplicate_symbol",
                reject_detail="同标的已有更高净期望候选入选",
                veto_verdict=meta["veto_verdict"],
                execution_style=meta["exec_style"],
                score=adj_score,
            ))
            continue

        side = meta["side"]
        same_side_live = len(pending_by_side[side]) + sum(
            1 for pos in live_by_base.values() if resolve_position_side(pos) in {side, ""}
        )
        same_side_new = sum(1 for o in selected_orders if o["pos_side"] == side)
        remaining_r = max_open_r - open_risk_r

        if live_active_count + len(selected_orders) >= max_pos:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="slot_cap",
                reject_detail=f"持仓槽位已满 ({max_pos})", veto_verdict=meta["veto_verdict"],
                execution_style=meta["exec_style"], score=adj_score,
            ))
            continue
        if same_side_live + same_side_new >= max_dir:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="direction_cap",
                reject_detail=f"同向持仓已达上限 ({max_dir})", veto_verdict=meta["veto_verdict"],
                execution_style=meta["exec_style"], score=adj_score,
            ))
            continue
        if remaining_r <= 0.15:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="open_risk_cap",
                reject_detail=f"组合在途风险已接近上限 (remaining_R={remaining_r:.2f})",
                veto_verdict=meta["veto_verdict"], execution_style=meta["exec_style"], score=adj_score,
            ))
            continue

        risk_weight_r = min(1.25, meta["pb_mult"]) * meta["veto_scale"]
        candidate_r = min(risk_weight_r * max_init_r, remaining_r)
        if correlated_r_by_side[side] + candidate_r * cand.btc_beta > corr_cap_r + 1e-6:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="correlated_r_cap",
                reject_detail=f"相关性风险上限拦截 ({correlated_r_by_side[side]:.2f} + {candidate_r * cand.btc_beta:.2f} > {corr_cap_r:.2f})",
                veto_verdict=meta["veto_verdict"], execution_style=meta["exec_style"], score=adj_score,
            ))
            continue

        spec = (instrument_specs or {}).get(meta["base"]) or (instrument_specs or {}).get(cand.inst_id)
        ct_val, step_sz, min_sz = _spec_values(spec)
        spec_max_lev = _sf((spec or {}).get("max_leverage"), 0.0)
        eff_lev = max(1.0, min(max_lev, spec_max_lev) if spec_max_lev > 0 else max_lev)
        max_margin = min(eq * margin_ratio, eff_free_margin)
        if max_margin <= 0 or eq <= 0 or one_r <= 0:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="insufficient_margin",
                reject_detail="可用保证金或权益不足", veto_verdict=meta["veto_verdict"],
                execution_style=meta["exec_style"], score=adj_score,
            ))
            continue

        contracts, risk_usdt, actual_margin = size_for_stop_risk(
            equity_usdt=eq,
            entry_px=meta["entry"],
            stop_px=meta["stop"],
            ct_val=ct_val,
            leverage=eff_lev,
            step_sz=step_sz,
            min_sz=min_sz,
            max_margin_usdt=max_margin,
            risk_per_trade_ratio=risk_ratio,
            max_risk_per_trade_usdt=max_risk_usdt,
            risk_scale=candidate_r,
        )
        if contracts <= 0 or risk_usdt <= 0:
            funnel.append(_funnel_entry(
                cand, stage="portfolio_allocator", reject_code="below_min_lot",
                reject_detail="按止损距离折算后不足最小合约手数", veto_verdict=meta["veto_verdict"],
                execution_style=meta["exec_style"], score=adj_score,
            ))
            continue

        rank_idx += 1
        eff_free_margin = max(0.0, eff_free_margin - actual_margin)
        delta_r = risk_usdt / one_r
        open_risk_r += delta_r
        correlated_r_by_side[side] += delta_r * cand.btc_beta

        tag = (
            "[量化纯内核]" if strategy_mode == "quant_pure" or veto_reviews is None
            else ("[量化+AI减半]" if meta["veto_verdict"] == "REDUCE" else "[量化+AI放行]")
        )
        summary = f"{tag} {cand.playbook} net={cand.expected_net_edge_bps:+.1f}bps"
        if meta["veto_note"]:
            summary = f"{summary} | {meta['veto_note']}"

        pkg = pkg_by_inst.get(cand.inst_id, {})
        order_type = "post_only" if meta["exec_style"] == "post_only_maker" else ("limit" if meta["exec_style"] == "pullback_limit" else "market")

        decisions[cand.inst_id] = {
            "action": cand.direction,
            "confidence": cand.confidence,
            "calibrated_confidence": cand.confidence,
            "leverage": int(max(1, round(eff_lev))),
            "margin_usdt": round(actual_margin, 2),
            "contracts": contracts,
            "entry_price": meta["entry"],
            "stop_loss_price": meta["stop"],
            "take_profit_price": meta["target"],
            "playbook": cand.playbook,
            "candidate_id": cand.candidate_id,
            "portfolio_rank": rank_idx,
            "risk_weight_r": round(risk_weight_r, 4),
            "execution_style": meta["exec_style"],
            **({"suite_quote": meta["suite_quote"]} if meta.get("suite_quote") else {}),
            "net_rr_after_cost": meta["net_rr"],
            "expected_net_edge_bps": cand.expected_net_edge_bps,
            "expected_gross_edge_bps": cand.expected_gross_edge_bps,
            "edge_cost_multiple": round(cand.expected_gross_edge_bps / max(1.0, cand.cost_bps), 2),
            "expected_horizon_hours": cand.hold_horizon_hours,
            "veto_verdict": meta["veto_verdict"],
            "veto_risk_scale": meta["veto_scale"],
            "trail_atr_mult": cand.trail_atr_mult,
            "atr_4h": cand.atr_4h,
            "initial_tp": cand.initial_tp,
            "initial_tp_plan": cand.initial_tp_plan,
            "invalidation_rule": f"{cand.structure_state}@{meta['stop']}",
            "schema_version": strategy_mode,
            "strategy_mode": strategy_mode,
            "summary_reason": summary[:120],
            "market_structure": f"{cand.timeframe} {cand.structure_state}",
            "factor_evidence": str((cand.evidence or {}).get("factor_evidence") or cand.structure_state),
            "volume_and_oi": f"OI: {pkg.get('oiUsd', '--')}, Taker: {pkg.get('takerNetUsd', '--')}",
            "thesis_card": {
                "setup_type": cand.playbook,
                "thesis": summary[:160],
                "invalidation_condition": f"{cand.structure_state} breached at {meta['stop']}",
                "expected_horizon_hours": cand.hold_horizon_hours,
            },
            "evidence_refs": [cand.candidate_id],
        }
        if cand.playbook == "trend_reclaim_15m":
            decisions[cand.inst_id]["reclaim_guard"] = {
                k: cand.evidence.get(k) for k in ("closed_at_ms", "vwap_20", "close_15m", "atr_15m")
            }
        order_sig: Dict[str, Any] = {
            "symbol": cand.inst_id,
            "action": cand.direction,
            "contracts": contracts,
            "price": meta["entry"],
            "ct_val": ct_val,
            "order_type": order_type,
            "pos_side": side,
            "leverage": eff_lev,
            "margin_mode": "cross",
            "atr": cand.atr_4h or _sf(pkg.get("atr_4h") or pkg.get("atr_1h") or pkg.get("atr")),
            "stop_loss_price": meta["stop"],
            "take_profit_price": meta["target"],
            "playbook": cand.playbook,
            "candidate_id": cand.candidate_id,
            "entry_regime": str(pkg.get("market_regime") or "UNKNOWN"),
            "trail_atr_mult": cand.trail_atr_mult,
        }
        if order_type in {"limit", "post_only"} and timestamp_ms > 0:
            if meta.get("suite_quote", {}).get("maker_only"):
                order_sig["suite_maker_only"] = True
            ttl = risk.get("suite_ttl_minutes")
            ttl_ms = int(ttl) * 60_000 if ttl else cadence_ms * 2
            order_sig["expires_at_ms"] = timestamp_ms + ttl_ms
        selected_orders.append(order_sig)

        funnel.append(_funnel_entry(
            cand,
            stage="selected",
            selected=True,
            veto_verdict=meta["veto_verdict"],
            risk_weight_r=risk_weight_r,
            execution_style=meta["exec_style"],
            score=adj_score,
            portfolio_rank=rank_idx,
        ))

    # 5. Fill deterministic WAIT entries for symbols without selected candidates
    for iid, pkg in pkg_by_inst.items():
        if iid in decisions:
            continue
        rej = next((f for f in funnel if f["inst_id"] == iid and not f["selected"]), None)
        reason = (
            f"[{rej['reject_code']}] {rej['reject_detail']}"
            if rej
            else "多周期候选引擎未触发合格机会"
        )
        decisions[iid] = {
            "action": "WAIT",
            "confidence": 0.0,
            "leverage": int(max(1, round(max_lev))),
            "margin_usdt": 0.0,
            "entry_price": 0.0,
            "stop_loss_price": 0.0,
            "take_profit_price": 0.0,
            "veto_verdict": rej["veto_verdict"] if rej else "NO_CANDIDATE",
            "reject_code": rej["reject_code"] if rej else "no_candidate",
            "schema_version": strategy_mode,
            "strategy_mode": strategy_mode,
            "summary_reason": reason[:120],
            "market_structure": str(pkg.get("market_regime") or "多周期结构观望"),
            "factor_evidence": str((rej or {}).get("reject_detail") or "无合格多周期候选"),
            "volume_and_oi": f"OI: {pkg.get('oiUsd', '--')}, Taker: {pkg.get('takerNetUsd', '--')}",
        }


    pending_cancels = evaluate_v3_pending_cancels(
        pending_orders=pending_orders, candidates=bundle.candidates,
        closing_insts=closing_insts, closing_bases=closing_bases,
        timestamp_ms=timestamp_ms, cadence_ms=cadence_ms,
    )
    return {
        "schema_version": strategy_mode,
        "strategy_mode": strategy_mode,
        "macro_assessment": macro_assessment or (
            f"V3组合内核: {len(selected_orders)} 选中 / {len(bundle.candidates)} 候选 / {len(bundle.shadow_candidates)} 影子"
        )[:120],
        "decisions": decisions,
        "orders": selected_orders,
        "position_management": pos_mgmt_list,
        "pending_orders_management": pending_cancels,
        "funnel": funnel,
        "reevals": [r.to_dict() for r in bundle.reevals],
        "reversal_watches": reversal_watches,
        "metrics": {
            "generated_count": len(bundle.candidates) + len(bundle.shadow_candidates),
            "active_candidate_count": len(bundle.candidates),
            "shadow_candidate_count": len(bundle.shadow_candidates),
            "selected_count": len(selected_orders),
            "rejected_count": sum(1 for f in funnel if not f["selected"]),
            "zero_token_idle": len(bundle.candidates) == 0 and not any(
                pm.get("action") == "CLOSE_MARKET" for pm in pos_mgmt_list
            ),
            "open_risk_r_after": round(open_risk_r, 4),
            "correlated_r_long_after": round(correlated_r_by_side["long"], 4),
            "correlated_r_short_after": round(correlated_r_by_side["short"], 4),
        },
    }


def build_v3_candidate_decisions(
    *,
    packages: Sequence[Mapping[str, Any]],
    rules: Optional[Dict[str, Any]] = None,
    live_positions: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
    pending_orders: Sequence[Mapping[str, Any]] = (),
    equity_usdt: float = 10_000.0,
    free_margin_usdt: Optional[float] = None,
    risk: Mapping[str, Any],
    version: Optional[Mapping[str, Any]] = None,
    veto_reviews: Optional[Mapping[str, Mapping[str, Any]]] = None,
    position_reviews: Optional[Mapping[str, Mapping[str, Any]]] = None,
    instrument_specs: Optional[Mapping[str, Mapping[str, Any]]] = None,
    stops_by_key: Optional[Mapping[Tuple[str, str], float]] = None,
    cooldown_inst_sides: Optional[set[Tuple[str, str]]] = None,
    as_of_ms: Optional[int] = None,
    round_trip_cost_bps: float = 14.0,
    cost_bps_by_symbol: Optional[Dict[str, float]] = None,
    playbook_policy: Optional[Mapping[str, Mapping[str, Any]]] = None,
    cadence_ms: int = 3_600_000,
    timestamp_ms: int = 0,
    macro_assessment: str = "",
) -> Tuple[OpportunityBundle, Dict[str, Any]]:
    """Convenience single-entry helper: build OpportunityBundle and allocate portfolio V3."""
    from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

    ver = version or {}
    mode = str(ver.get("mode") or "candidate_portfolio_v3")
    if playbook_policy is None:
        try:
            from astra_backend.playbook_registry import effective_playbook_policy

            playbook_policy = effective_playbook_policy(ver)
        except Exception:
            if ver.get("suite"):
                raise
            playbook_policy = {}

    if isinstance(live_positions, Mapping):
        pos_list = [dict(v) for v in live_positions.values() if isinstance(v, Mapping)]
    else:
        pos_list = [dict(v) for v in live_positions if isinstance(v, Mapping)]

    bundle = evaluate_rule_pool_bundle(
        list(packages),
        rules=rules or ver.get("rules"),
        min_net_rr=max(0.5, _sf(risk.get("min_rr"), 1.6)),
        max_gross_rr=max(0.5, _sf(risk.get("max_rr"), 2.8)) or 2.8,
        entry_policy=str(ver.get("entry_policy") or "original"),
        as_of_ms=as_of_ms,
        round_trip_cost_bps=round_trip_cost_bps,
        include_range_repricing=bool(ver.get("include_range_repricing")),
        allow_experimental=bool(ver.get("allow_experimental_playbooks")),
        open_positions=pos_list,
        playbook_policy=dict(playbook_policy) if playbook_policy else None,
        cost_bps_by_symbol=cost_bps_by_symbol,
    )
    allocated = allocate_portfolio_v3(
        bundle=bundle,
        packages=packages,
        live_positions=pos_list,
        pending_orders=pending_orders,
        equity_usdt=equity_usdt,
        free_margin_usdt=free_margin_usdt,
        risk=risk,
        playbook_policy=playbook_policy,
        veto_reviews=veto_reviews,
        position_reviews=position_reviews,
        strategy_mode=mode,
        instrument_specs=instrument_specs,
        stops_by_key=stops_by_key,
        cooldown_inst_sides=cooldown_inst_sides,
        cadence_ms=cadence_ms,
        timestamp_ms=timestamp_ms,
        macro_assessment=macro_assessment,
    )
    return bundle, allocated
