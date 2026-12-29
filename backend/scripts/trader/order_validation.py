"""Pre-trade bracket rescaling, smart order type selection, risk geometry, and sizing guards."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from astra_backend.config import load_trading_env
from astra_backend.execution.cooldowns import portfolio_pause, recent_reentry_stops
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.math_utils import safe_float
from scripts.brain.entry_watches import watch_price_ok
from scripts.factors.range_repricing import RANGE_PLAYBOOK, range_bracket_reason, range_price_valid
from scripts import order_risk as _order_risk
from scripts.risk_constants import trading_parameter
from scripts.trader import brackets as _brackets
from scripts.trader.scenario_exit import breakout_boundary_valid

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def _price_precision(venue_ctx: Optional[Dict[str, Any]], tick_last_raw: Any, default: int = 4) -> int:
    """Resolve price rounding decimals from explicit venue precision before string inspection."""
    if isinstance(venue_ctx, dict):
        raw_p = venue_ctx.get("precision")
        if raw_p not in (None, ""):
            try:
                p_int = int(raw_p)
                if 0 <= p_int <= 12:
                    return p_int
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored invalid venue precision %r: %s", raw_p, exc)
    raw_s = str(tick_last_raw or "").strip()
    if raw_s:
        try:
            from decimal import Decimal
            norm_s = format(Decimal(raw_s).normalize(), "f")
            if "." in norm_s:
                return len(norm_s.split(".", 1)[1])
        except Exception as exc:
            _logger.debug("Decimal precision fallback for %r: %s", raw_s, exc)
            if "." in raw_s:
                return len(raw_s.split(".", 1)[1])
    return default


def _extract_confirmed_lever(row: Dict[str, Any]) -> float:
    """Pick the first positive numeric leverage field (avoids treating Gate's '0' string as truthy)."""
    for key in ("lever", "cross_leverage_limit", "leverage"):
        val = safe_float(row.get(key))
        if val > 0:
            return val
    return 0.0


def resolve_execution_brackets(
    *,
    inst_id: str,
    side: str,
    pos_side: str,
    price: float,
    tp_px: float,
    sl_px: float,
    anchor_last: float,
    tick_last_raw: Any,
    exec_tick_used: bool,
    exec_bid: float,
    exec_ask: float,
    exec_spread_pct: float,
    target_venue: str,
    env: Any,
    ctx: Dict[str, Any],
    venue_ctx: Optional[Dict[str, Any]],
    range_plan: Any,
    is_v2_range: bool,
    initial_tp_plan: Any,
    min_rr_tp: Optional[float] = None,
    reservation: Any,
    release_signal_reservation: Any,
) -> Tuple[bool, Dict[str, Any] | str]:
    """Compute final entry price, order type, and SL/TP brackets or fail-closed rejection reason."""
    effective_px, effective_tp, effective_sl = price, tp_px, sl_px
    quote_policy = (venue_ctx or {}).get("suite_quote")
    if quote_policy:
        from astra_backend.strategy_suite import quote_allowed

        if not quote_allowed(quote_policy, price, exec_bid, exec_ask, pos_side == "long"):
            release_signal_reservation(reservation, "套件报价限制")
            return False, "套件报价缺失或超出价差、滑点上限"

    if env.simulated and not exec_tick_used:
        try:
            demo_last = anchor_last
            if demo_last > 0 and price > 0:
                divergence = abs(price - demo_last) / demo_last
                if divergence > 0.05:
                    scale = demo_last / price
                    prec = _price_precision(venue_ctx, tick_last_raw, default=4)
                    effective_px = round(price * scale, prec)
                    effective_tp = round(tp_px * scale, prec)
                    effective_sl = round(sl_px * scale, prec)
                    if pos_side == "long":
                        if effective_sl >= effective_px:
                            effective_sl = round(effective_px * 0.98, prec)
                        if effective_tp <= effective_px:
                            effective_tp = round(effective_px * 1.04, prec)
                    else:
                        if effective_sl <= effective_px:
                            effective_sl = round(effective_px * 1.02, prec)
                        if effective_tp >= effective_px:
                            effective_tp = round(effective_px * 0.96, prec)
        except Exception as exc:
            _out_log.warning("[demo rescale] warn %s 沙盒报价重算失败，按当前值提交: %s", inst_id, exc)

    exec_style = str(venue_ctx.get("execution_style") or "").strip().lower() if isinstance(venue_ctx, dict) else ""
    if is_v2_range:
        exec_style = "post_only_maker"
    from astra_backend.direction_review.guard import should_forbid_pullback_ioc

    forbid_pullback_ioc = should_forbid_pullback_ioc(exec_style, ctx, venue_ctx)
    configured_mode = str(load_trading_env().get("order_mode") or "limit").strip().lower()
    if range_plan or exec_style == "post_only_maker":
        raw_order_mode = "limit"
    elif exec_style == "pullback_limit":
        # P1-6: in smart mode, allow mid/high pullback_limit orders to execute near/crossing quotes via smart IOC
        # unless opt-in E switch forbids IOC upgrade under breadth conflict.
        raw_order_mode = (
            "limit"
            if forbid_pullback_ioc
            else ("smart" if (configured_mode == "smart" and not is_v2_range) else "limit")
        )
    elif exec_style == "market_ioc" and ctx.get("confidence_tier"):
        raw_order_mode = "limit" if configured_mode == "limit" else "smart"
    elif exec_style == "market_ioc":
        raw_order_mode = "market"
    else:
        raw_order_mode = configured_mode

    smart_conf = float(venue_ctx.get("confidence", 0.0) or 0.0) if isinstance(venue_ctx, dict) else 0.0
    _smart_atr = float(venue_ctx.get("atr") or 0.0) if isinstance(venue_ctx, dict) else 0.0
    _smart_atr_pct = (_smart_atr / anchor_last) if (_smart_atr > 0 and anchor_last > 0) else 0.0
    order_mode = _brackets.resolve_effective_order_mode(
        raw_order_mode,
        planned_px=effective_px,
        market_px=anchor_last,
        is_long=(pos_side == "long"),
        confidence=smart_conf,
        spread_pct=exec_spread_pct,
        atr_pct=_smart_atr_pct,
    )

    if order_mode == "market":
        mk_prec = _price_precision(venue_ctx, tick_last_raw, default=4)
        plan_tp, plan_sl = effective_tp, effective_sl
        anchored = _brackets.reanchor_brackets_to_market(
            entry=effective_px, tp=effective_tp, sl=effective_sl,
            market=anchor_last, is_long=(pos_side == "long"), prec=mk_prec,
        )
        if anchored is None:
            mk_rej = (
                f"市价单需按现价锚定保护价，但现价不可用"
                f"（现价={anchor_last:g}、计划价={effective_px:g}）"
            )
            _out_log.warning("[市价锚定] 拒单 %s: %s", inst_id, mk_rej)
            release_signal_reservation(reservation, "市价锚定缺现价")
            return False, f"市价锚定拒绝: {mk_rej}"
        effective_px, effective_tp, effective_sl = anchored
        _out_log.info(
            "[市价锚定] %s 现价=%g 计划TP=%g/SL=%g → 实提TP=%g/SL=%g",
            inst_id, anchor_last, plan_tp, plan_sl, effective_tp, effective_sl,
        )

    if initial_tp_plan is None and not is_v2_range:
        try:
            from decimal import Decimal
            _px_str = format(Decimal(str(effective_px)).normalize(), "f")
            tp_prec = len(_px_str.split(".")[1]) if "." in _px_str else 2
            if effective_px > 0 and effective_px < 0.01:
                tp_prec = max(tp_prec, 8)
            tp_atr = 0.0
            if isinstance(venue_ctx, dict):
                try:
                    tp_atr = float(venue_ctx.get("atr") or 0.0)
                except (TypeError, ValueError):
                    tp_atr = 0.0
            exit_policy = ((venue_ctx or {}).get("entry_plan") or {}).get("strategy_exit_policy")
            effective_tp = _brackets.clamp_take_profit_width(
                is_long=(pos_side == "long"),
                limit_px=effective_px, sl_px=effective_sl, tp_px=effective_tp,
                atr=tp_atr, prec=tp_prec, min_rr=min_rr_tp,
                **({"chandelier_4h": exit_policy == "chandelier"} if exit_policy else {}),
            )
        except Exception as exc:
            _out_log.warning("[止盈宽度] warn %s 收窄失败，按原 TP 发送: %s", inst_id, exc)

    try:
        tick = (venue_ctx or {}).get("tick_size")
        if not tick:
            tick = _brackets.instrument_price_tick(inst_id)
        if initial_tp_plan is None and isinstance(effective_tp, (int, float)):
            tp_round_up = pos_side == ("short" if is_v2_range else "long")
            effective_tp = _brackets.align_protection_price(effective_tp, tick, is_long=tp_round_up)
        if isinstance(effective_sl, (int, float)):
            effective_sl = _brackets.align_protection_price(effective_sl, tick, is_long=pos_side == "long")
        if tick and isinstance(effective_px, (int, float)) and effective_px > 0:
            effective_px = _brackets.align_protection_price(effective_px, tick, is_long=(pos_side == "short"))
    except (ArithmeticError, ValueError, TypeError) as exc:
        release_signal_reservation(reservation, "保护价格步长异常")
        return False, f"保护价格步长异常: {exc}"

    smart_ord_prec = _price_precision(venue_ctx, tick_last_raw, default=4)
    effective_raw_for_smart = (
        "smart"
        if (
            not range_plan
            and (
                exec_style == "market_ioc"
                or (
                    exec_style == "pullback_limit"
                    and configured_mode == "smart"
                    and not is_v2_range
                    and not forbid_pullback_ioc
                )
            )
        )
        else raw_order_mode
    )
    ord_type = _brackets.resolve_smart_order_type(
        effective_raw_for_smart,
        order_mode,
        is_long=(pos_side == "long"),
        planned_px=effective_px,
        bid_px=exec_bid,
        ask_px=exec_ask,
        range_plan=range_plan,
    )
    if not range_plan and exec_style == "post_only_maker":
        ord_type = "post_only"
    if ctx.get("confidence_tier") and order_mode == "market" and ord_type != "ioc":
        release_signal_reservation(reservation, "智能委托缺少 IOC 围栏报价")
        return False, "tier_ioc_quote_unavailable"
    if ord_type == "ioc":
        atr_val = float(venue_ctx.get("atr") or 0.0) if isinstance(venue_ctx, dict) else 0.0
        atr_pct = (atr_val / anchor_last) if (atr_val > 0 and anchor_last > 0) else 0.0
        collar_px = _brackets.compute_ioc_collar_price(
            is_long=(pos_side == "long"),
            bid_px=exec_bid,
            ask_px=exec_ask,
            market_px=anchor_last,
            atr_pct=atr_pct,
            prec=smart_ord_prec,
        )
        if collar_px and collar_px > 0:
            if tick:
                collar_px = _brackets.align_protection_price(collar_px, tick, is_long=(pos_side == "long"))
            entry_px: Optional[float] = collar_px
        else:
            ord_type = "market"
            entry_px = None
    else:
        entry_px = None if ord_type == "market" else effective_px

    if forbid_pullback_ioc:
        crosses_live = (
            (pos_side == "long" and exec_ask > 0 and effective_px >= exec_ask)
            or (pos_side == "short" and exec_bid > 0 and effective_px <= exec_bid)
        )
        if crosses_live:
            release_signal_reservation(reservation, "pullback_breadth_no_chase")
            return False, "pullback_breadth_no_chase"
        if ord_type in ("ioc", "market"):
            ord_type = "limit"
            entry_px = effective_px

    # P0-3: prevent non-range post_only orders from crossing the live BBO (avoids -5022 / 51008 / dead Gate POC).
    if ord_type == "post_only" and not range_plan and not is_v2_range and entry_px and exec_bid > 0 and exec_ask > 0:
        is_crossing_book = (pos_side == "long" and entry_px >= exec_ask) or (
            pos_side == "short" and entry_px <= exec_bid
        )
        if is_crossing_book:
            tick_f = safe_float(tick)
            clamped_px = 0.0
            if tick_f > 0:
                raw_passive = (exec_ask - tick_f) if pos_side == "long" else (exec_bid + tick_f)
                if raw_passive > 0:
                    clamped_px = _brackets.align_protection_price(
                        raw_passive, tick, is_long=(pos_side == "short")
                    )
            still_crossing = clamped_px <= 0 or (
                (pos_side == "long" and clamped_px >= exec_ask)
                or (pos_side == "short" and clamped_px <= exec_bid)
            )
            if not still_crossing and clamped_px > 0:
                entry_px = clamped_px
                effective_px = clamped_px
            elif not ctx.get("entry_watch_guard"):
                ord_type = "limit"

    if quote_policy and quote_policy.get("maker_only") and ord_type != "post_only":
        release_signal_reservation(reservation, "套件要求只挂单")
        return False, "套件要求只挂单"
    if quote_policy and quote_policy.get("max_drift_bps"):
        from astra_backend.strategy_suite import within_limit

        if not within_limit(price, entry_px, pos_side == "long", quote_policy["max_drift_bps"]):
            release_signal_reservation(reservation, "套件成交价格限制")
            return False, "套件成交价格限制"

    guard = venue_ctx.get("entry_guard") if isinstance(venue_ctx, dict) else None
    if guard is not None:
        from scripts.factors.dual_engine import trend_guard_quote_ok

        executable_px = (exec_ask if pos_side == "long" else exec_bid) or anchor_last
        order_px = entry_px if entry_px is not None else executable_px
        if not all(trend_guard_quote_ok(px, guard) for px in (anchor_last, order_px)):
            release_signal_reservation(reservation, "行情保护：下单报价超出确认区间")
            return False, "行情保护：下单报价超出确认区间"

    if initial_tp_plan is not None:
        from scripts.factors.initial_take_profit import select_initial_take_profit

        is_long = pos_side == "long"
        reference_px = entry_px if entry_px is not None else effective_px
        if ord_type == "market":
            if is_long and exec_ask > reference_px:
                reference_px = exec_ask
            if not is_long and 0 < exec_bid < reference_px:
                reference_px = exec_bid
        target, reason = select_initial_take_profit(
            entry=reference_px, stop=effective_sl, is_long=is_long, tick_size=tick,
            plan={
                **initial_tp_plan,
                "min_net_rr": float(trading_parameter("ASTRA_MIN_RISK_REWARD")),
                "max_gross_rr": float(trading_parameter("ASTRA_MAX_RISK_REWARD")),
            },
        )
        if target is None:
            release_signal_reservation(reservation, "初始止盈复验拒绝")
            return False, f"初始止盈复验拒绝: {reason}"
        effective_tp = target["price"]
        if isinstance(venue_ctx, dict):
            venue_ctx.setdefault("entry_plan", {})["initial_tp"] = target
        _out_log.info("[初始止盈] %s %s TP=%g 净盈亏比=%gR", inst_id, target["source"], effective_tp, target["net_rr"])

    if range_plan:
        from scripts.backtest.shadow_entries import _payoff

        risk, reward = _payoff(effective_px, effective_sl, effective_tp, 1 if pos_side == "long" else -1)
        if risk <= 0 or reward < risk * range_plan["min_rr"]:
            release_signal_reservation(reservation, "震荡入场扣费后盈亏比不达标")
            return False, "震荡限价单最终保护价的扣费后盈亏比不达标"

    if isinstance(venue_ctx, dict):
        venue_ctx["submitted_px"] = effective_px
        venue_ctx["submitted_tp"] = effective_tp
        venue_ctx["submitted_sl"] = effective_sl

    return True, {
        "effective_px": effective_px,
        "effective_tp": effective_tp,
        "effective_sl": effective_sl,
        "ord_type": ord_type,
        "entry_px": entry_px,
    }


def validate_pre_submission_gates(
    *,
    inst_id: str,
    side: str,
    pos_side: str,
    size: float,
    effective_px: float,
    effective_tp: float,
    effective_sl: float,
    ord_type: str,
    entry_px: Optional[float],
    anchor_last: float,
    exec_tick_used: bool,
    exec_bid: float,
    exec_ask: float,
    exec_spread_pct: float,
    cross_pct: float,
    far_pct: float,
    venue_ctx: Optional[Dict[str, Any]],
    ctx: Dict[str, Any],
    env: Any,
    is_v2_range: bool,
    range_setup: Any,
    stop_cooldown_file: Any,
    max_leverage: float,
    okx_rest: Any,
    quantize_size: Any,
    ai_conf: float = 0.0,
    min_rr_geom: float = 0.0,
    reservation: Any,
    release_signal_reservation: Any,
    gate_checker: Any,
) -> Tuple[bool, Dict[str, Any] | str]:
    """Verify net edge, geometry, price cross/far sanity, venue gate, leverage, sizing, and watch guards."""
    action_type = "BUY_LONG" if pos_side == "long" else "SELL_SHORT"
    net_rr = 0.0
    edge = 0.0
    if ctx.get("confidence_tier") or is_v2_range:
        from scripts.brain.portfolio_v2 import compute_net_rr_and_edge_multiple, estimate_round_trip_cost_pct

        if ord_type == "post_only":
            final_style = "post_only_maker"
        elif ord_type == "limit":
            final_style = "pullback_limit"
        else:
            final_style = "market_ioc"
        cost = estimate_round_trip_cost_pct(final_style, spread_bps=exec_spread_pct * 10_000)
        net_rr, edge = compute_net_rr_and_edge_multiple(action_type, effective_px, effective_sl, effective_tp, cost)
        if ctx.get("confidence_tier") and (net_rr < 1.2 or (is_v2_range and edge < 4.0)):
            release_signal_reservation(reservation, "净盈亏比或成本倍数不足")
            return False, "tier_net_edge_below_min"

    if is_v2_range:
        reason = range_bracket_reason(range_setup, action_type, effective_px, effective_sl, effective_tp)
        crosses_book = effective_px >= exec_ask if side == "buy" else effective_px <= exec_bid
        if not reason and (crosses_book or not range_price_valid(range_setup, anchor_last, target=effective_tp)):
            reason = "range_entry_no_longer_valid"
        if not reason and (net_rr < 1.2 or edge < 4.0):
            reason = "range_net_edge_below_min"
        if reason:
            release_signal_reservation(reservation, reason)
            return False, reason

    is_valid, reason, _ = _order_risk.validate_quote_geometry_and_rr(
        action_type, effective_px, effective_tp, effective_sl,
        confidence=ai_conf, min_rr_floor=min_rr_geom,
    )
    if not is_valid:
        _out_log.warning(
            "[Order Rejected] 最终有效开仓报价未通过核心安全复验: %s (px=%s, tp=%s, sl=%s)",
            reason, effective_px, effective_tp, effective_sl,
        )
        release_signal_reservation(reservation, "核心安全复验拒绝")
        return False, f"最终订单核心安全复验拒绝: {reason}"

    if anchor_last > 0 and effective_px > 0:
        if action_type == "BUY_LONG" and effective_px > anchor_last * (1.0 + cross_pct):
            rej = f"入场价穿价幻觉：BUY 限价 {effective_px:g} 高于现价 {anchor_last:g} 超阈值({max(0.0,(effective_px/anchor_last-1)*100):.2f}%>{cross_pct*100:.1f}%)，将即时成交于意外价且 SL 锚点失真"
            _out_log.warning("[价格锚定] 拒单 %s: %s", inst_id, rej)
            release_signal_reservation(reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {rej}"
        if action_type == "SELL_SHORT" and effective_px < anchor_last * (1.0 - cross_pct):
            rej = f"入场价穿价幻觉：SELL 限价 {effective_px:g} 低于现价 {anchor_last:g} 超阈值({max(0.0,(1-effective_px/anchor_last)*100):.2f}%>{cross_pct*100:.1f}%)，将即时成交于意外价且 SL 锚点失真"
            _out_log.warning("[价格锚定] 拒单 %s: %s", inst_id, rej)
            release_signal_reservation(reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {rej}"
        if abs(effective_px - anchor_last) / anchor_last > far_pct:
            rej = f"入场价与现价距离 {abs(effective_px/anchor_last-1)*100:.1f}% 超荒谬阈值 {far_pct*100:.0f}%，判定为幻觉报价拒单"
            _out_log.warning("[价格锚定] 拒单 %s: %s", inst_id, rej)
            release_signal_reservation(reservation, "价格锚定拒绝")
            return False, f"价格锚定拒绝: {rej}"

    watch = ctx.get("entry_watch_guard")
    now_ms = int(time.time() * 1000)
    if stop_cooldown_file and ctx.get("schema_version") == "llm_portfolio_v2":
        stops, corrupt = recent_reentry_stops(
            stop_cooldown_file, environment=env.mode, account=getattr(env, "identity", ""), now_ms=now_ms,
        )
        stop = stops.get(f"{inst_id}_{pos_side}")
        if corrupt or (stop and not (
            watch and stop["stopped_ms"] < watch.get("created_ms", 0) < watch.get("confirmed_ms", 0) <= now_ms
        )):
            release_signal_reservation(reservation, "entry_watch_reentry_needs_fresh_close")
            return False, "entry_watch_reentry_needs_fresh_close"

    if stop_cooldown_file:
        pause = portfolio_pause(stop_cooldown_file, environment=env.mode, account=getattr(env, "identity", ""),
                                side=pos_side, now=now_ms // 1000)
        if pause:
            release_signal_reservation(reservation, pause)
            return False, pause

    from astra_backend.direction_review.guard import validate_runtime_direction_guard

    dir_ok, dir_why = validate_runtime_direction_guard(
        inst_id=inst_id,
        pos_side=pos_side,
        ctx=ctx,
        venue=str(getattr(env, "venue", "") or ""),
        account_key=str(getattr(env, "identity", "") or ""),
        environment=str(getattr(env, "mode", "") or ""),
        now_ms=now_ms,
    )
    if not dir_ok:
        release_signal_reservation(reservation, dir_why)
        return False, dir_why

    gate_ok, gate_why = gate_checker(action_type)
    if not gate_ok:
        return False, gate_why

    # Optional L2 orderbook liquidity impact gate (reads fresh WS sidecar depth snapshot)
    try:
        from astra_backend.config import env_bool, env_float, resolve_data_dir

        if env_bool("ASTRA_L2_LIQUIDITY_GATE_ENABLED", False):
            import json as _json
            import time as _time
            from astra_backend.execution.smart_amend import check_l2_liquidity_impact

            ws_path = resolve_data_dir() / "market_stream_health.json"
            depth_snap = None
            if ws_path.is_file():
                ws_raw = _json.loads(ws_path.read_text(encoding="utf-8"))
                lp = (ws_raw.get("latest_prices") or {}).get(inst_id) if isinstance(ws_raw, dict) else None
                if isinstance(lp, dict) and (_time.time() * 1000 - float(lp.get("ts_ms") or 0)) <= 30_000:
                    depth_snap = lp
            _ct_v = float((venue_ctx or {}).get("ct_val") or (venue_ctx or {}).get("ctVal") or 1.0)
            est_notional = float(size) * _ct_v * float(effective_px or anchor_last or 0.0)
            l2_res = check_l2_liquidity_impact(
                order_notional_usdt=est_notional,
                side=side,
                depth_snapshot=depth_snap,
                max_spread_bps=env_float("ASTRA_L2_MAX_SPREAD_BPS", 25.0),
                min_depth_coverage_ratio=env_float("ASTRA_L2_MIN_DEPTH_COVERAGE_RATIO", 3.0),
            )
            if not l2_res.ok:
                release_signal_reservation(reservation, l2_res.reason)
                return False, f"L2流动性门禁拒绝: {l2_res.reason}"
    except Exception as l2_exc:
        _logger.debug("L2 liquidity gate check skipped for %s: %s", inst_id, l2_exc)

    want_lever = 0.0
    if isinstance(venue_ctx, dict):
        try:
            want_lever = float(venue_ctx.get("leverage") or 0.0)
        except (TypeError, ValueError):
            want_lever = 0.0
    if want_lever > 0:
        want_lever = max(1.0, min(want_lever, float(max_leverage or 20.0)))
        try:
            leverage_rows = okx_rest.set_leverage(inst_id, int(want_lever), mgn_mode="cross", pos_side=(pos_side or None))
            if ctx.get("confidence_tier"):
                confirmed = any(
                    _extract_confirmed_lever(row) == int(want_lever)
                    for row in (leverage_rows or []) if isinstance(row, dict)
                )
                if not confirmed:
                    raise ValueError("交易所未确认请求的杠杆档位")
        except Exception as lev_exc:
            if ctx.get("confidence_tier"):
                release_signal_reservation(reservation, "杠杆档位未确认")
                return False, f"tier_leverage_not_confirmed: {lev_exc}"
            _out_log.warning(
                "[杠杆落地] warn %s 设档至 %dx 失败，按账户现档发单（不影响 TP/SL 覆盖）: %s",
                inst_id, int(want_lever), lev_exc,
            )

    if isinstance(venue_ctx, dict):
        def _okx_num(_key: str) -> float:
            try:
                return float(venue_ctx.get(_key) or 0.0)
            except (TypeError, ValueError):
                return 0.0

        okx_m = _okx_num("margin_usdt")
        okx_ct = _okx_num("ct_val")
        okx_min = _okx_num("min_sz")
        okx_lot = _okx_num("lot_sz")
        okx_min_notional = _okx_num("min_notional")
        okx_lev = want_lever if want_lever > 0 else _okx_num("leverage")
        if okx_m > 0 and okx_ct > 0 and okx_lev > 0 and effective_px > 0:
            okx_step = okx_lot or okx_min or 1.0
            eff_min_sz = okx_min or okx_step
            okx_want = (okx_m * okx_lev) / (okx_ct * effective_px)
            okx_size_from_margin = quantize_size(okx_want + 1e-9, okx_step)
            if okx_size_from_margin < eff_min_sz and size >= eff_min_sz and okx_want >= eff_min_sz * 0.995:
                # Preserve 1-lot orders when 4-decimal margin rounding or a 1-tick quote move shaves <0.5%.
                okx_size_from_margin = quantize_size(eff_min_sz, okx_step)
            order_notional = okx_size_from_margin * okx_ct * effective_px
            if okx_size_from_margin < eff_min_sz or (okx_min_notional > 0 and order_notional + 1e-9 < okx_min_notional):
                min_notional = max(eff_min_sz * okx_ct * effective_px, okx_min_notional)
                release_signal_reservation(reservation, "保证金换算张数低于最小下单量")
                return False, (
                    f"{inst_id} 按保证金 {okx_m:.2f}U × {okx_lev:g}x 换算出的张数"
                    f"低于交易所最小下单量（最小下单名义 {min_notional:.2f}U）"
                    f"—— 请提高单笔保证金或改用其他标的"
                )
            size = okx_size_from_margin

    scenario_exit = None
    entry_plan = ctx.get("entry_plan") or {}
    if is_v2_range:
        scenario_exit = {
            "playbook": RANGE_PLAYBOOK,
            "invalidation_price": range_setup["low" if pos_side == "long" else "high"],
        }
    elif ctx.get("playbook") == "squeeze_breakout" and entry_plan.get("strategy_version"):
        boundary = safe_float(entry_plan.get("breakout_level"))
        is_long = pos_side == "long"
        if not breakout_boundary_valid(boundary, entry_px or anchor_last, effective_sl, is_long=is_long):
            release_signal_reservation(reservation, "breakout_boundary_missing_or_invalid")
            return False, "breakout_boundary_missing_or_invalid"
        if not exec_tick_used or not breakout_boundary_valid(boundary, anchor_last, effective_sl, is_long=is_long):
            release_signal_reservation(reservation, "breakout_execution_quote_inside_range_or_missing")
            return False, "breakout_execution_quote_inside_range_or_missing"
        scenario_exit = {"playbook": "squeeze_breakout", "invalidation_price": boundary}

    if watch is not None:
        if (
            watch["action"] != action_type
            or int(time.time() * 1000) >= watch["valid_until_ms"]
            or ord_type != "post_only"
            or not exec_tick_used
            or not 0 < exec_bid <= exec_ask
            or not watch_price_ok(watch, anchor_last)
            or not watch_price_ok(watch, entry_px)
        ):
            release_signal_reservation(reservation, "entry_watch_quote_or_deadline")
            return False, "entry_watch_quote_or_deadline"

    return True, {
        "size": size,
        "want_lever": want_lever,
        "scenario_exit": scenario_exit,
        "entry_plan": entry_plan,
        "watch": watch,
    }
