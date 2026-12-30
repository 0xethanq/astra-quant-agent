"""Cohesive support helpers extracted from ``scripts/trader/entry_execution.py``."""
from __future__ import annotations

import logging
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from astra_backend.config import env_str
from astra_backend.execution.entry_health import HEALTH_BLOCKS
from astra_backend.math_utils import safe_float

_logger = logging.getLogger(__name__)


def should_skip_demo_range_plan(ai_decision: Optional[Dict[str, Any]]) -> bool:
    """Skip 15M simulated range repricing when 4H dual-engine or chandelier exit is active."""
    if isinstance(ai_decision, dict) and (ai_decision.get("strategy_version") or ai_decision.get("dual_engine_setup")):
        return True
    try:
        from scripts.risk_constants import trading_parameter

        return bool(int(trading_parameter("ASTRA_CHANDELIER_4H_EXIT") or 0))
    except Exception:
        return False


def demo_range_plan(
    f: Dict[str, Any],
    ai_info: Dict[str, Any],
    decision: Dict[str, Any],
    *,
    precision: int,
    effective_atr_floor_ratio_fn: Callable[[str], float],
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Build simulated-mode CHOP range repricing plan when eligible."""
    context = ai_info.get("market_context") or {}
    regime = context.get("market_regime") or f.get("market_regime")
    if regime not in {"CHOP", "CHOP_RANGE"}:
        return None, ""
    from scripts.backtest.shadow_entries import build_entry_comparison
    from scripts.risk_constants import MIN_RISK_REWARD_RATIO, minimum_stop_loss_atr_multiplier

    comparison = build_entry_comparison(
        decision,
        context.get("structural_anchors") or {},
        price=f["price"],
        min_rr=MIN_RISK_REWARD_RATIO,
        min_stop_atr=minimum_stop_loss_atr_multiplier(),
        atr=max(float(context.get("atr") or 0), float(f.get("atr") or 0), float(f.get("atr_1h") or 0)),
        atr_floor_ratio=effective_atr_floor_ratio_fn(f.get("tier") or ""),
        precision=precision,
        market_regime=regime,
    ) or {}
    quote = comparison.get("structure_range_edge")
    if not quote:
        return None, f"模拟盘震荡入场跳过：{comparison.get('range_edge_reason', 'invalid_model_bracket')}"
    return {**quote, "anchor": comparison["invalidation_anchor"], "min_rr": comparison["min_net_rr"]}, ""


def refresh_actionable_bbo_impl(all_factors: Any, brain_cache: Any) -> None:
    """Refresh BBO prices on actionable candidates after LLM inference."""
    if not isinstance(all_factors, list) or not isinstance(brain_cache, dict):
        return
    need_ids = []
    for f in all_factors:
        if not isinstance(f, dict):
            continue
        iid = f.get("instId")
        if not iid:
            continue
        dec = (brain_cache.get(iid) or {}).get("decision") or {}
        if str(dec.get("action") or "").upper() in ("BUY_LONG", "SELL_SHORT"):
            need_ids.append(iid)
    if not need_ids:
        return
    try:
        try:
            from scripts.market_data_service import (
                fetch_ticker as _fetch_single_ticker,
                fetch_tickers_bulk as _fetch_bulk,
            )
        except ImportError:
            from market_data_service import (
                fetch_ticker as _fetch_single_ticker,
                fetch_tickers_bulk as _fetch_bulk,
            )
        import socket as _sock
        import sys as _sys

        if getattr(_sock.socket, "__module__", "") != "socket":
            return
        if "pytest" in _sys.modules and getattr(_fetch_bulk, "__module__", "").endswith("market_data_service"):
            return
        ticks = _fetch_bulk("SWAP", timeout=2.5) or {}
    except Exception:
        return
    for f in all_factors:
        if not isinstance(f, dict):
            continue
        iid = str(f.get("instId") or "")
        if not iid or iid not in need_ids:
            continue
        t = ticks.get(iid)
        if not isinstance(t, dict) and iid.endswith("-USDT-SWAP"):
            base_coin = iid[: -len("-USDT-SWAP")]
            t = ticks.get(f"{base_coin}_USDT") or ticks.get(f"{base_coin}USDT")
        if not isinstance(t, dict):
            try:
                if not (
                    "pytest" in _sys.modules
                    and getattr(_fetch_single_ticker, "__module__", "").endswith("market_data_service")
                ):
                    t = _fetch_single_ticker(iid, timeout=2.0)
            except Exception:
                t = None
        if not isinstance(t, dict):
            continue
        try:
            last_px = float(t.get("last") or t.get("lastPx") or 0.0)
            bid_px = float(t.get("bidPx") or t.get("bid") or 0.0)
            ask_px = float(t.get("askPx") or t.get("ask") or 0.0)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if last_px > 0:
            f["price"] = last_px
        has_real_bbo = bid_px > 0 and ask_px > 0 and ask_px >= bid_px and not (
            last_px > 0 and bid_px == last_px and ask_px == last_px
        )
        if has_real_bbo:
            f["bidPx"] = bid_px
            f["askPx"] = ask_px
        ref_px = last_px or float(f.get("price") or 0.0)
        if has_real_bbo:
            for ms in (
                f.get("microstructure"),
                (f.get("quant_factors") or {}).get("microstructure") if isinstance(f.get("quant_factors"), dict) else None,
            ):
                if isinstance(ms, dict):
                    ms["bid_px"] = bid_px
                    ms["ask_px"] = ask_px
                    if ref_px > 0:
                        ms["spread_bps"] = round((ask_px - bid_px) / ref_px * 10000.0, 4)


def resolve_confidence_tier_and_entry_plan(
    f: Dict[str, Any],
    ai_decision: Dict[str, Any],
    *,
    inst_id: str,
    apply_confidence_tier_fn: Callable[..., Any],
    trading_parameter_fn: Callable[[str], Any],
    out_log: Any,
    record_diag_fn: Callable[..., None],
) -> Tuple[bool, Dict[str, Any], Dict[str, Any]]:
    """Apply confidence tier sizing and assemble ``entry_plan`` for ``ai_decision``."""
    ai_act_raw = str(ai_decision.get("action") or "").upper()
    if (
        ai_decision.get("schema_version") == "llm_portfolio_v2"
        and ai_act_raw in {"BUY_LONG", "SELL_SHORT"}
        and trading_parameter_fn("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED")
    ):
        inst_cap = safe_float(f.get("max_leverage"))
        tier_input = ai_decision
        if ai_decision.get("_demo_trial"):
            # Select only the lowest band. Keep the measured score for every risk check.
            tier_input = {**ai_decision, "calibrated_confidence": trading_parameter_fn("ASTRA_MIN_ENTRY_CONFIDENCE")}
        tier = apply_confidence_tier_fn(tier_input, instrument_cap=inst_cap)
        if tier and ai_decision.get("_demo_trial"):
            tier["risk_weight_r"] = min(tier["risk_weight_r"], 0.25)
        if not tier:
            from scripts.trader.confidence_sizing import confidence_tier_plan

            raw_conf = safe_float(ai_decision.get("confidence"))
            eff_conf = safe_float(ai_decision.get("calibrated_confidence", raw_conf))
            plan = confidence_tier_plan(instrument_cap=inst_cap)
            if not plan:
                c_min = safe_float(trading_parameter_fn("ASTRA_MIN_ENTRY_CONFIDENCE"))
                c_mid = safe_float(trading_parameter_fn("ASTRA_MID_CONF_THRESHOLD"))
                c_high = safe_float(trading_parameter_fn("ASTRA_HIGH_CONF_THRESHOLD"))
                tier_reason = (
                    f"置信度分档门槛配置异常（入场={c_min:g}% / 常规={c_mid:g}% / 主攻={c_high:g}%，"
                    "须满足 入场 < 常规 < 主攻）"
                )
            else:
                tier_min = safe_float(plan[0]["confidence_range"][0])
                if abs(eff_conf - raw_conf) > 1e-6:
                    tier_reason = f"校准置信度 {eff_conf:.1f}%（原始 {raw_conf:.1f}%）< 分档入场门槛 {tier_min:g}%"
                else:
                    tier_reason = f"置信度 {eff_conf:.1f}% < 分档入场门槛 {tier_min:g}%"
            out_log.info("[置信度分档拦截] %s %s %s", f["name"], ai_act_raw, tier_reason)
            record_diag_fn(f.get("name"), "gate", eff_conf, tier_reason, inst_id=inst_id)
            return False, ai_decision, {}
        thesis = ai_decision.get("thesis_card") or {}
        horizon = safe_float(thesis.get("expected_horizon_hours")) if isinstance(thesis, dict) else 0.0
        ai_decision = {**ai_decision, **tier, "real_entry_atr": safe_float(f.get("atr_1h"))}
        if horizon > 0:
            ai_decision["expected_horizon_hours"] = horizon

    entry_plan_fields = ("dual_engine_setup", "trail_atr_mult", "atr_4h")
    if ai_decision.get("strategy_version"):
        from astra_backend.strategy_workbench import ENTRY_STRATEGY_FIELDS, ENTRY_V2_PLAN_FIELDS

        entry_plan_fields += ENTRY_STRATEGY_FIELDS
        if ai_decision.get("schema_version") == "llm_portfolio_v2" or ai_decision.get("playbook"):
            entry_plan_fields += ENTRY_V2_PLAN_FIELDS
    elif ai_decision.get("schema_version") == "llm_portfolio_v2" or ai_decision.get("playbook"):
        from astra_backend.strategy_workbench import ENTRY_V2_PLAN_FIELDS

        entry_plan_fields += ENTRY_V2_PLAN_FIELDS

    entry_plan = (
        {key: ai_decision[key] for key in entry_plan_fields if ai_decision.get(key) is not None}
        if (
            ai_decision.get("strategy_version")
            or ai_decision.get("dual_engine_setup")
            or ai_decision.get("schema_version") == "llm_portfolio_v2"
            or ai_decision.get("playbook")
        )
        else {}
    )
    return True, ai_decision, entry_plan


def extract_pyramiding_metrics(f: Dict[str, Any]) -> Tuple[float, str]:
    """Compute MACD acceleration percentage and OI quadrant for pyramiding gates."""
    t4 = f.get("trend_momentum", {}) or {}
    raw_pct = t4.get("macd_accel_pct") if t4.get("macd_accel_pct") is not None else f.get("macd_accel_pct")
    px_ref = float(f.get("price", 0.0) or 0.0)
    c_accel = (
        float(raw_pct or 0.0)
        if raw_pct is not None
        else ((float(t4.get("macd_accel", f.get("macd_accel", 0.0)) or 0.0) / px_ref * 100.0) if px_ref > 0 else 0.0)
    )
    oi_quadrant = str((f.get("smart_money_derivatives", {}) or {}).get("oi_price_quadrant") or f.get("oi_price_quadrant") or "")
    return c_accel, oi_quadrant


def attach_entry_venue_context(
    venue_ctx: Any,
    *,
    atr: float,
    f: Dict[str, Any],
    is_scale_in: bool,
    entry_plan: Dict[str, Any],
    guard: Any,
    range_plan: Any,
    ai_decision: Dict[str, Any],
    inst_id: str,
    logger: Any,
) -> None:
    """Attach ATR, entry plan, signal snapshot, and playbook metadata to ``venue_ctx``."""
    if not isinstance(venue_ctx, dict):
        return
    venue_ctx["atr"] = atr
    venue_ctx["tick_size"] = f.get("tickSz")
    if not is_scale_in and entry_plan:
        venue_ctx["entry_plan"] = dict(entry_plan)
    if f.get("lotSz") is not None:
        venue_ctx.setdefault("lot_sz", f["lotSz"])
    if f.get("minNotional") is not None:
        venue_ctx.setdefault("min_notional", f["minNotional"])
    try:
        from astra_backend.config import resolve_data_dir
        from scripts.trader.signal_snapshot import build_signal_snapshot as _build_entry_snap

        venue_ctx["signal_snapshot"] = _build_entry_snap(f, data_dir=str(resolve_data_dir()))
    except Exception as snap_exc:
        logger.warning("Failed to build entry signal_snapshot for %s: %s", inst_id, snap_exc)
    if guard is not None:
        venue_ctx["entry_guard"] = guard
    if range_plan:
        venue_ctx["demo_range_plan"] = range_plan
    for vk in (
        "confidence_tier", "execution_style", "suite_quote", "cycle_id", "playbook",
        "schema_version", "entry_watch_guard", "direction_review_evidence", "min_rr_floor",
    ):
        if ai_decision.get(vk):
            venue_ctx[vk] = ai_decision[vk]


def handle_accepted_protection_or_tracker(
    *,
    is_long: bool,
    is_scale_in: bool,
    inst_id: str,
    order_ref: Any,
    venue_ctx: Any,
    observed_order_type: str = "",
    f: Dict[str, Any],
    curr_pos: Any,
    actual_sz: float,
    trackers: Dict[str, Any],
    save_trackers_fn: Callable[[Dict[str, Any]], None],
    executed_actions: List[str],
    pending_inst_ids: set[str],
    reserved_slot_count: int,
    reserved_long_count: int,
    reserved_short_count: int,
    entries_blocked: bool,
) -> Tuple[bool, int, int, int, bool]:
    """Handle unverified protection fallback and tracker/reservation state updates."""
    protection = (venue_ctx or {}).get("protection_status")
    if protection in {"unverified", "safety_closed"}:
        executed_actions.append(
            f"[{f['name']}] 开仓单 {order_ref} 保护异常: {(venue_ctx or {}).get('protection_detail')}"
        )
        pending_inst_ids.add(inst_id)
        reserved_slot_count += 1
        if is_long:
            reserved_long_count += 1
        else:
            reserved_short_count += 1
        if protection == "unverified":
            entries_blocked = True
        return False, reserved_slot_count, reserved_long_count, reserved_short_count, entries_blocked

    if is_scale_in:
        side_key = "long" if is_long else "short"
        tracker = trackers.get(f"{inst_id}_{side_key}", {})
        ord_t = str(observed_order_type or (venue_ctx or {}).get("observed_order_type") or "").lower()
        if ord_t in ("limit", "post_only"):
            tracker["pending_scale_in"] = {
                "ord_id": str(order_ref),
                "base_sz": float(curr_pos.get("pos", 0.0) or 0.0),
                "added_sz": float(actual_sz or 0.0),
            }
        else:
            tracker["scale_count"] = tracker.get("scale_count", 0) + 1
            tracker["entry_sz"] = float(curr_pos.get("pos", 0.0) or 0.0) + float(actual_sz or 0.0)
            tracker.pop("pending_scale_in", None)
        save_trackers_fn(trackers)
    else:
        pending_inst_ids.add(inst_id)
        reserved_slot_count += 1
        if is_long:
            reserved_long_count += 1
        else:
            reserved_short_count += 1

    return True, reserved_slot_count, reserved_long_count, reserved_short_count, entries_blocked


def corr_risk_cap(
    max_portfolio_open_risk_r: float,
    trading_parameter_fn: Callable[[str], Any],
    *,
    env_key: str = "ASTRA_MAX_CORRELATED_RISK_R",
) -> float:
    """Resolve correlation risk R cap from env override or trading parameters."""
    raw_corr = env_str(env_key)
    if raw_corr != "":
        return float(raw_corr)
    return float(trading_parameter_fn(env_key) or max_portfolio_open_risk_r or 1.8)


def reset_cycle_budget_impl(
    cycle_budget: Dict[str, Any],
    pending_inst_ids: Any = None,
    pending_order_sides: Optional[Dict[str, str]] = None,
) -> None:
    """Reset per-cycle risk budget accumulator in place."""
    cycle_budget["open_risk_r"] = 0.0
    cycle_budget["used_margin"] = 0.0
    cycle_budget["pending_inst_ids"] = set(pending_inst_ids or ())
    cycle_budget["pending_order_sides"] = dict(pending_order_sides or {})
    cycle_budget["_pending_r"] = {}
    cycle_budget["_pending_m"] = {}
    cycle_budget["_legs"] = []
    cycle_budget["_pending_legs"] = {}


def record_entry_diagnostic_impl(
    entry_outcomes: Dict[str, Any],
    entry_diagnostics: List[Dict[str, Any]],
    name: Any,
    source: str,
    confidence: Any,
    reason: Any,
    *,
    inst_id: Any = None,
    logger: Any = _logger,
) -> None:
    """Record a diagnostic item without interrupting live execution."""
    try:
        if inst_id and source == "gate":
            entry_outcomes[inst_id] = {"status": "blocked", "reason": str(reason or "")[:300]}
        entry_diagnostics.append({
            "name": str(name or "?"),
            "source": str(source or "model"),
            "confidence": float(confidence or 0.0),
            "reason": str(reason or "")[:60],
        })
    except Exception as exc:
        logger.warning("Failed to record entry diagnostic for %s: %s", name, exc)


def record_submission_impl(
    cycle_budget: Dict[str, Any],
    entry_outcomes: Dict[str, Any],
    inst_id: str,
    accepted: bool,
    order_ref: Any,
    venue_ctx: Any,
) -> None:
    """Update cycle budget reservations and ``ENTRY_OUTCOMES`` after order submission."""
    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    pending_r = (cycle_budget.get("_pending_r") or {}).pop(inst_id, None)
    pend_m = float((cycle_budget.get("_pending_m") or {}).pop(inst_id, 0.0) or 0.0)
    pend_leg = (cycle_budget.get("_pending_legs") or {}).pop(inst_id, None)
    if accepted:
        if pending_r is None:
            cycle_budget.setdefault("pending_inst_ids", set()).add(inst_id)
        else:
            cycle_budget["open_risk_r"] += max(0.0, pending_r)
        if isinstance(pend_leg, tuple) and len(pend_leg) == 3:
            cycle_budget.setdefault("_legs", []).append(pend_leg)
        cycle_budget["used_margin"] = float(cycle_budget.get("used_margin") or 0.0) + max(0.0, pend_m)
        entry_outcomes[inst_id] = {
            "status": "submitted",
            "order_id": str(order_ref),
            "order_type": ctx.get("observed_order_type"),
            "entry_price": ctx.get("submitted_px"),
            "stop_loss": ctx.get("submitted_sl"),
            "take_profit": ctx.get("submitted_tp"),
        }
        if ctx.get("protection_status"):
            entry_outcomes[inst_id].update(
                protection_status=ctx["protection_status"], protection_detail=ctx.get("protection_detail")
            )
        if ctx.get("entry_plan"):
            entry_outcomes[inst_id].update(ctx["entry_plan"])
    elif isinstance(order_ref, str) and (order_ref in HEALTH_BLOCKS or order_ref == "health_budget"):
        entry_outcomes[inst_id] = {"status": "blocked", "reason_code": order_ref}
    elif ctx.get("observed_order_type"):
        entry_outcomes[inst_id] = {"status": "submit_unverified", "reason_code": "no_order_confirmation"}
        if ctx.get("ambiguous_cl_ord_id"):
            entry_outcomes[inst_id]["client_order_id"] = ctx["ambiguous_cl_ord_id"]
    else:
        entry_outcomes[inst_id] = {"status": "blocked", "reason": str(order_ref or "")[:300]}


def evaluate_entry_cooldown_and_action(
    f: Dict[str, Any],
    *,
    ai_act: str,
    ai_conf: float,
    ai_reason: str,
    ai_decision: Dict[str, Any],
    inst_id: str,
    curr_pos: Any,
    rev_cd_fn: Callable[[str, bool], Tuple[bool, int]],
    streak_cd_fn: Callable[[bool], Tuple[bool, int]],
    record_diag_fn: Callable[..., None],
    out_log: Any,
    stop_cd_fn: Optional[Callable[[str, bool], bool]] = None,
) -> Tuple[bool, str, str, str]:
    """Evaluate stop-cooldown / streak gates and resolve final action & tags."""
    cooldown_map = f.get("_stop_cooldown")
    if isinstance(cooldown_map, dict):
        cd_hit = (
            (ai_act == "BUY_LONG" and bool(cooldown_map.get("long")))
            or (ai_act == "SELL_SHORT" and bool(cooldown_map.get("short")))
        )
    elif stop_cd_fn is not None and ai_act in ["BUY_LONG", "SELL_SHORT"] and not curr_pos:
        cd_hit = bool(stop_cd_fn(inst_id, ai_act == "BUY_LONG"))
    else:
        cd_hit = False
    rev_cd_hit, rev_cd_min = (
        rev_cd_fn(inst_id, ai_act == "BUY_LONG")
        if ai_act in ["BUY_LONG", "SELL_SHORT"] and not cd_hit and not curr_pos
        else (False, 0)
    )
    dir_streak_hit, dir_streak_cnt = (
        streak_cd_fn(ai_act == "BUY_LONG")
        if ai_act in ["BUY_LONG", "SELL_SHORT"] and not cd_hit and not rev_cd_hit and not curr_pos
        else (False, 0)
    )
    if ai_act in ["BUY_LONG", "SELL_SHORT"] and (cd_hit or rev_cd_hit or dir_streak_hit):
        if dir_streak_hit and not cd_hit and not rev_cd_hit:
            dir_label = "做多" if ai_act == "BUY_LONG" else "做空"
            strat_tag = f"⏸️ 同向连亏冷却({ai_act})"
            strat_desc = f"【同向连亏熔断】近6h全池{dir_label}已发生{dir_streak_cnt}波独立止损，暂停同向开仓2h"
            out_log.info("[同向连亏熔断] %s %s 近6h同向止损%s波，强行置为 HOLD", f["name"], ai_act, dir_streak_cnt)
        elif rev_cd_hit and not cd_hit:
            strat_tag = f"⏸️ 止损防反手冷却({ai_act})"
            strat_desc = f"【风控防反手冷却】标的反向刚触发止损({rev_cd_min}m内)，拦截立即反手 {ai_act}"
            out_log.info("[止损防反手冷却] %s %s 反向刚止损(%sm内)，强行置为 HOLD", f["name"], ai_act, rev_cd_min)
        else:
            strat_tag = f"⏸️ 止损冷却拦截({ai_act})"
            strat_desc = f"【风控冷却拦截】标的发生硬止损尚在冷却期内，拦截 LLM {ai_act}"
            out_log.info("[止损冷却拦截] %s %s 尚在止损冷却期内，强行置为 HOLD", f["name"], ai_act)
        record_diag_fn(f.get("name"), "gate", ai_conf, strat_desc, inst_id=inst_id)
        return False, "HOLD", strat_tag, strat_desc
    if ai_act in ["BUY_LONG", "SELL_SHORT"]:
        strat_tag = f"🧠 AI大脑({ai_act})"
        strat_desc = f"【AI全权决策】{ai_reason}"
        out_log.info("[AI Brain 全权指令] %s AI 直接指示 %s (置信度=%s%%, 理由: %s)", f["name"], ai_act, ai_conf, ai_reason)
        return True, ai_act, strat_tag, strat_desc
    strat_tag = "🤖 AI观望"
    strat_desc = f"AI大脑判定当前无高确定性机会({ai_reason})"
    record_diag_fn(
        f.get("name"),
        (
            "omitted"
            if str(ai_decision.get("decision_source", "model")) == "omitted"
            else "gate"
            if ai_decision.get("gate_blocked")
            else "model"
        ),
        ai_conf,
        (ai_decision.get("gate_reason") if ai_decision.get("gate_blocked") else ai_reason),
        inst_id=inst_id,
    )
    return False, "HOLD", strat_tag, strat_desc


def resolve_clamped_leverage_and_size(
    f: Dict[str, Any],
    ai_decision: Dict[str, Any],
    *,
    inst_id: str,
    curr_pos: Any,
    ct_val: float,
    price: float,
    base_sz: float,
    usdt_available: float,
    min_leverage: float,
    max_leverage: float,
    clamp_ai_leverage_fn: Callable[..., Tuple[float, bool]],
    size_for_decision_fn: Callable[..., float],
    quantize_size_fn: Any,
    max_size_within_margin_fn: Any,
    entry_outcomes: Dict[str, Any],
    out_log: Any,
) -> Tuple[bool, float, float, float, float, float]:
    """Clamp leverage, compute minimum unit margin guard, and resolve order size."""
    actual_sz = base_sz
    ai_margin = float(ai_decision.get("margin_usdt", 0.0) or 0.0)
    ai_lever = float(ai_decision.get("leverage", 3) or 3)
    try:
        inst_lever_cap = float(f.get("max_leverage") or 0.0)
    except (TypeError, ValueError):
        inst_lever_cap = 0.0
    ai_lever_raw = ai_lever
    ai_lever, lever_tightened = clamp_ai_leverage_fn(
        ai_lever, min_leverage=min_leverage, max_leverage=max_leverage, inst_lever_cap=inst_lever_cap
    )
    if lever_tightened:
        out_log.info("[杠杆闸门] %s 池内单标的杠杆上限 %gx < 全局 %gx，已按池值收紧", f["name"], inst_lever_cap, ai_lever_raw)
    if abs(ai_lever - float(ai_decision.get("leverage", 3) or 3)) > 1e-9:
        out_log.info(
            "[杠杆闸门] %s AI 裁决杠杆 %sx 超出配置区间 [%gx, %gx]，已夹至 %gx",
            f["name"], ai_decision.get("leverage"), float(min_leverage or 0), float(max_leverage or 0), ai_lever,
        )
    min_sz = float(f.get("minSz", 1) or 1)
    step_sz = float(f.get("lotSz") or min_sz)
    if ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0:
        min_unit_margin = (float(price) * float(ct_val) * min_sz) / float(ai_lever)
        _ceil_margin = math.ceil(min_unit_margin * 100.0 - 1e-9) / 100.0
        if 0 < ai_margin < min_unit_margin and usdt_available >= _ceil_margin and ai_margin >= min_unit_margin * 0.65:
            ai_margin = _ceil_margin
    if not curr_pos and ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0 and float(f.get("sz") or 0.0) >= min_sz:
        one_lot_margin = (float(price) * float(ct_val) * min_sz) / float(ai_lever)
        if ai_margin < one_lot_margin:
            ai_margin = 0.0
    actual_sz = size_for_decision_fn(
        ai_margin=ai_margin, ai_lever=ai_lever, price=price, ct_val=ct_val,
        step_sz=step_sz, base_sz=base_sz, usdt_available=usdt_available,
        actual_sz=actual_sz, quantize_size=quantize_size_fn, max_size_within_margin=max_size_within_margin_fn,
    )
    if 0 < actual_sz < min_sz:
        actual_sz = 0.0
    if actual_sz <= 0:
        entry_outcomes[inst_id] = {"status": "blocked", "reason_code": "size_below_minimum"}
        if f.get("size_below_exchange_min") or ai_margin > 0:
            min_notional = step_sz * ct_val * float(f.get("price", 0.0) or 0.0)
            out_log.info(
                "[仓位跳过] %s 按风险预算推导的仓位低于交易所最小下单名义 %.2fU(可用余额 %s, 单笔风险额 %sU)，本周期不交易该标的",
                f["name"], min_notional, usdt_available, f["risk_per_trade_usd"],
            )
        return False, actual_sz, ai_margin, ai_lever, step_sz, inst_lever_cap
    return True, actual_sz, ai_margin, ai_lever, step_sz, inst_lever_cap


def log_size_below_minimum(
    f: Dict[str, Any],
    *,
    inst_id: str,
    step_sz: float,
    ct_val: float,
    ai_margin: float,
    usdt_available: float,
    entry_outcomes: Dict[str, Any],
    out_log: Any,
) -> None:
    """Record size-below-minimum outcome and log user-facing notional message."""
    entry_outcomes[inst_id] = {"status": "blocked", "reason_code": "size_below_minimum"}
    if f.get("size_below_exchange_min") or ai_margin > 0:
        min_notional = step_sz * ct_val * float(f.get("price", 0.0) or 0.0)
        out_log.info(
            "[仓位跳过] %s 按风险预算推导的仓位低于交易所最小下单名义 %.2fU(可用余额 %s, 单笔风险额 %sU)，本周期不交易该标的",
            f["name"],
            min_notional,
            usdt_available,
            f["risk_per_trade_usd"],
        )


def apply_min_lot_margin_floor(
    ai_margin: float,
    *,
    ai_lever: float,
    f: Dict[str, Any],
    ct_val: float,
    step_sz: float,
    usdt_available: float,
    curr_pos: Any,
    min_sz: float = 0.0,
) -> float:
    """Apply 1-lot nominal floor/reset for margin sizing before ``size_for_decision``."""
    eff_min = float(min_sz or step_sz)
    if ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0:
        min_unit_margin = (float(f["price"]) * float(ct_val) * eff_min) / float(ai_lever)
        _ceil_margin = math.ceil(min_unit_margin * 100.0 - 1e-9) / 100.0
        if 0 < ai_margin < min_unit_margin and usdt_available >= _ceil_margin and ai_margin >= min_unit_margin * 0.65:
            ai_margin = _ceil_margin
    if not curr_pos and ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0 and float(f.get("sz") or 0.0) >= eff_min:
        one_lot_margin = (float(f["price"]) * float(ct_val) * eff_min) / float(ai_lever)
        if ai_margin < one_lot_margin:
            ai_margin = 0.0
    return ai_margin


def prepare_scale_in_metrics(f: Dict[str, Any], curr_pos: Dict[str, Any]) -> Tuple[float, float, float, float, float, str]:
    """Extract position profit/avgPx/margin and momentum fields for pyramiding."""
    c_accel, oi_quadrant = extract_pyramiding_metrics(f)
    return (
        float(curr_pos.get("upl", 0.0) or 0.0),
        float(curr_pos.get("uplRatio", 0.0) or 0.0),
        float(curr_pos.get("avgPx", 0.0) or 0.0),
        float(curr_pos.get("margin", 0.0) or 0.0),
        c_accel,
        oi_quadrant,
    )


def resolve_entry_guard_and_range_plan(
    f: Dict[str, Any],
    ai_decision: Dict[str, Any],
    ai_info: Dict[str, Any],
    *,
    inst_id: str,
    ai_act: str,
    ai_conf: float,
    curr_pos: Any,
    pending_inst_ids: set[str],
    entry_plan: Dict[str, Any],
    prec: int,
    simulated: bool,
    trend_guard_ok_fn: Callable[[float, Any], bool],
    skip_demo_fn: Callable[[Optional[Dict[str, Any]]], bool],
    demo_range_fn: Callable[..., Tuple[Optional[Dict[str, Any]], str]],
    range_playbook: str,
    record_diag_fn: Callable[..., None],
    entry_outcomes: Dict[str, Any],
    out_log: Any,
) -> Tuple[bool, Any, Optional[Dict[str, Any]]]:
    """Validate post-refresh trend guard and resolve v2 or demo range plan."""
    guard = ai_decision.get("entry_guard") if ai_decision.get("strategy_mode") in {"quant", "hybrid"} else None
    if guard is not None and not trend_guard_ok_fn(f["price"], guard):
        record_diag_fn(f.get("name"), "gate", ai_conf, "行情保护：最新成交价超出确认区间", inst_id=inst_id)
        entry_outcomes[inst_id] = {"status": "blocked", "reason_code": "trend_guard_quote"}
        return False, guard, None

    range_plan = None
    v2_range = ai_decision.get("playbook") == range_playbook and (
        "llm_portfolio_v2" in (ai_decision.get("schema_version"), ai_decision.get("strategy_mode"))
    )
    if v2_range:
        if curr_pos:
            record_diag_fn(f.get("name"), "gate", ai_conf, "range_requires_flat_position", inst_id=inst_id)
            return False, guard, None
        entry_plan["range_setup_15m"] = f.get("range_setup_15m")
    elif not curr_pos and inst_id not in pending_inst_ids and simulated and not skip_demo_fn(ai_decision):
        range_plan, range_reason = demo_range_fn(f, ai_info, ai_decision, precision=prec)
        if range_reason:
            record_diag_fn(f.get("name"), "gate", ai_conf, range_reason, inst_id=inst_id)
            return False, guard, None
        if range_plan:
            out_log.info(
                "[模拟盘震荡候选] %s %s 限价=%g SL=%g TP=%g",
                f["name"], ai_act, range_plan["entry"], range_plan["stop"], range_plan["target"],
            )
    return True, guard, range_plan


def check_scale_in_eligibility(
    *,
    is_long: bool,
    f: Dict[str, Any],
    curr_pos: Dict[str, Any],
    inst_id: str,
    trackers: Dict[str, Any],
    ai_margin: float,
    actual_sz: float,
    ct_val: float,
    ai_lever: float,
    ai_conf: float,
    pyramiding_gate_fn: Callable[..., Tuple[bool, bool]],
    max_scale_in_count: int,
    min_scale_in_profit_ratio: float,
    min_scale_in_confidence: float,
    asset_margin_cap: float,
    out_log: Any,
) -> Tuple[bool, bool]:
    """Run fail-closed tracker check and ``pyramiding_gate`` for an existing position."""
    side_key = "long" if is_long else "short"
    tracker = trackers.get(f"{inst_id}_{side_key}", {})
    if not tracker:
        out_log.warning(
            "[Pyramiding] %s 追踪器缺失 ⇒ 无法核验已加仓次数，按 fail-closed 视同已达上限（宁可不加，不可无限加）",
            f["name"],
        )
    scale_count = int(tracker.get("scale_count", 0)) if tracker else max_scale_in_count
    trailing_sl = float(tracker.get("trailingStopPx", 0.0) or 0.0)
    c_accel, oi_quadrant = extract_pyramiding_metrics(f)
    return pyramiding_gate_fn(
        is_long=is_long, f=f,
        pos_upl=float(curr_pos.get("upl", 0.0) or 0.0),
        pos_upl_ratio=float(curr_pos.get("uplRatio", 0.0) or 0.0),
        pos_avg_px=float(curr_pos.get("avgPx", 0.0) or 0.0),
        curr_margin=float(curr_pos.get("margin", 0.0) or 0.0),
        trailing_sl=trailing_sl, scale_count=scale_count, c_accel=c_accel,
        oi_quadrant=oi_quadrant, ai_margin=ai_margin, actual_sz=actual_sz,
        ct_val=ct_val, ai_lever=ai_lever, ai_conf=ai_conf,
        min_scale_in_profit_ratio=min_scale_in_profit_ratio,
        max_scale_in_count=max_scale_in_count,
        min_scale_in_confidence=min_scale_in_confidence,
        asset_margin_cap=asset_margin_cap,
    )
