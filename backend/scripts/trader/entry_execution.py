"""开仓扫描执行（`execute_portfolio` 相位 4 的入场循环）。

封装入场循环与保护价处理，所有外围状态、配置常量与依赖均通过同名参数传入；
集合及列表通过原地变更向调用方回传结果。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

try:
    from scripts.risk_constants import (
        MAX_PORTFOLIO_OPEN_RISK_R,
        COUNTER_4H_RISK_SCALE,
        COUNTER_4H_MIN_CONFIDENCE,
        RISK_PER_TRADE_EQUITY_RATIO,
        MAX_RISK_PER_TRADE_USDT,
        effective_atr_floor_ratio,
    )
except Exception:
    try:
        from risk_constants import (
            MAX_PORTFOLIO_OPEN_RISK_R,
            COUNTER_4H_RISK_SCALE,
            COUNTER_4H_MIN_CONFIDENCE,
            RISK_PER_TRADE_EQUITY_RATIO,
            MAX_RISK_PER_TRADE_USDT,
            effective_atr_floor_ratio,
        )
    except Exception:
        MAX_PORTFOLIO_OPEN_RISK_R = 3.0
        COUNTER_4H_RISK_SCALE = 0.5
        COUNTER_4H_MIN_CONFIDENCE = 80.0
        RISK_PER_TRADE_EQUITY_RATIO = 0.02
        MAX_RISK_PER_TRADE_USDT = 0.0
        def effective_atr_floor_ratio(tier: str = "") -> float:
            return {"tier_1_bluechip": 0.005, "tier_2_momentum": 0.008, "tier_3_high_vol": 0.012}.get(str(tier or ""), 0.008)

from astra_backend.execution import demo_trial
from astra_backend.math_utils import safe_float
from scripts.factors.dual_engine import trend_guard_quote_ok
from scripts.factors.range_repricing import (
    RANGE_PLAYBOOK,
)
from scripts.risk_constants import (
    macro_counter_min_confidence,
    macro_counter_filter_enabled,
    max_initial_entry_risk_r,
    trading_parameter,
)
from scripts.okx_runtime import current_environment
from scripts.trader.scenario_exit import fixed_range_exit
from scripts.trader.confidence_sizing import apply_confidence_tier
from scripts.trader.entry_guards import (
    apply_phase2b_entry_risk_controls_impl,
    collect_open_risk_legs,
    extract_btc_beta,
    factor_4h_bias,
    is_counter_4h,
    is_direction_stop_streak_active,
    is_in_whipsaw_reverse_cooldown,
    is_macro_leader_counter_trend,
)
from scripts.trader.entry_support import (
    apply_min_lot_margin_floor,
    attach_entry_venue_context,
    corr_risk_cap,
    demo_range_plan,
    evaluate_entry_cooldown_and_action,
    handle_accepted_protection_or_tracker,
    log_size_below_minimum,
    prepare_scale_in_metrics,
    record_entry_diagnostic_impl,
    record_submission_impl,
    refresh_actionable_bbo_impl,
    reset_cycle_budget_impl,
    resolve_confidence_tier_and_entry_plan,
    resolve_entry_guard_and_range_plan,
    should_skip_demo_range_plan,
)

try:
    from scripts.trader.sizing import (
        size_for_stop_risk,
        estimate_portfolio_open_risk_r,
        resolve_account_equity_usdt,
    )
except Exception:
    from trader.sizing import (
        size_for_stop_risk,
        estimate_portfolio_open_risk_r,
        resolve_account_equity_usdt,
    )


def submitted_bracket(venue_ctx: Any, px: float, tp_px: float,
                      sl_px: float) -> Tuple[float, float, float]:
    """取**实际提交**给交易所的三价，用于通知。

    为什么需要：市价档下 `submit_protected_limit_order` 会先把三价按现价重锚再发单，
    而调用点手里的 `limit_px/tp_px/sl_px` 仍是**计划值**。通知若用计划值，
    告诉用户的就是一张**并不存在**的保护网 —— 计划是回踩挂单时（多单计划 100000
    而现价 110000），通知说"止损 95000"，真实成交价却是 110000、实收止损 104500，
    看通知会误以为止损已被击穿。

    取值口径：下单函数把实提三价回写进 `venue_ctx`（它本来就是本路径的可变上下文）。
    字段缺失（限价档、或旧调用方未回写）时**逐位退回原值**，行为与改动前一致 ——
    故本函数对既有调用方是**零行为变更**的。
    """
    if isinstance(venue_ctx, dict):
        return (venue_ctx.get("submitted_px", px),
                venue_ctx.get("submitted_tp", tp_px),
                venue_ctx.get("submitted_sl", sl_px))
    return px, tp_px, sl_px


#: 本轮「观望 / 拦单」明细条目（每条包含 name、source、confidence、reason）。
#: - `source="model"` 模型主动观望
#: - `source="gate"`  执行层或物理层拦截开仓意图
#: - `source="omitted"` 该标的未出现在模型响应中（按 fail-closed 兜底）
ENTRY_OUTCOMES = {}
ENTRY_DIAGNOSTICS = []          # list[dict]，键见下方说明
_CYCLE_BUDGET: Dict[str, Any] = {
    "open_risk_r": 0.0,
    "used_margin": 0.0,
    "pending_inst_ids": set(),
    "_pending_r": {},
    "_pending_m": {},
    "_legs": [],
    "_pending_legs": {},
}


def _reset_cycle_budget(pending_inst_ids: Any = None, pending_order_sides: Optional[Dict[str, str]] = None) -> None:
    reset_cycle_budget_impl(_CYCLE_BUDGET, pending_inst_ids, pending_order_sides)


def _record_entry_diagnostic(name, source, confidence, reason, *, inst_id=None):
    """记录一条观望/拦单明细（失败**绝不**影响交易：调用方只写不读）。"""
    record_entry_diagnostic_impl(
        ENTRY_OUTCOMES, ENTRY_DIAGNOSTICS, name, source, confidence, reason,
        inst_id=inst_id, logger=_logger,
    )


def _record_submission(inst_id, accepted, order_ref, venue_ctx):
    record_submission_impl(_CYCLE_BUDGET, ENTRY_OUTCOMES, inst_id, accepted, order_ref, venue_ctx)


def _is_counter_4h(is_long: bool, f: Dict[str, Any]) -> bool:
    """判定开仓方向是否逆 4H 宏观趋势（兼顾 factors.py 布尔字段与文本字段）。"""
    return is_counter_4h(is_long, f)


def _factor_4h_bias(item: Dict[str, Any]) -> str:
    """返回单个因子字典的 4H 方向 ('bull' | 'bear' | 'neutral')。"""
    return factor_4h_bias(item)


def _is_macro_leader_counter_trend(
    is_long: bool,
    f: Dict[str, Any],
    all_factors: Optional[List[Dict[str, Any]]],
) -> Tuple[bool, str]:
    """联动 BTC/ETH 大盘 4H 方向：防山寨币因局部 4H 滞后在大盘单边熊市里逆势群多。"""
    return is_macro_leader_counter_trend(
        is_long, f, all_factors, macro_counter_enabled=bool(macro_counter_filter_enabled()),
    )


def _is_in_whipsaw_reverse_cooldown(inst_id: str, is_long: bool) -> Tuple[bool, int]:
    """判定同标的反向是否在止损后防打脸冷却期内（防硬止损/云端止损后立刻反手遭双杀）。"""
    rev_min = 0
    try:
        from scripts.trader.cycle_orchestrator import resolve_trader_facade
        from scripts.risk_constants import trading_parameter
        rev_min = int(trading_parameter("ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES") or 0)
        _aft_mod = resolve_trader_facade()
        cd_file = getattr(_aft_mod, "STOP_COOLDOWN_FILE", None) if _aft_mod is not None else None
        try:
            env_mode = str(current_environment().mode or "")
        except Exception:
            env_mode = ""
        return is_in_whipsaw_reverse_cooldown(
            inst_id, is_long, rev_minutes=rev_min, cooldown_file=cd_file, environment=env_mode,
        )
    except Exception as exc:
        _logger.warning("Whipsaw reverse cooldown wrapper failed for %s; fail-closed: %s", inst_id, exc)
        return True, max(1, rev_min or 60)


def _is_direction_in_streak_cooldown(is_long: bool) -> Tuple[bool, int]:
    """判定同方向全池近期是否连续止损 ≥3 次（防单边逼空连续止损反手）。"""
    try:
        from scripts.trader.cycle_orchestrator import resolve_trader_facade
        _aft_mod = resolve_trader_facade()
        cd_file = getattr(_aft_mod, "STOP_COOLDOWN_FILE", None) if _aft_mod is not None else None
        try:
            env_mode = str(current_environment().mode or "")
        except Exception:
            env_mode = ""
        return is_direction_stop_streak_active(
            is_long, cooldown_file=cd_file, environment=env_mode,
        )
    except Exception as exc:
        _logger.warning("Direction stop-streak cooldown wrapper failed (is_long=%s); fail-closed: %s", is_long, exc)
        return True, 120


def _extract_btc_beta(f: Optional[Dict[str, Any]]) -> float:
    return extract_btc_beta(f)


def _collect_open_risk_legs(
    *,
    all_factors: Optional[List[Dict[str, Any]]],
    trackers: Optional[Dict[str, Any]],
    equity_usdt: float,
    risk_per_trade_ratio: float,
    max_risk_per_trade_usdt: float,
    pending_inst_ids: Any = None,
) -> Tuple[List[float], List[float], List[float]]:
    return collect_open_risk_legs(
        all_factors=all_factors,
        trackers=trackers,
        equity_usdt=equity_usdt,
        risk_per_trade_ratio=risk_per_trade_ratio,
        max_risk_per_trade_usdt=max_risk_per_trade_usdt,
        pending_inst_ids=pending_inst_ids,
        cycle_budget=_CYCLE_BUDGET,
    )


def _apply_phase2b_entry_risk_controls(
    *, is_long: bool, f: Dict[str, Any], ai_conf: float, limit_px: float, sl_px: float,
    actual_sz: float, ai_margin: float, ai_lever: float, ct_val: float, step_sz: float,
    min_sz: float, usdt_available: float, asset_margin_cap: float,
    all_factors: Optional[List[Dict[str, Any]]], trackers: Optional[Dict[str, Any]],
    is_scale_in: bool = False, ai_decision: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, float, float, str]:
    """Phase 2B 入场风控前置：自身+大盘逆4H过滤缩放 + 最小SL带宽检查 + 组合在途总风险R上限 + 相关性R + 1R仓位。"""
    from scripts.risk_constants import minimum_stop_loss_atr_multiplier

    corr_cap = corr_risk_cap(
        float(MAX_PORTFOLIO_OPEN_RISK_R or 1.8), trading_parameter, env_key="ASTRA_MAX_CORRELATED_RISK_R",
    )
    return apply_phase2b_entry_risk_controls_impl(
        is_long=is_long, f=f, ai_conf=ai_conf, limit_px=limit_px, sl_px=sl_px,
        actual_sz=actual_sz, ai_margin=ai_margin, ai_lever=ai_lever, ct_val=ct_val,
        step_sz=step_sz, min_sz=min_sz, usdt_available=usdt_available,
        asset_margin_cap=asset_margin_cap, all_factors=all_factors, trackers=trackers,
        is_scale_in=is_scale_in, ai_decision=ai_decision, cycle_budget=_CYCLE_BUDGET,
        counter_4h_min_confidence=float(COUNTER_4H_MIN_CONFIDENCE),
        counter_4h_risk_scale=float(COUNTER_4H_RISK_SCALE),
        max_portfolio_open_risk_r=float(MAX_PORTFOLIO_OPEN_RISK_R),
        risk_per_trade_equity_ratio=float(RISK_PER_TRADE_EQUITY_RATIO),
        max_risk_per_trade_usdt=float(MAX_RISK_PER_TRADE_USDT), corr_cap=corr_cap,
        min_sl_mult=float(minimum_stop_loss_atr_multiplier()),
        macro_counter_enabled=bool(macro_counter_filter_enabled()),
        macro_counter_min_conf=float(macro_counter_min_confidence()),
        max_initial_entry_r=float(max_initial_entry_risk_r()),
        atr_floor_ratio=float(effective_atr_floor_ratio(str((f or {}).get("tier") or ""))),
        apply_confidence_tier_fn=apply_confidence_tier, resolve_equity_fn=resolve_account_equity_usdt,
        estimate_open_risk_fn=estimate_portfolio_open_risk_r, size_for_stop_risk_fn=size_for_stop_risk,
        collect_legs_fn=_collect_open_risk_legs,
    )


def _should_skip_demo_range_plan(ai_decision: Optional[Dict[str, Any]]) -> bool:
    """4H 双引擎或吊灯模式下跳过 15M 震荡区间模拟计划改价。"""
    return should_skip_demo_range_plan(ai_decision)


def _demo_range_plan(f, ai_info, decision, *, precision):
    return demo_range_plan(
        f, ai_info, decision, precision=precision, effective_atr_floor_ratio_fn=effective_atr_floor_ratio,
    )


def _refresh_actionable_bbo(all_factors: Any, brain_cache: Any) -> None:
    """LLM 推理（30-240s）结束后、入场扫描前重采可开仓标的 BBO，消除盘口漂移。"""
    refresh_actionable_bbo_impl(all_factors, brain_cache)


def execute_entry_scan(*, all_factors, brain_cache, cb_active, entries_blocked,
        executed_actions, pending_inst_ids, trackers, usdt_available, ASSET_MARGIN_CAP,
        reserved_long_count, reserved_short_count, reserved_slot_count, ASSET_CLASS_PROFILES,
        MAX_CONCURRENT_POSITIONS, MAX_LEVERAGE, MAX_SAME_DIRECTION_POSITIONS,
        MAX_SCALE_IN_COUNT, MIN_ENTRY_CONFIDENCE, MIN_LEVERAGE, MIN_SCALE_IN_CONFIDENCE,
        MIN_SCALE_IN_PROFIT_RATIO, build_order_intent, clamp_ai_leverage, entry_action_message,
        entry_failure_message, equity_margin_cap, evaluate_asset_signal, instrument_profile,
        is_tradfi_market_liquid, load_adaptive_config, max_size_within_margin,
        normalize_bracket_prices, notify_trade_open, order_margin_gate, pyramiding_gate,
        quantize_size, resolve_entry_prices, save_trackers, size_for_decision,
        submit_protected_limit_order, trade_open_kwargs, venue_executed_facts,
        pending_order_sides=None):
    # 每轮清空：明细只描述**本轮**（调用方写日志时取走，见 scripts/ai_factor_trader.py）
    ENTRY_DIAGNOSTICS.clear()
    ENTRY_OUTCOMES.clear()
    _reset_cycle_budget(pending_inst_ids, pending_order_sides)
    _refresh_actionable_bbo(all_factors, brain_cache)

    trials = {}
    if not cb_active and not entries_blocked and isinstance(brain_cache, dict):
        for factor in all_factors or ():
            iid = factor.get("instId")
            info = brain_cache.get(iid) or {}
            if (not factor.get("position") and iid not in pending_inst_ids
                    and demo_trial.candidate(info, iid, MIN_ENTRY_CONFIDENCE)
                    and trading_parameter("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED")
                    and trading_parameter("ASTRA_MIN_ENTRY_CONFIDENCE") == MIN_ENTRY_CONFIDENCE):
                trial = demo_trial.qualify(info, iid, current_environment(), MIN_ENTRY_CONFIDENCE)
                if trial:
                    trials[iid] = trial

    def _rank_key(pair):
        idx, item = pair
        iid = item.get("instId") if isinstance(item, dict) else None
        dec = ((brain_cache.get(iid) or {}).get("decision") or {}) if (isinstance(brain_cache, dict) and iid) else {}
        try:
            rk = int(dec.get("portfolio_rank") or 999)
        except (TypeError, ValueError):
            rk = 999
        return (iid in trials, rk if rk > 0 else 999, idx)

    ordered_factors = [item for _, item in sorted(enumerate(all_factors or []), key=_rank_key)]
    for f in ordered_factors:
        inst_id = f.get("instId")
        asset_type = f.get("type", "crypto")
        if not is_tradfi_market_liquid(asset_type):
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "session_closed"}
            continue

        if f.get("market_data_valid") is False:
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "invalid_data"}
            _out_log.warning("[行情闸门] %s 行情数据不完整或指标缺失，禁止开仓", f["name"])
            continue

        score, action, reasons, strat_tag, strat_desc = evaluate_asset_signal(f)
        inst_id = f["instId"]
        curr_pos = f["position"]
        prec = f["precision"]
        ct_val = f["ctVal"]
        profile = ASSET_CLASS_PROFILES.get(asset_type, ASSET_CLASS_PROFILES["crypto"])

        adaptive_cfg = load_adaptive_config()
        # P2-5：池条目 per-instrument 参数优先
        _inst_profile = instrument_profile(f, asset_type)
        tp_mult = adaptive_cfg.get("tp_atr_mult", _inst_profile.get("tp_atr_mult", 2.2))
        sl_mult = adaptive_cfg.get("sl_atr_mult", _inst_profile.get("sl_atr_mult", 1.3))

        atr = max(f["atr"], f["price"] * 0.005)
        min_prof = adaptive_cfg.get("min_profit_ratio", profile.get("min_profit_ratio", 0.008))
        tp_dist = max(atr * tp_mult, f["price"] * min_prof)
        sl_dist = atr * sl_mult

        # Gate 1: LLM AI Brain Full Execution Authority
        # When AI Brain is active, AI Brain is the SOLE decider for action, leverage, margin, and TP/SL.
        ai_info = brain_cache.get(inst_id) if isinstance(brain_cache, dict) else None
        if not ai_info or "decision" not in ai_info:
            _out_log.info("[AI Brain 全权拦截] %s 本轮无有效新鲜 AI 决策，禁止开仓", f["name"])
            _record_entry_diagnostic(f.get("name"), "omitted", 0.0, "本轮无有效新鲜 AI 决策")
            continue

        trial = trials.get(inst_id)
        ai_decision = {**ai_info["decision"], "_demo_trial": trial}
        _tier_ok, ai_decision, entry_plan = resolve_confidence_tier_and_entry_plan(
            f, ai_decision, inst_id=inst_id, apply_confidence_tier_fn=apply_confidence_tier,
            trading_parameter_fn=trading_parameter, out_log=_out_log,
            record_diag_fn=_record_entry_diagnostic,
        )
        if not _tier_ok:
            continue
        if trial:
            entry_plan.update(demo_trial=True, admission_score=str(trial.score),
                              calibration_scope=trial.scope, calibration_samples=trial.samples)
        ai_act = str(ai_decision.get("action", "WAIT")).upper()
        ai_conf = safe_float(ai_decision.get("calibrated_confidence", ai_decision.get("confidence")))
        ai_reason = ai_decision.get("summary_reason", "")
        position_owner = (trackers.get(f"{inst_id}_{str(curr_pos.get('side') or '').lower()}") or {}) if curr_pos else {}
        if ai_act in {"BUY_LONG", "SELL_SHORT"} and fixed_range_exit(position_owner):
            _record_entry_diagnostic(f.get("name"), "gate", ai_conf, "箱体回归仓位禁止加仓", inst_id=inst_id)
            continue
        if (
            curr_pos
            and ai_act in {"BUY_LONG", "SELL_SHORT"}
            and position_owner.get("strategy_version") != ai_decision.get("strategy_version")
            and str(ai_decision.get("position_handoff") or "").lower() != "adopt_existing"
        ):
            _record_entry_diagnostic(f.get("name"), "gate", ai_conf, "持仓归属其他策略版本，禁止加仓", inst_id=inst_id)
            continue

        f["ai_thought"] = ai_info.get("thought_process", {})
        f["ai_reason"] = ai_reason
        f["ai_confidence"] = ai_conf
        f["policy_version"] = ai_info.get("policy_version", "")
        f["policy_hash"] = ai_info.get("policy_hash", "")
        f["_dual_engine_setup"] = str(ai_decision.get("dual_engine_setup") or "") if isinstance(ai_decision, dict) else ""
        f["_veto_risk_scale"] = ai_decision.get("veto_risk_scale", 1.0) if isinstance(ai_decision, dict) else 1.0

        # Direct Action Assignment from LLM
        _cd_ok, action, strat_tag, strat_desc = evaluate_entry_cooldown_and_action(
            f, ai_act=ai_act, ai_conf=ai_conf, ai_reason=ai_reason, ai_decision=ai_decision,
            inst_id=inst_id, curr_pos=curr_pos, rev_cd_fn=_is_in_whipsaw_reverse_cooldown,
            streak_cd_fn=_is_direction_in_streak_cooldown, record_diag_fn=_record_entry_diagnostic,
            out_log=_out_log,
        )
        if not _cd_ok:
            continue

        _guard_ok, guard, range_plan = resolve_entry_guard_and_range_plan(
            f, ai_decision, ai_info, inst_id=inst_id, ai_act=ai_act, ai_conf=ai_conf,
            curr_pos=curr_pos, pending_inst_ids=pending_inst_ids, entry_plan=entry_plan,
            prec=prec, simulated=bool(current_environment().simulated),
            trend_guard_ok_fn=trend_guard_quote_ok, skip_demo_fn=_should_skip_demo_range_plan,
            demo_range_fn=_demo_range_plan, range_playbook=RANGE_PLAYBOOK,
            record_diag_fn=_record_entry_diagnostic, entry_outcomes=ENTRY_OUTCOMES, out_log=_out_log,
        )
        if not _guard_ok:
            continue

        # Dynamic Equal-Risk Position Size with AI Custom Margin Allocation
        actual_sz = f["sz"]
        ai_margin = float(ai_decision.get("margin_usdt", 0.0) or 0.0)
        ai_lever = float(ai_decision.get("leverage", 3) or 3)
        try:
            _inst_lever_cap = float(f.get("max_leverage") or 0.0)
        except (TypeError, ValueError):
            _inst_lever_cap = 0.0
        _ai_lever_raw = ai_lever
        ai_lever, _lever_tightened = clamp_ai_leverage(
            ai_lever, min_leverage=MIN_LEVERAGE, max_leverage=MAX_LEVERAGE,
            inst_lever_cap=_inst_lever_cap)
        if _lever_tightened:
            _out_log.info("[杠杆闸门] %s 池内单标的杠杆上限 %gx < 全局 %gx，已按池值收紧", f["name"], _inst_lever_cap, _ai_lever_raw)
        if abs(ai_lever - float(ai_decision.get("leverage", 3) or 3)) > 1e-9:
            _out_log.info(
                "[杠杆闸门] %s AI 裁决杠杆 %sx 超出配置区间 [%gx, %gx]，已夹至 %gx",
                f["name"], ai_decision.get("leverage"), float(MIN_LEVERAGE or 0), float(MAX_LEVERAGE or 0), ai_lever,
            )
        min_sz = float(f.get("minSz", 1) or 1)
        step_sz = float(f.get("lotSz") or min_sz)
        ai_margin = apply_min_lot_margin_floor(
            ai_margin, ai_lever=ai_lever, f=f, ct_val=ct_val, step_sz=step_sz,
            usdt_available=usdt_available, curr_pos=curr_pos, min_sz=min_sz,
        )
        # （四道钳制的顺序见 scripts/trader/sizing.py —— 顺序换了会放大仓位）
        actual_sz = size_for_decision(
            ai_margin=ai_margin, ai_lever=ai_lever, price=f["price"],
            ct_val=ct_val, step_sz=step_sz, base_sz=f["sz"],
            usdt_available=usdt_available, actual_sz=actual_sz,
            quantize_size=quantize_size,
            max_size_within_margin=max_size_within_margin,
            min_sz=min_sz, allow_zero_base=True)

        if actual_sz <= 0:
            log_size_below_minimum(
                f, inst_id=inst_id, step_sz=min_sz, ct_val=ct_val, ai_margin=ai_margin,
                usdt_available=usdt_available, entry_outcomes=ENTRY_OUTCOMES, out_log=_out_log,
            )
            continue

        # Long Execution (Initial Entry or Strict Pyramiding Scale-In)
        if action == "BUY_LONG":
            is_scale_in = False
            allow_entry = False

            # Case A: Standard Initial Entry (No existing position & slot available)
            if not curr_pos and inst_id not in pending_inst_ids and reserved_slot_count < MAX_CONCURRENT_POSITIONS and reserved_long_count < MAX_SAME_DIRECTION_POSITIONS:
                if ai_conf >= MIN_ENTRY_CONFIDENCE or trial:
                    allow_entry = True
                else:
                    _out_log.info(
                        "[首发开多拦截] %s AI置信度 %.1f%% 未达 %g%% 门禁，宁缺毋滥，拦截入场",
                        f["name"], ai_conf, MIN_ENTRY_CONFIDENCE,
                    )
                    _record_entry_diagnostic(
                        f.get("name"), "gate", ai_conf,
                        f"置信度 {ai_conf:.1f}% < 门禁 {MIN_ENTRY_CONFIDENCE:g}%", inst_id=inst_id)

            # Case B: Strict Pyramiding Scale-In (Existing long position in profit/breakeven)
            elif curr_pos and str(curr_pos.get("side", "")).lower() == "long" and inst_id not in pending_inst_ids:
                tracker = trackers.get(f"{inst_id}_long", {})
                if tracker.get("demo_trial") or trial:
                    ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "trial_no_scale_in"}
                    continue
                if not tracker:
                    _out_log.warning("[Pyramiding] %s 追踪器缺失 ⇒ 无法核验已加仓次数，按 fail-closed 视同已达上限（宁可不加，不可无限加）", f["name"])
                scale_count = (int(tracker.get("scale_count", 0)) if tracker else MAX_SCALE_IN_COUNT)
                trailing_sl = float(tracker.get("trailingStopPx", 0.0) or 0.0)
                pos_upl, pos_upl_ratio, pos_avg_px, curr_margin, c_accel, oi_quadrant = prepare_scale_in_metrics(f, curr_pos)
                allow_entry, is_scale_in = pyramiding_gate(
                    is_long=True, f=f, pos_upl=pos_upl, pos_upl_ratio=pos_upl_ratio,
                    pos_avg_px=pos_avg_px, curr_margin=curr_margin, trailing_sl=trailing_sl,
                    scale_count=scale_count, c_accel=c_accel, oi_quadrant=oi_quadrant,
                    ai_margin=ai_margin, actual_sz=actual_sz, ct_val=ct_val,
                    ai_lever=ai_lever, ai_conf=ai_conf,
                    min_scale_in_profit_ratio=MIN_SCALE_IN_PROFIT_RATIO,
                    max_scale_in_count=MAX_SCALE_IN_COUNT,
                    min_scale_in_confidence=MIN_SCALE_IN_CONFIDENCE,
                    asset_margin_cap=ASSET_MARGIN_CAP)

            if allow_entry and entries_blocked:
                _out_log.warning("[挂单对账] fail-closed 拦截 %s 新增多单下单（本周期对账失败）", f["name"])
                allow_entry = False
                ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "reconcile_failed"}
            if not allow_entry and inst_id not in ENTRY_OUTCOMES:
                reason_code = ("existing_order" if inst_id in pending_inst_ids else
                               "existing_position" if curr_pos else "position_limit")
                ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": reason_code}
            if allow_entry:
                limit_px, tp_px, sl_px = resolve_entry_prices(
                    is_long=True, ai_decision=ai_decision, f=f, prec=prec,
                    tp_dist=tp_dist, sl_dist=sl_dist)

                # Hard check: 做多须 sl_px < limit_px < tp_px（钳制见 scripts/trader/brackets.py）
                sl_px, tp_px = normalize_bracket_prices(
                    is_long=True, limit_px=limit_px, tp_px=tp_px, sl_px=sl_px,
                    sl_dist=sl_dist, tp_dist=tp_dist, price=f["price"], prec=prec)

                if range_plan:
                    limit_px, tp_px, sl_px = range_plan["entry"], range_plan["target"], range_plan["stop"]
                _p2b_ok, actual_sz, _p2b_margin, _p2b_reason = _apply_phase2b_entry_risk_controls(
                    is_long=True, f=f, ai_conf=ai_conf, limit_px=limit_px, sl_px=sl_px,
                    actual_sz=actual_sz, ai_margin=ai_margin, ai_lever=ai_lever,
                    ct_val=ct_val, step_sz=step_sz, min_sz=min_sz,
                    usdt_available=usdt_available, asset_margin_cap=ASSET_MARGIN_CAP,
                    all_factors=all_factors, trackers=trackers, is_scale_in=is_scale_in,
                    ai_decision=ai_decision,
                )
                if not _p2b_ok:
                    _out_log.info("[Phase2B Risk Guard] 拦截 %s 做多: %s", f["name"], _p2b_reason)
                    _record_entry_diagnostic(f.get("name"), "gate", ai_conf, _p2b_reason, inst_id=inst_id)
                else:
                    # 统一按最小保证金约束与预算上下文校验并装配开仓意图
                    _order_margin = order_margin_gate(
                        _p2b_margin, size=actual_sz, price=limit_px, ct_val=ct_val,
                        leverage=ai_lever, usdt_available=usdt_available)
                    _side, _pos_side, _venue_ctx = build_order_intent(
                        is_long=True, inst_id=inst_id, actual_sz=actual_sz, ct_val=ct_val,
                        min_sz=min_sz,
                        limit_px=limit_px, ai_lever=ai_lever,
                        margin_usdt=_order_margin,
                        max_margin_usdt=equity_margin_cap(usdt_available),
                        inst_lever_cap=_inst_lever_cap, ai_conf=ai_conf, ai_info=ai_info)
                    attach_entry_venue_context(
                        _venue_ctx, atr=atr, f=f, is_scale_in=is_scale_in, entry_plan=entry_plan,
                        guard=guard, range_plan=range_plan, ai_decision=ai_decision,
                        inst_id=inst_id, logger=_logger,
                    )
                    if trial:
                        _venue_ctx["trial_account"] = trial.account
                        _venue_ctx["entry_plan"].update(ai_decision["_trial_budget"])
                    accepted, order_ref = submit_protected_limit_order(
                        inst_id, _side, _pos_side, actual_sz, limit_px, tp_px, sl_px,
                        venue_ctx=_venue_ctx)
                    _record_submission(inst_id, accepted, order_ref, _venue_ctx)
                    if accepted:
                        if trial:
                            executed_actions.append(f"[BTC 模拟试单] 校准 {ai_conf:g}%，准入 {trial.score}%，风险上限 0.25R")
                        # 通知必须说**实提交值**：市价档下三价已被按现价重锚（见
                        # `submitted_bracket` 的 docstring）；限价档逐位不变。
                        limit_px, tp_px, sl_px = submitted_bracket(
                            _venue_ctx, limit_px, tp_px, sl_px)
                        _exe_margin, _exe_notional = venue_executed_facts(_venue_ctx)
                        _exe_margin = _exe_margin or _order_margin
                        _exe_notional = _exe_notional or round(
                            float(_exe_margin or 0.0) * float(ai_lever or 0.0), 2)
                        (
                            _should_notify, reserved_slot_count, reserved_long_count,
                            reserved_short_count, entries_blocked,
                        ) = handle_accepted_protection_or_tracker(
                            is_long=True, is_scale_in=is_scale_in, inst_id=inst_id,
                            order_ref=order_ref, venue_ctx=_venue_ctx,
                            observed_order_type=str((_venue_ctx or {}).get("observed_order_type") or ""),
                            f=f, curr_pos=curr_pos,
                            actual_sz=actual_sz, trackers=trackers, save_trackers_fn=save_trackers,
                            executed_actions=executed_actions, pending_inst_ids=pending_inst_ids,
                            reserved_slot_count=reserved_slot_count, reserved_long_count=reserved_long_count,
                            reserved_short_count=reserved_short_count, entries_blocked=entries_blocked,
                        )
                        if not _should_notify:
                            continue
                        if is_scale_in:
                            executed_actions.append(entry_action_message(
                                is_long=True, is_scale_in=True, name=f["name"], margin_usdt=_exe_margin,
                                leverage=ai_lever, px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=True, is_scale_in=True, name=f["name"], margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason, tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever), venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional)
                        else:
                            executed_actions.append(entry_action_message(
                                is_long=True, is_scale_in=False, name=f["name"], margin_usdt=_exe_margin,
                                leverage=ai_lever, px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=True, is_scale_in=False, name=f["name"], margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason, tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever), venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional)
                    else:
                        executed_actions.append(entry_failure_message(
                            is_long=True, name=f["name"], order_ref=order_ref))

        # Short Execution (Initial Entry or Strict Pyramiding Scale-In)
        elif action == "SELL_SHORT":
            is_scale_in = False
            allow_entry = False

            # Case A: Standard Initial Entry
            if not curr_pos and inst_id not in pending_inst_ids and reserved_slot_count < MAX_CONCURRENT_POSITIONS and reserved_short_count < MAX_SAME_DIRECTION_POSITIONS:
                if ai_conf >= MIN_ENTRY_CONFIDENCE:
                    allow_entry = True
                else:
                    _out_log.info(
                        "[首发开空拦截] %s AI置信度 %.1f%% 未达 %g%% 门禁，宁缺毋滥，拦截入场",
                        f["name"], ai_conf, MIN_ENTRY_CONFIDENCE,
                    )
                    _record_entry_diagnostic(
                        f.get("name"), "gate", ai_conf,
                        f"置信度 {ai_conf:.1f}% < 门禁 {MIN_ENTRY_CONFIDENCE:g}%", inst_id=inst_id)

            # Case B: Strict Pyramiding Scale-In (Existing short position in profit/breakeven)
            elif curr_pos and str(curr_pos.get("side", "")).lower() == "short" and inst_id not in pending_inst_ids:
                tracker = trackers.get(f"{inst_id}_short", {})
                if not tracker:
                    _out_log.warning("[Pyramiding] %s 追踪器缺失 ⇒ 无法核验已加仓次数，按 fail-closed 视同已达上限（宁可不加，不可无限加）", f["name"])
                scale_count = (int(tracker.get("scale_count", 0)) if tracker else MAX_SCALE_IN_COUNT)
                trailing_sl = float(tracker.get("trailingStopPx", 0.0) or 0.0)
                pos_upl, pos_upl_ratio, pos_avg_px, curr_margin, c_accel, oi_quadrant = prepare_scale_in_metrics(f, curr_pos)
                allow_entry, is_scale_in = pyramiding_gate(
                    is_long=False, f=f, pos_upl=pos_upl, pos_upl_ratio=pos_upl_ratio,
                    pos_avg_px=pos_avg_px, curr_margin=curr_margin, trailing_sl=trailing_sl,
                    scale_count=scale_count, c_accel=c_accel, oi_quadrant=oi_quadrant,
                    ai_margin=ai_margin, actual_sz=actual_sz, ct_val=ct_val,
                    ai_lever=ai_lever, ai_conf=ai_conf,
                    min_scale_in_profit_ratio=MIN_SCALE_IN_PROFIT_RATIO,
                    max_scale_in_count=MAX_SCALE_IN_COUNT,
                    min_scale_in_confidence=MIN_SCALE_IN_CONFIDENCE,
                    asset_margin_cap=ASSET_MARGIN_CAP)

            if allow_entry and entries_blocked:
                _out_log.warning("[挂单对账] fail-closed 拦截 %s 新增空单下单（本周期对账失败）", f["name"])
                allow_entry = False
                ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "reconcile_failed"}
            if not allow_entry and inst_id not in ENTRY_OUTCOMES:
                reason_code = ("existing_order" if inst_id in pending_inst_ids else
                               "existing_position" if curr_pos else "position_limit")
                ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": reason_code}
            if allow_entry:
                limit_px, tp_px, sl_px = resolve_entry_prices(
                    is_long=False, ai_decision=ai_decision, f=f, prec=prec,
                    tp_dist=tp_dist, sl_dist=sl_dist)

                # Hard check: 做空须 tp_px < limit_px < sl_px（钳制见 scripts/trader/brackets.py）
                sl_px, tp_px = normalize_bracket_prices(
                    is_long=False, limit_px=limit_px, tp_px=tp_px, sl_px=sl_px,
                    sl_dist=sl_dist, tp_dist=tp_dist, price=f["price"], prec=prec)

                if range_plan:
                    limit_px, tp_px, sl_px = range_plan["entry"], range_plan["target"], range_plan["stop"]
                _p2b_ok, actual_sz, _p2b_margin, _p2b_reason = _apply_phase2b_entry_risk_controls(
                    is_long=False, f=f, ai_conf=ai_conf, limit_px=limit_px, sl_px=sl_px,
                    actual_sz=actual_sz, ai_margin=ai_margin, ai_lever=ai_lever,
                    ct_val=ct_val, step_sz=step_sz, min_sz=min_sz,
                    usdt_available=usdt_available, asset_margin_cap=ASSET_MARGIN_CAP,
                    all_factors=all_factors, trackers=trackers, is_scale_in=is_scale_in,
                    ai_decision=ai_decision,
                )
                if not _p2b_ok:
                    _out_log.info("[Phase2B Risk Guard] 拦截 %s 做空: %s", f["name"], _p2b_reason)
                    _record_entry_diagnostic(f.get("name"), "gate", ai_conf, _p2b_reason, inst_id=inst_id)
                else:
                    # 统一按最小保证金约束与预算上下文校验并装配开仓意图
                    _order_margin = order_margin_gate(
                        _p2b_margin, size=actual_sz, price=limit_px, ct_val=ct_val,
                        leverage=ai_lever, usdt_available=usdt_available)
                    _side, _pos_side, _venue_ctx = build_order_intent(
                        is_long=False, inst_id=inst_id, actual_sz=actual_sz, ct_val=ct_val,
                        min_sz=min_sz,
                        limit_px=limit_px, ai_lever=ai_lever,
                        margin_usdt=_order_margin,
                        max_margin_usdt=equity_margin_cap(usdt_available),
                        inst_lever_cap=_inst_lever_cap, ai_conf=ai_conf, ai_info=ai_info)
                    attach_entry_venue_context(
                        _venue_ctx, atr=atr, f=f, is_scale_in=is_scale_in, entry_plan=entry_plan,
                        guard=guard, range_plan=range_plan, ai_decision=ai_decision,
                        inst_id=inst_id, logger=_logger,
                    )
                    accepted, order_ref = submit_protected_limit_order(
                        inst_id, _side, _pos_side, actual_sz, limit_px, tp_px, sl_px,
                        venue_ctx=_venue_ctx)
                    _record_submission(inst_id, accepted, order_ref, _venue_ctx)
                    if accepted:
                        if trial:
                            executed_actions.append(f"[BTC 模拟试单] 校准 {ai_conf:g}%，准入 {trial.score}%，风险上限 0.25R")
                        # 通知必须说**实提交值**：市价档下三价已被按现价重锚（见
                        # `submitted_bracket` 的 docstring）；限价档逐位不变。
                        limit_px, tp_px, sl_px = submitted_bracket(
                            _venue_ctx, limit_px, tp_px, sl_px)
                        # 同多头分支：仓位大小一律**钱**口径（保证金 + 杠杆），不说张数。
                        _exe_margin, _exe_notional = venue_executed_facts(_venue_ctx)
                        _exe_margin = _exe_margin or _order_margin
                        _exe_notional = _exe_notional or round(
                            float(_exe_margin or 0.0) * float(ai_lever or 0.0), 2)
                        (
                            _should_notify, reserved_slot_count, reserved_long_count,
                            reserved_short_count, entries_blocked,
                        ) = handle_accepted_protection_or_tracker(
                            is_long=False, is_scale_in=is_scale_in, inst_id=inst_id,
                            order_ref=order_ref, venue_ctx=_venue_ctx,
                            observed_order_type=str((_venue_ctx or {}).get("observed_order_type") or ""),
                            f=f, curr_pos=curr_pos,
                            actual_sz=actual_sz, trackers=trackers, save_trackers_fn=save_trackers,
                            executed_actions=executed_actions, pending_inst_ids=pending_inst_ids,
                            reserved_slot_count=reserved_slot_count, reserved_long_count=reserved_long_count,
                            reserved_short_count=reserved_short_count, entries_blocked=entries_blocked,
                        )
                        if not _should_notify:
                            continue
                        if is_scale_in:
                            executed_actions.append(entry_action_message(
                                is_long=False, is_scale_in=True, name=f["name"], margin_usdt=_exe_margin,
                                leverage=ai_lever, px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=False, is_scale_in=True, name=f["name"], margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason, tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever), venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional)
                        else:
                            executed_actions.append(entry_action_message(
                                is_long=False, is_scale_in=False, name=f["name"], margin_usdt=_exe_margin,
                                leverage=ai_lever, px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=False, is_scale_in=False, name=f["name"], margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason, tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever), venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional)
                    else:
                        executed_actions.append(entry_failure_message(
                            is_long=False, name=f["name"], order_ref=order_ref))
    return bool(entries_blocked)

