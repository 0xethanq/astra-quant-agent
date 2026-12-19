"""开仓扫描执行（`execute_portfolio` 相位 4 的入场循环）。

封装入场循环与保护价处理，所有外围状态、配置常量与依赖均通过同名参数传入；
集合及列表通过原地变更向调用方回传结果。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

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

from astra_backend.exchanges.base import canonical_base
from astra_backend.math_utils import safe_float
from scripts.factors.dual_engine import trend_guard_quote_ok
from scripts.factors.range_repricing import (
    RANGE_PLAYBOOK,
    RANGE_RISK_WEIGHT,
    range_bracket_reason,
    range_price_valid,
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


def _reset_cycle_budget(pending_inst_ids: Any = None) -> None:
    _CYCLE_BUDGET["open_risk_r"] = 0.0
    _CYCLE_BUDGET["used_margin"] = 0.0
    _CYCLE_BUDGET["pending_inst_ids"] = set(pending_inst_ids or ())
    _CYCLE_BUDGET["_pending_r"] = {}
    _CYCLE_BUDGET["_pending_m"] = {}
    _CYCLE_BUDGET["_legs"] = []
    _CYCLE_BUDGET["_pending_legs"] = {}


def _record_entry_diagnostic(name, source, confidence, reason, *, inst_id=None):
    """记录一条观望/拦单明细（失败**绝不**影响交易：调用方只写不读）。"""
    try:
        if inst_id and source == "gate":
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason": str(reason or "")[:300]}
        ENTRY_DIAGNOSTICS.append({
            "name": str(name or "?"),
            "source": str(source or "model"),
            "confidence": float(confidence or 0.0),
            "reason": str(reason or "")[:60],
        })
    except Exception:
        pass


def _record_submission(inst_id, accepted, order_ref, venue_ctx):
    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    pending_r = (_CYCLE_BUDGET.get("_pending_r") or {}).pop(inst_id, None)
    _pend_m = float((_CYCLE_BUDGET.get("_pending_m") or {}).pop(inst_id, 0.0) or 0.0)
    _pend_leg = (_CYCLE_BUDGET.get("_pending_legs") or {}).pop(inst_id, None)
    if accepted:
        if pending_r is None:
            _CYCLE_BUDGET.setdefault("pending_inst_ids", set()).add(inst_id)
        else:
            _CYCLE_BUDGET["open_risk_r"] += max(0.0, pending_r)
        if isinstance(_pend_leg, tuple) and len(_pend_leg) == 3:
            _CYCLE_BUDGET.setdefault("_legs", []).append(_pend_leg)
        _CYCLE_BUDGET["used_margin"] = float(_CYCLE_BUDGET.get("used_margin") or 0.0) + max(0.0, _pend_m)
        ENTRY_OUTCOMES[inst_id] = {
            "status": "submitted", "order_id": str(order_ref),
            "order_type": ctx.get("observed_order_type"),
            "entry_price": ctx.get("submitted_px"),
            "stop_loss": ctx.get("submitted_sl"),
            "take_profit": ctx.get("submitted_tp"),
        }
        if ctx.get("protection_status"):
            ENTRY_OUTCOMES[inst_id].update(
                protection_status=ctx["protection_status"], protection_detail=ctx.get("protection_detail"))
        if ctx.get("entry_plan"):
            ENTRY_OUTCOMES[inst_id].update(ctx["entry_plan"])
    elif ctx.get("observed_order_type"):
        # Transport failures can occur after the exchange receives the order.
        ENTRY_OUTCOMES[inst_id] = {"status": "submit_unverified", "reason_code": "no_order_confirmation"}
        if ctx.get("ambiguous_cl_ord_id"):
            ENTRY_OUTCOMES[inst_id]["client_order_id"] = ctx["ambiguous_cl_ord_id"]
    else:
        ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason": str(order_ref or "")[:300]}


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
    try:
        import sys as _sys
        from scripts.risk_constants import trading_parameter
        rev_min = int(trading_parameter("ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES") or 0)
        _aft_mod = _sys.modules.get("scripts.ai_factor_trader") or _sys.modules.get("ai_factor_trader")
        cd_file = getattr(_aft_mod, "STOP_COOLDOWN_FILE", None) if _aft_mod is not None else None
        try:
            env_mode = str(current_environment().mode or "")
        except Exception:
            env_mode = ""
        return is_in_whipsaw_reverse_cooldown(
            inst_id, is_long, rev_minutes=rev_min, cooldown_file=cd_file, environment=env_mode,
        )
    except Exception:
        return False, 0


def _is_direction_in_streak_cooldown(is_long: bool) -> Tuple[bool, int]:
    """判定同方向全池近期是否连续止损 ≥3 次（防单边逼空连续止损反手）。"""
    try:
        import sys as _sys
        _aft_mod = _sys.modules.get("scripts.ai_factor_trader") or _sys.modules.get("ai_factor_trader")
        cd_file = getattr(_aft_mod, "STOP_COOLDOWN_FILE", None) if _aft_mod is not None else None
        try:
            env_mode = str(current_environment().mode or "")
        except Exception:
            env_mode = ""
        return is_direction_stop_streak_active(
            is_long, cooldown_file=cd_file, environment=env_mode,
        )
    except Exception:
        return False, 0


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
    *,
    is_long: bool,
    f: Dict[str, Any],
    ai_conf: float,
    limit_px: float,
    sl_px: float,
    actual_sz: float,
    ai_margin: float,
    ai_lever: float,
    ct_val: float,
    step_sz: float,
    min_sz: float,
    usdt_available: float,
    asset_margin_cap: float,
    all_factors: Optional[List[Dict[str, Any]]],
    trackers: Optional[Dict[str, Any]],
    is_scale_in: bool = False,
    ai_decision: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, float, float, str]:
    """Phase 2B 入场风控前置：自身+大盘逆4H过滤缩放 + 最小SL带宽检查 + 组合在途总风险R上限 + 相关性R + 1R仓位。"""
    from scripts.risk_constants import minimum_stop_loss_atr_multiplier

    _raw_corr = os.getenv("ASTRA_MAX_CORRELATED_RISK_R")
    if _raw_corr not in (None, ""):
        corr_cap = float(_raw_corr)
    else:
        corr_cap = float(trading_parameter("ASTRA_MAX_CORRELATED_RISK_R") or MAX_PORTFOLIO_OPEN_RISK_R or 1.8)
    return apply_phase2b_entry_risk_controls_impl(
        is_long=is_long,
        f=f,
        ai_conf=ai_conf,
        limit_px=limit_px,
        sl_px=sl_px,
        actual_sz=actual_sz,
        ai_margin=ai_margin,
        ai_lever=ai_lever,
        ct_val=ct_val,
        step_sz=step_sz,
        min_sz=min_sz,
        usdt_available=usdt_available,
        asset_margin_cap=asset_margin_cap,
        all_factors=all_factors,
        trackers=trackers,
        is_scale_in=is_scale_in,
        ai_decision=ai_decision,
        cycle_budget=_CYCLE_BUDGET,
        counter_4h_min_confidence=float(COUNTER_4H_MIN_CONFIDENCE),
        counter_4h_risk_scale=float(COUNTER_4H_RISK_SCALE),
        max_portfolio_open_risk_r=float(MAX_PORTFOLIO_OPEN_RISK_R),
        risk_per_trade_equity_ratio=float(RISK_PER_TRADE_EQUITY_RATIO),
        max_risk_per_trade_usdt=float(MAX_RISK_PER_TRADE_USDT),
        corr_cap=corr_cap,
        min_sl_mult=float(minimum_stop_loss_atr_multiplier()),
        macro_counter_enabled=bool(macro_counter_filter_enabled()),
        macro_counter_min_conf=float(macro_counter_min_confidence()),
        max_initial_entry_r=float(max_initial_entry_risk_r()),
        atr_floor_ratio=float(effective_atr_floor_ratio(str((f or {}).get("tier") or ""))),
        apply_confidence_tier_fn=apply_confidence_tier,
        resolve_equity_fn=resolve_account_equity_usdt,
        estimate_open_risk_fn=estimate_portfolio_open_risk_r,
        size_for_stop_risk_fn=size_for_stop_risk,
        collect_legs_fn=_collect_open_risk_legs,
    )


def _should_skip_demo_range_plan(ai_decision: Optional[Dict[str, Any]]) -> bool:
    """4H 双引擎或吊灯模式下跳过 15M 震荡区间模拟计划改价。"""
    if isinstance(ai_decision, dict) and (ai_decision.get("strategy_version") or ai_decision.get("dual_engine_setup")):
        return True
    try:
        from scripts.risk_constants import trading_parameter
        return bool(int(trading_parameter("ASTRA_CHANDELIER_4H_EXIT") or 0))
    except Exception:
        return False


def _demo_range_plan(f, ai_info, decision, *, precision):
    context = ai_info.get("market_context") or {}
    regime = context.get("market_regime") or f.get("market_regime")
    if regime not in {"CHOP", "CHOP_RANGE"}:
        return None, ""
    from scripts.backtest.shadow_entries import build_entry_comparison
    from scripts.risk_constants import MIN_RISK_REWARD_RATIO, minimum_stop_loss_atr_multiplier

    comparison = build_entry_comparison(
        decision, context.get("structural_anchors") or {}, price=f["price"],
        min_rr=MIN_RISK_REWARD_RATIO, min_stop_atr=minimum_stop_loss_atr_multiplier(),
        atr=max(float(context.get("atr") or 0), float(f.get("atr") or 0), float(f.get("atr_1h") or 0)),
        atr_floor_ratio=effective_atr_floor_ratio(f.get("tier")), precision=precision, market_regime=regime,
    ) or {}
    quote = comparison.get("structure_range_edge")
    if not quote:
        return None, f"模拟盘震荡入场跳过：{comparison.get('range_edge_reason', 'invalid_model_bracket')}"
    return {**quote, "anchor": comparison["invalidation_anchor"], "min_rr": comparison["min_net_rr"]}, ""


def _refresh_actionable_bbo(all_factors: Any, brain_cache: Any) -> None:
    """LLM 推理（30-240s）结束后、入场扫描前重采可开仓标的 BBO，消除盘口漂移。"""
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
                fetch_tickers_bulk as _fetch_bulk,
                fetch_ticker as _fetch_single_ticker,
            )
        except ImportError:
            from market_data_service import (
                fetch_tickers_bulk as _fetch_bulk,
                fetch_ticker as _fetch_single_ticker,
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
            base_coin = iid[:-len("-USDT-SWAP")]
            t = ticks.get(f"{base_coin}_USDT") or ticks.get(f"{base_coin}USDT")
        if not isinstance(t, dict):
            try:
                if not ("pytest" in _sys.modules and getattr(_fetch_single_ticker, "__module__", "").endswith("market_data_service")):
                    t = _fetch_single_ticker(iid, timeout=2.0)
            except Exception:
                t = None
        if not isinstance(t, dict):
            continue
        try:
            last_px = float(t.get("last") or t.get("lastPx") or 0.0)
            bid_px = float(t.get("bidPx") or t.get("bid") or 0.0)
            ask_px = float(t.get("askPx") or t.get("ask") or 0.0)
        except (TypeError, ValueError):
            continue
        if last_px > 0:
            f["price"] = last_px
        if bid_px > 0:
            f["bidPx"] = bid_px
        if ask_px > 0:
            f["askPx"] = ask_px
        ref_px = last_px or float(f.get("price") or 0.0)
        for ms in (
            f.get("microstructure"),
            (f.get("quant_factors") or {}).get("microstructure") if isinstance(f.get("quant_factors"), dict) else None,
        ):
            if isinstance(ms, dict):
                if bid_px > 0:
                    ms["bid_px"] = bid_px
                if ask_px > 0:
                    ms["ask_px"] = ask_px
                if bid_px > 0 and ask_px > 0 and ref_px > 0:
                    ms["spread_bps"] = round((ask_px - bid_px) / ref_px * 10000.0, 4)


def execute_entry_scan(*,
        all_factors,
        brain_cache,
        cb_active,
        entries_blocked,
        executed_actions,
        pending_inst_ids,
        trackers,
        usdt_available,
        ASSET_MARGIN_CAP,
        reserved_long_count,
        reserved_short_count,
        reserved_slot_count,
        ASSET_CLASS_PROFILES,
        MAX_CONCURRENT_POSITIONS,
        MAX_LEVERAGE,
        MAX_SAME_DIRECTION_POSITIONS,
        MAX_SCALE_IN_COUNT,
        MIN_ENTRY_CONFIDENCE,
        MIN_LEVERAGE,
        MIN_SCALE_IN_CONFIDENCE,
        MIN_SCALE_IN_PROFIT_RATIO,
        build_order_intent,
        clamp_ai_leverage,
        entry_action_message,
        entry_failure_message,
        equity_margin_cap,
        evaluate_asset_signal,
        instrument_profile,
        is_tradfi_market_liquid,
        load_adaptive_config,
        max_size_within_margin,
        normalize_bracket_prices,
        notify_trade_open,
        order_margin_gate,
        pyramiding_gate,
        quantize_size,
        resolve_entry_prices,
        save_trackers,
        size_for_decision,
        submit_protected_limit_order,
        trade_open_kwargs,
        venue_executed_facts):
    # 每轮清空：明细只描述**本轮**（调用方写日志时取走，见 scripts/ai_factor_trader.py）
    ENTRY_DIAGNOSTICS.clear()
    ENTRY_OUTCOMES.clear()
    _reset_cycle_budget(pending_inst_ids)
    _refresh_actionable_bbo(all_factors, brain_cache)

    def _rank_key(pair):
        idx, item = pair
        iid = item.get("instId") if isinstance(item, dict) else None
        dec = ((brain_cache.get(iid) or {}).get("decision") or {}) if (isinstance(brain_cache, dict) and iid) else {}
        try:
            rk = int(dec.get("portfolio_rank") or 999)
        except (TypeError, ValueError):
            rk = 999
        return (rk if rk > 0 else 999, idx)

    ordered_factors = [item for _, item in sorted(enumerate(all_factors or []), key=_rank_key)]
    for f in ordered_factors:
        inst_id = f.get("instId")
        asset_type = f.get("type", "crypto")
        if not is_tradfi_market_liquid(asset_type):
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "session_closed"}
            continue

        if f.get("market_data_valid") is False:
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "invalid_data"}
            print(f"[行情闸门] {f['name']} 行情数据不完整或指标缺失，禁止开仓")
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
            print(f"[AI Brain 全权拦截] {f['name']} 本轮无有效新鲜 AI 决策，禁止开仓")
            _record_entry_diagnostic(f.get("name"), "omitted", 0.0, "本轮无有效新鲜 AI 决策")
            continue

        ai_decision = ai_info["decision"]
        ai_act_raw = str(ai_decision.get("action") or "").upper()
        if (ai_decision.get("schema_version") == "llm_portfolio_v2"
                and ai_act_raw in {"BUY_LONG", "SELL_SHORT"}
                and trading_parameter("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED")):
            _inst_cap = safe_float(f.get("max_leverage"))
            tier = apply_confidence_tier(ai_decision, instrument_cap=_inst_cap)
            if not tier:
                from scripts.trader.confidence_sizing import confidence_tier_plan
                _raw_conf = safe_float(ai_decision.get("confidence"))
                _eff_conf = safe_float(ai_decision.get("calibrated_confidence", _raw_conf))
                _plan = confidence_tier_plan(instrument_cap=_inst_cap)
                if not _plan:
                    _c_min = safe_float(trading_parameter("ASTRA_MIN_ENTRY_CONFIDENCE"))
                    _c_mid = safe_float(trading_parameter("ASTRA_MID_CONF_THRESHOLD"))
                    _c_high = safe_float(trading_parameter("ASTRA_HIGH_CONF_THRESHOLD"))
                    _tier_reason = (
                        f"置信度分档门槛配置异常（入场={_c_min:g}% / 常规={_c_mid:g}% / 主攻={_c_high:g}%，"
                        "须满足 入场 < 常规 < 主攻）"
                    )
                else:
                    _tier_min = safe_float(_plan[0]["confidence_range"][0])
                    if abs(_eff_conf - _raw_conf) > 1e-6:
                        _tier_reason = f"校准置信度 {_eff_conf:.1f}%（原始 {_raw_conf:.1f}%）< 分档入场门槛 {_tier_min:g}%"
                    else:
                        _tier_reason = f"置信度 {_eff_conf:.1f}% < 分档入场门槛 {_tier_min:g}%"
                print(f"[置信度分档拦截] {f['name']} {ai_act_raw} {_tier_reason}")
                _record_entry_diagnostic(f.get("name"), "gate", _eff_conf, _tier_reason, inst_id=inst_id)
                continue
            thesis = ai_decision.get("thesis_card") or {}
            horizon = safe_float(thesis.get("expected_horizon_hours")) if isinstance(thesis, dict) else 0.0
            ai_decision = {**ai_decision, **tier, "real_entry_atr": safe_float(f.get("atr_1h"))}
            if horizon > 0:
                ai_decision["expected_horizon_hours"] = horizon
        entry_plan_fields = ("dual_engine_setup", "trail_atr_mult", "atr_4h")
        if ai_decision.get("strategy_version"):
            from astra_backend.strategy_workbench import ENTRY_STRATEGY_FIELDS, ENTRY_V2_PLAN_FIELDS

            entry_plan_fields += ENTRY_STRATEGY_FIELDS
            if ai_decision.get("schema_version") in ("llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure") or ai_decision.get("playbook"):
                entry_plan_fields += ENTRY_V2_PLAN_FIELDS
        elif ai_decision.get("schema_version") in ("llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure") or ai_decision.get("playbook"):
            from astra_backend.strategy_workbench import ENTRY_V2_PLAN_FIELDS

            entry_plan_fields += ENTRY_V2_PLAN_FIELDS
        entry_plan = ({key: ai_decision[key] for key in entry_plan_fields if ai_decision.get(key) is not None}
                      if (ai_decision.get("strategy_version") or ai_decision.get("dual_engine_setup")
                          or ai_decision.get("schema_version") == "llm_portfolio_v2" or ai_decision.get("playbook"))
                      else {})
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
        _cooldown_map = f.get("_stop_cooldown") or {}
        _cd_hit = (
            (ai_act == "BUY_LONG" and bool(_cooldown_map.get("long")))
            or (ai_act == "SELL_SHORT" and bool(_cooldown_map.get("short")))
        )
        _rev_cd_hit, _rev_cd_min = (
            _is_in_whipsaw_reverse_cooldown(inst_id, ai_act == "BUY_LONG")
            if ai_act in ["BUY_LONG", "SELL_SHORT"] and not _cd_hit and not curr_pos
            else (False, 0)
        )
        _dir_streak_hit, _dir_streak_cnt = (
            _is_direction_in_streak_cooldown(ai_act == "BUY_LONG")
            if ai_act in ["BUY_LONG", "SELL_SHORT"] and not _cd_hit and not _rev_cd_hit and not curr_pos
            else (False, 0)
        )
        if ai_act in ["BUY_LONG", "SELL_SHORT"] and (_cd_hit or _rev_cd_hit or _dir_streak_hit):
            action = "HOLD"
            if _dir_streak_hit and not _cd_hit and not _rev_cd_hit:
                _dir_label = "做多" if ai_act == "BUY_LONG" else "做空"
                strat_tag = f"⏸️ 同向连亏冷却({ai_act})"
                strat_desc = f"【同向连亏熔断】近6h全池{_dir_label}已连续止损{_dir_streak_cnt}次，暂停同向开仓4h"
                print(f"[同向连亏熔断] {f['name']} {ai_act} 近6h同向止损{_dir_streak_cnt}次，强行置为 HOLD")
            elif _rev_cd_hit and not _cd_hit:
                strat_tag = f"⏸️ 止损防反手冷却({ai_act})"
                strat_desc = f"【风控防反手冷却】标的反向刚触发止损({_rev_cd_min}m内)，拦截立即反手 {ai_act}"
                print(f"[止损防反手冷却] {f['name']} {ai_act} 反向刚止损({_rev_cd_min}m内)，强行置为 HOLD")
            else:
                strat_tag = f"⏸️ 止损冷却拦截({ai_act})"
                strat_desc = f"【风控冷却拦截】标的发生硬止损尚在冷却期内，拦截 LLM {ai_act}"
                print(f"[止损冷却拦截] {f['name']} {ai_act} 尚在止损冷却期内，强行置为 HOLD")
            _record_entry_diagnostic(
                f.get("name"),
                "gate",
                ai_conf,
                strat_desc,
                inst_id=inst_id,
            )
            continue
        elif ai_act in ["BUY_LONG", "SELL_SHORT"]:
            action = ai_act
            strat_tag = f"🧠 AI大脑({ai_act})"
            strat_desc = f"【AI全权决策】{ai_reason}"
            print(f"[AI Brain 全权指令] {f['name']} AI 直接指示 {action} (置信度={ai_conf}%, 理由: {ai_reason})")
        else:
            action = "HOLD"
            strat_tag = "🤖 AI观望"
            strat_desc = f"AI大脑判定当前无高确定性机会({ai_reason})"
            _record_entry_diagnostic(
                f.get("name"),
                # 三态优先级：漏答 > 物理层拦单 > 模型主动观望
                ("omitted" if str(ai_decision.get("decision_source", "model")) == "omitted"
                 else "gate" if ai_decision.get("gate_blocked")
                 else "model"),
                ai_conf,
                (ai_decision.get("gate_reason") if ai_decision.get("gate_blocked") else ai_reason),
                inst_id=inst_id)
            continue

        # Recheck after the bulk quote refresh, including any time spent in the hybrid model.
        guard = ai_decision.get("entry_guard") if ai_decision.get("strategy_mode") in {"quant", "hybrid"} else None
        if guard is not None and not trend_guard_quote_ok(f["price"], guard):
            _record_entry_diagnostic(f.get("name"), "gate", ai_conf, "行情保护：最新成交价超出确认区间", inst_id=inst_id)
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "trend_guard_quote"}
            continue

        range_plan = None
        v2_range = ai_decision.get("playbook") == RANGE_PLAYBOOK and any(
            m in (ai_decision.get("schema_version"), ai_decision.get("strategy_mode"))
            for m in ("llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure")
        )
        if v2_range:
            if curr_pos:
                _record_entry_diagnostic(f.get("name"), "gate", ai_conf, "range_requires_flat_position", inst_id=inst_id)
                continue
            entry_plan["range_setup_15m"] = f.get("range_setup_15m")
        elif not curr_pos and inst_id not in pending_inst_ids and current_environment().simulated and not _should_skip_demo_range_plan(ai_decision):
            range_plan, range_reason = _demo_range_plan(f, ai_info, ai_decision, precision=prec)
            if range_reason:
                _record_entry_diagnostic(f.get("name"), "gate", ai_conf, range_reason, inst_id=inst_id)
                continue
            if range_plan:
                print(f"[模拟盘震荡候选] {f['name']} {ai_act} 限价={range_plan['entry']:g} "
                      f"SL={range_plan['stop']:g} TP={range_plan['target']:g}")

        # Dynamic Equal-Risk Position Size with AI Custom Margin Allocation
        actual_sz = f["sz"]
        ai_margin = float(ai_decision.get("margin_usdt", 0.0) or 0.0)
        ai_lever = float(ai_decision.get("leverage", 3) or 3)
        # 杠杆硬钳制：无论 AI 裁决多激进，执行层都夹在后台风控页配置的区间内
        # 池条目的 per-instrument max_leverage（tier 派生 3x/5x）此前无人读；
        # 现在它是该标的的硬上限（与全局上限取更严者），并透传给多所路由。
        # 具体夹取顺序见 scripts/trader/leverage.py。
        try:
            _inst_lever_cap = float(f.get("max_leverage") or 0.0)
        except (TypeError, ValueError):
            _inst_lever_cap = 0.0
        _ai_lever_raw = ai_lever
        ai_lever, _lever_tightened = clamp_ai_leverage(
            ai_lever, min_leverage=MIN_LEVERAGE, max_leverage=MAX_LEVERAGE,
            inst_lever_cap=_inst_lever_cap)
        if _lever_tightened:
            print(f"[杠杆闸门] {f['name']} 池内单标的杠杆上限 {_inst_lever_cap:g}x < 全局 {_ai_lever_raw:g}x，已按池值收紧")
        if abs(ai_lever - float(ai_decision.get("leverage", 3) or 3)) > 1e-9:
            print(f"[杠杆闸门] {f['name']} AI 裁决杠杆 {ai_decision.get('leverage')}x "
                  f"超出配置区间 [{float(MIN_LEVERAGE or 0):g}x, {float(MAX_LEVERAGE or 0):g}x]，"
                  f"已夹至 {ai_lever:g}x")
        step_sz = float(f.get("minSz", 1) or 1)

        # 最小名义面额智能保底：若经过多重折减后保证金略低于 1 张合约门槛，且账户资金完全充足，自动对齐至 1 张面额
        if ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0:
            min_unit_margin = (float(f["price"]) * float(ct_val) * step_sz) / float(ai_lever)
            if 0 < ai_margin < min_unit_margin and usdt_available >= min_unit_margin:
                if ai_margin >= min_unit_margin * 0.65:
                    ai_margin = round(min_unit_margin, 2)

        # 首仓按 size_for_stop_risk/min_margin_for_1_lot 推导 f["sz"]；若模型报出的建议 margin_usdt
        # 不足 1 张合约，不让 ai_margin 压垮本可成交的最小 1R 首仓手数（交由 size_for_decision 走 f["sz"]）。
        if not curr_pos and ai_margin > 0 and ai_lever >= 1.0 and f.get("price", 0) > 0 and ct_val > 0 and float(f.get("sz") or 0.0) >= step_sz:
            _one_lot_margin = (float(f["price"]) * float(ct_val) * step_sz) / float(ai_lever)
            if ai_margin < _one_lot_margin:
                ai_margin = 0.0

        # If AI planned margin & leverage, calculate custom contract size
        # （四道钳制的顺序见 scripts/trader/sizing.py —— 顺序换了会放大仓位）
        actual_sz = size_for_decision(
            ai_margin=ai_margin, ai_lever=ai_lever, price=f["price"],
            ct_val=ct_val, step_sz=step_sz, base_sz=f["sz"],
            usdt_available=usdt_available, actual_sz=actual_sz,
            quantize_size=quantize_size,
            max_size_within_margin=max_size_within_margin)

        if actual_sz <= 0:
            ENTRY_OUTCOMES[inst_id] = {"status": "blocked", "reason_code": "size_below_minimum"}
            if f.get("size_below_exchange_min") or ai_margin > 0:
                # 用**最小下单名义**表述（`步长 × 面值 × 现价`）——各币种面值不同，
                # 张数无法横向比较，钱可以。见 `notifications.money_size_text`。
                _min_notional = (step_sz * ct_val * float(f.get("price", 0.0) or 0.0))
                print(f"[仓位跳过] {f['name']} 按风险预算推导的仓位低于交易所最小下单名义 "
                      f"{_min_notional:.2f}U"
                      f"(可用余额 {usdt_available}, 单笔风险额 {f['risk_per_trade_usd']}U)，本周期不交易该标的")
            continue

        # Long Execution (Initial Entry or Strict Pyramiding Scale-In)
        if action == "BUY_LONG":
            is_scale_in = False
            allow_entry = False

            # Case A: Standard Initial Entry (No existing position & slot available)
            if not curr_pos and inst_id not in pending_inst_ids and reserved_slot_count < MAX_CONCURRENT_POSITIONS and reserved_long_count < MAX_SAME_DIRECTION_POSITIONS:
                if ai_conf >= MIN_ENTRY_CONFIDENCE:
                    allow_entry = True
                else:
                    print(f"[首发开多拦截] {f['name']} AI置信度 {ai_conf:.1f}% "
                          f"未达 {MIN_ENTRY_CONFIDENCE:g}% 门禁，宁缺毋滥，拦截入场")
                    _record_entry_diagnostic(
                        f.get("name"), "gate", ai_conf,
                        f"置信度 {ai_conf:.1f}% < 门禁 {MIN_ENTRY_CONFIDENCE:g}%", inst_id=inst_id)

            # Case B: Strict Pyramiding Scale-In (Existing long position in profit/breakeven)
            elif curr_pos and str(curr_pos.get("side", "")).lower() == "long" and inst_id not in pending_inst_ids:
                pos_upl = float(curr_pos.get("upl", 0.0) or 0.0)
                pos_upl_ratio = float(curr_pos.get("uplRatio", 0.0) or 0.0)
                pos_avg_px = float(curr_pos.get("avgPx", 0.0) or 0.0)
                curr_margin = float(curr_pos.get("margin", 0.0) or 0.0)
                tracker = trackers.get(f"{inst_id}_long", {})
                # （用户拍板 fail-closed）：**追踪器拿不到该仓 ⇒ 视同已达上限**。
                # 读失败时 `load_trackers()` 返回标记型空字典 ⇒ 此处必然命中。
                # 为什么必须这样：`pyramiding_gate` 的「每仓最多加仓 N 次」判据是
                # `scale_count < max`，缺省 0 会让上限**静默失效**（可反复加仓、过度集中）。
                # ⚠️ 诚实说明：下一条 gate 文案会显示"已达最大加仓次数 (N/N)" ——
                # 那是**保守假设**（真实情况是"未知"），本行先把这层说清楚。
                if not tracker:
                    print(f"[Pyramiding] {f['name']} 追踪器缺失 ⇒ 无法核验已加仓次数，"
                          "按 fail-closed 视同已达上限（宁可不加，不可无限加）")
                scale_count = (int(tracker.get("scale_count", 0)) if tracker
                               else MAX_SCALE_IN_COUNT)
                trailing_sl = float(tracker.get("trailingStopPx", 0.0) or 0.0)

                # Ironclad Pyramiding Rules:
                # 1. Base position must be in profit (ROI >= +0.8%) OR stop-loss already moved to/above avg entry px (No-risk trade).
                # 2. Maximum 1 scale-in per position to prevent overconcentration.
                # 3. Combined margin must not exceed MAX_SINGLE_ASSET_MARGIN.
                # 4. AI Confidence must be >= 75%.
                # 5. Momentum & Positioning Gateway: 基于 T4 MACD 柱加速度与 T0 OI 四象限校验动能。
                t4 = f.get("trend_momentum", {}) or {}
                _raw_pct = t4.get("macd_accel_pct") if t4.get("macd_accel_pct") is not None else f.get("macd_accel_pct")
                _px_ref = float(f.get("price", 0.0) or 0.0)
                c_accel = (
                    float(_raw_pct or 0.0)
                    if _raw_pct is not None
                    else ((float(t4.get("macd_accel", f.get("macd_accel", 0.0)) or 0.0) / _px_ref * 100.0) if _px_ref > 0 else 0.0)
                )
                oi_quadrant = str((f.get("smart_money_derivatives", {}) or {})
                                  .get("oi_price_quadrant") or f.get("oi_price_quadrant") or "")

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
                print(f"[挂单对账] fail-closed 拦截 {f['name']} 新增多单下单（本周期对账失败）")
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
                    ct_val=ct_val, step_sz=step_sz, min_sz=step_sz,
                    usdt_available=usdt_available, asset_margin_cap=ASSET_MARGIN_CAP,
                    all_factors=all_factors, trackers=trackers, is_scale_in=is_scale_in,
                    ai_decision=ai_decision,
                )
                if not _p2b_ok:
                    print(f"[Phase2B Risk Guard] 拦截 {f['name']} 做多: {_p2b_reason}")
                    _record_entry_diagnostic(f.get("name"), "gate", ai_conf, _p2b_reason, inst_id=inst_id)
                else:
                    # 统一按最小保证金约束与预算上下文校验并装配开仓意图
                    _order_margin = order_margin_gate(
                        _p2b_margin, size=actual_sz, price=limit_px, ct_val=ct_val,
                        leverage=ai_lever, usdt_available=usdt_available)
                    _side, _pos_side, _venue_ctx = build_order_intent(
                        is_long=True, inst_id=inst_id, actual_sz=actual_sz, ct_val=ct_val,
                        min_sz=step_sz,
                        limit_px=limit_px, ai_lever=ai_lever,
                        margin_usdt=_order_margin,
                        max_margin_usdt=equity_margin_cap(usdt_available),
                        inst_lever_cap=_inst_lever_cap, ai_conf=ai_conf, ai_info=ai_info)
                    if isinstance(_venue_ctx, dict):
                        _venue_ctx["atr"] = atr
                        _venue_ctx["tick_size"] = f.get("tickSz")
                        if not is_scale_in and entry_plan:
                            _venue_ctx["entry_plan"] = dict(entry_plan)
                        try:
                            from scripts.trader.signal_snapshot import build_signal_snapshot as _build_entry_snap
                            _venue_ctx["signal_snapshot"] = _build_entry_snap(f)
                        except Exception:
                            pass
                        if guard is not None:
                            _venue_ctx["entry_guard"] = guard
                        if range_plan:
                            _venue_ctx["demo_range_plan"] = range_plan
                        for _vk in ("confidence_tier", "execution_style", "cycle_id", "playbook", "schema_version", "entry_watch_guard"):
                            if ai_decision.get(_vk):
                                _venue_ctx[_vk] = ai_decision[_vk]
                    accepted, order_ref = submit_protected_limit_order(
                        inst_id, _side, _pos_side, actual_sz, limit_px, tp_px, sl_px,
                        venue_ctx=_venue_ctx)
                    _record_submission(inst_id, accepted, order_ref, _venue_ctx)
                    if accepted:
                        # 通知必须说**实提交值**：市价档下三价已被按现价重锚（见
                        # `submitted_bracket` 的 docstring）；限价档逐位不变。
                        limit_px, tp_px, sl_px = submitted_bracket(
                            _venue_ctx, limit_px, tp_px, sl_px)
                        # ⚠️ 仓位大小一律用**钱**口径（保证金 + 杠杆），不再说张数：
                        # 各币种合约面值算法不同（见 `notifications.money_size_text`）。
                        # 优先用执行层回写的**实提交**保证金；取不到则回落保证金闸门
                        # 结果 `_order_margin`。
                        _exe_margin, _exe_notional = venue_executed_facts(_venue_ctx)
                        _exe_margin = _exe_margin or _order_margin
                        _exe_notional = _exe_notional or round(
                            float(_exe_margin or 0.0) * float(ai_lever or 0.0), 2)
                        _protection = (_venue_ctx or {}).get("protection_status")
                        if _protection in {"unverified", "safety_closed"}:
                            executed_actions.append(
                                f"[{f['name']}] 开仓单 {order_ref} 保护异常: {(_venue_ctx or {}).get('protection_detail')}")
                            pending_inst_ids.add(inst_id)
                            reserved_slot_count += 1
                            reserved_long_count += 1
                            if _protection == "unverified":
                                entries_blocked = True
                            continue
                        if is_scale_in:
                            tracker = trackers.get(f"{inst_id}_long", {})
                            _ord_t = str((_venue_ctx or {}).get("observed_order_type") or "").lower()
                            if _ord_t in ("limit", "post_only"):
                                tracker["pending_scale_in"] = {
                                    "ord_id": str(order_ref),
                                    "base_sz": float(curr_pos.get("pos", 0.0) or 0.0),
                                    "added_sz": float(actual_sz or 0.0),
                                }
                            else:
                                tracker["scale_count"] = tracker.get("scale_count", 0) + 1
                                tracker["entry_sz"] = float(curr_pos.get("pos", 0.0) or 0.0) + float(actual_sz or 0.0)
                                tracker.pop("pending_scale_in", None)
                            save_trackers(trackers)
                            executed_actions.append(entry_action_message(
                                is_long=True, is_scale_in=True, name=f["name"],
                                margin_usdt=_exe_margin, leverage=ai_lever,
                                px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=True, is_scale_in=True, name=f["name"],
                                        margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason,
                                        tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever),
                                    venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional,
                                )
                        else:
                            executed_actions.append(entry_action_message(
                                is_long=True, is_scale_in=False, name=f["name"],
                                margin_usdt=_exe_margin, leverage=ai_lever,
                                px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            pending_inst_ids.add(inst_id)
                            reserved_slot_count += 1
                            reserved_long_count += 1
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=True, is_scale_in=False, name=f["name"],
                                        margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason,
                                        tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever),
                                    venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional,
                                )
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
                    print(f"[首发开空拦截] {f['name']} AI置信度 {ai_conf:.1f}% "
                          f"未达 {MIN_ENTRY_CONFIDENCE:g}% 门禁，宁缺毋滥，拦截入场")
                    _record_entry_diagnostic(
                        f.get("name"), "gate", ai_conf,
                        f"置信度 {ai_conf:.1f}% < 门禁 {MIN_ENTRY_CONFIDENCE:g}%", inst_id=inst_id)

            # Case B: Strict Pyramiding Scale-In (Existing short position in profit/breakeven)
            elif curr_pos and str(curr_pos.get("side", "")).lower() == "short" and inst_id not in pending_inst_ids:
                pos_upl = float(curr_pos.get("upl", 0.0) or 0.0)
                pos_upl_ratio = float(curr_pos.get("uplRatio", 0.0) or 0.0)
                pos_avg_px = float(curr_pos.get("avgPx", 0.0) or 0.0)
                curr_margin = float(curr_pos.get("margin", 0.0) or 0.0)
                tracker = trackers.get(f"{inst_id}_short", {})
                # （用户拍板 fail-closed）：**追踪器拿不到该仓 ⇒ 视同已达上限**。
                # 读失败时 `load_trackers()` 返回标记型空字典 ⇒ 此处必然命中。
                # 为什么必须这样：`pyramiding_gate` 的「每仓最多加仓 N 次」判据是
                # `scale_count < max`，缺省 0 会让上限**静默失效**（可反复加仓、过度集中）。
                # ⚠️ 诚实说明：下一条 gate 文案会显示"已达最大加仓次数 (N/N)" ——
                # 那是**保守假设**（真实情况是"未知"），本行先把这层说清楚。
                if not tracker:
                    print(f"[Pyramiding] {f['name']} 追踪器缺失 ⇒ 无法核验已加仓次数，"
                          "按 fail-closed 视同已达上限（宁可不加，不可无限加）")
                scale_count = (int(tracker.get("scale_count", 0)) if tracker
                               else MAX_SCALE_IN_COUNT)
                trailing_sl = float(tracker.get("trailingStopPx", 0.0) or 0.0)

                t4 = f.get("trend_momentum", {}) or {}
                _raw_pct = t4.get("macd_accel_pct") if t4.get("macd_accel_pct") is not None else f.get("macd_accel_pct")
                _px_ref = float(f.get("price", 0.0) or 0.0)
                c_accel = (
                    float(_raw_pct or 0.0)
                    if _raw_pct is not None
                    else ((float(t4.get("macd_accel", f.get("macd_accel", 0.0)) or 0.0) / _px_ref * 100.0) if _px_ref > 0 else 0.0)
                )
                oi_quadrant = str((f.get("smart_money_derivatives", {}) or {})
                                  .get("oi_price_quadrant") or f.get("oi_price_quadrant") or "")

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
                print(f"[挂单对账] fail-closed 拦截 {f['name']} 新增空单下单（本周期对账失败）")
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
                    ct_val=ct_val, step_sz=step_sz, min_sz=step_sz,
                    usdt_available=usdt_available, asset_margin_cap=ASSET_MARGIN_CAP,
                    all_factors=all_factors, trackers=trackers, is_scale_in=is_scale_in,
                    ai_decision=ai_decision,
                )
                if not _p2b_ok:
                    print(f"[Phase2B Risk Guard] 拦截 {f['name']} 做空: {_p2b_reason}")
                    _record_entry_diagnostic(f.get("name"), "gate", ai_conf, _p2b_reason, inst_id=inst_id)
                else:
                    # 统一按最小保证金约束与预算上下文校验并装配开仓意图
                    _order_margin = order_margin_gate(
                        _p2b_margin, size=actual_sz, price=limit_px, ct_val=ct_val,
                        leverage=ai_lever, usdt_available=usdt_available)
                    _side, _pos_side, _venue_ctx = build_order_intent(
                        is_long=False, inst_id=inst_id, actual_sz=actual_sz, ct_val=ct_val,
                        min_sz=step_sz,
                        limit_px=limit_px, ai_lever=ai_lever,
                        margin_usdt=_order_margin,
                        max_margin_usdt=equity_margin_cap(usdt_available),
                        inst_lever_cap=_inst_lever_cap, ai_conf=ai_conf, ai_info=ai_info)
                    if isinstance(_venue_ctx, dict):
                        _venue_ctx["atr"] = atr
                        _venue_ctx["tick_size"] = f.get("tickSz")
                        if not is_scale_in and entry_plan:
                            _venue_ctx["entry_plan"] = dict(entry_plan)
                        try:
                            from scripts.trader.signal_snapshot import build_signal_snapshot as _build_entry_snap
                            _venue_ctx["signal_snapshot"] = _build_entry_snap(f)
                        except Exception:
                            pass
                        if guard is not None:
                            _venue_ctx["entry_guard"] = guard
                        if range_plan:
                            _venue_ctx["demo_range_plan"] = range_plan
                        for _vk in ("confidence_tier", "execution_style", "cycle_id", "playbook", "schema_version", "entry_watch_guard"):
                            if ai_decision.get(_vk):
                                _venue_ctx[_vk] = ai_decision[_vk]
                    accepted, order_ref = submit_protected_limit_order(
                        inst_id, _side, _pos_side, actual_sz, limit_px, tp_px, sl_px,
                        venue_ctx=_venue_ctx)
                    _record_submission(inst_id, accepted, order_ref, _venue_ctx)
                    if accepted:
                        # 通知必须说**实提交值**：市价档下三价已被按现价重锚（见
                        # `submitted_bracket` 的 docstring）；限价档逐位不变。
                        limit_px, tp_px, sl_px = submitted_bracket(
                            _venue_ctx, limit_px, tp_px, sl_px)
                        # 同多头分支：仓位大小一律**钱**口径（保证金 + 杠杆），不说张数。
                        _exe_margin, _exe_notional = venue_executed_facts(_venue_ctx)
                        _exe_margin = _exe_margin or _order_margin
                        _exe_notional = _exe_notional or round(
                            float(_exe_margin or 0.0) * float(ai_lever or 0.0), 2)
                        _protection = (_venue_ctx or {}).get("protection_status")
                        if _protection in {"unverified", "safety_closed"}:
                            executed_actions.append(
                                f"[{f['name']}] 开仓单 {order_ref} 保护异常: {(_venue_ctx or {}).get('protection_detail')}")
                            pending_inst_ids.add(inst_id)
                            reserved_slot_count += 1
                            reserved_short_count += 1
                            if _protection == "unverified":
                                entries_blocked = True
                            continue
                        if is_scale_in:
                            tracker = trackers.get(f"{inst_id}_short", {})
                            _ord_t = str((_venue_ctx or {}).get("observed_order_type") or "").lower()
                            if _ord_t in ("limit", "post_only"):
                                tracker["pending_scale_in"] = {
                                    "ord_id": str(order_ref),
                                    "base_sz": float(curr_pos.get("pos", 0.0) or 0.0),
                                    "added_sz": float(actual_sz or 0.0),
                                }
                            else:
                                tracker["scale_count"] = tracker.get("scale_count", 0) + 1
                                tracker["entry_sz"] = float(curr_pos.get("pos", 0.0) or 0.0) + float(actual_sz or 0.0)
                                tracker.pop("pending_scale_in", None)
                            save_trackers(trackers)
                            executed_actions.append(entry_action_message(
                                is_long=False, is_scale_in=True, name=f["name"],
                                margin_usdt=_exe_margin, leverage=ai_lever,
                                px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=False, is_scale_in=True, name=f["name"],
                                        margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason,
                                        tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever),
                                    venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional,
                                )
                        else:
                            executed_actions.append(entry_action_message(
                                is_long=False, is_scale_in=False, name=f["name"],
                                margin_usdt=_exe_margin, leverage=ai_lever,
                                px=limit_px, order_ref=order_ref, tp_px=tp_px, sl_px=sl_px))
                            pending_inst_ids.add(inst_id)
                            reserved_slot_count += 1
                            reserved_short_count += 1
                            if notify_trade_open:
                                notify_trade_open(
                                    **trade_open_kwargs(
                                        is_long=False, is_scale_in=False, name=f["name"],
                                        margin_usdt=_exe_margin,
                                        px=limit_px, strat_tag=strat_tag, ai_reason=ai_reason,
                                        tp_px=tp_px, sl_px=sl_px),
                                    leverage=int(ai_lever),
                                    venue=str((_venue_ctx or {}).get("venue") or "okx").lower(),
                                    notional_usdt=_exe_notional,
                                )
                    else:
                        executed_actions.append(entry_failure_message(
                            is_long=False, name=f["name"], order_ref=order_ref))
    return bool(entries_blocked)

