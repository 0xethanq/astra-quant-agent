"""受保护限价单提交（唯一落单主路径，依赖由门面调用期同名注入）。"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional, Tuple

from astra_backend.editions import active_venue as _active_venue
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.trace.order_intent_repo import TrialBlocked
from scripts.factors.range_repricing import RANGE_PLAYBOOK, range_setup_fresh
from scripts.risk_constants import trading_parameter
from scripts.trader.order_dispatch import (
    accepts_kwarg as _accepts_kwarg,
    is_ambiguous_transport_error as _is_ambiguous_transport_error,
    is_valid_recovered_order as _is_valid_recovered_order,
    make_client_order_id,
    open_order_intent_trace,
    submit_order_with_recovery,
)
from scripts.trader.order_protection_attach import finalize_accepted_order
from scripts.trader.order_validation import resolve_execution_brackets, validate_pre_submission_gates

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

__all__ = [
    "_accepts_kwarg",
    "_is_ambiguous_transport_error",
    "_is_valid_recovered_order",
    "_shared_venue_entry_gate",
    "make_client_order_id",
    "submit_protected_limit_order",
]


def _shared_venue_entry_gate(
    *,
    venue: str,
    asset: str,
    action: str,
    margin_unclamped: float,
    leverage: float,
    confidence: float,
    current_environment: Any,
) -> Tuple[bool, str]:
    """执行入场前场所敞口与持仓模式检查；校验依赖或核算异常时按 fail-closed 拒单。"""
    target = str(venue or "").strip().lower()
    try:
        from astra_backend.exchanges.registry import get_adapter
        from astra_backend.execution import check_total_exposure as _check_exposure
        from astra_backend.execution.venue_gate import venue_entry_gate
    except Exception as exc:  # pragma: no cover
        return False, f"入场闸门不可用（fail-closed 拒单）: {exc}"

    env_name = str(getattr(current_environment(), "mode", "") or "") or None
    try:
        ad = get_adapter(target, environment=env_name)
    except Exception as exc:
        return False, f"入场闸门适配器不可用（fail-closed 拒单）: {exc}"
    if ad is None:
        return False, f"入场闸门适配器不可用（fail-closed 拒单）: {target}"

    caps = getattr(ad, "capabilities", None)
    declared = tuple(getattr(caps, "position_modes", ()) or ())
    ready = tuple(getattr(caps, "entry_ready_position_modes", ()) or ())
    probe = getattr(ad, "detect_position_mode", None)
    mode_checked = bool(declared and callable(probe))

    _cache: dict[str, str] = {}

    def _position_mode() -> str:
        if "m" not in _cache:
            _cache["m"] = str(probe() or "unknown").strip().lower()
        return _cache["m"]

    cap = 0.0
    try:
        try:
            from scripts.risk_constants import MAX_TOTAL_EXPOSURE_USDT as _CAP
        except ImportError:
            from risk_constants import MAX_TOTAL_EXPOSURE_USDT as _CAP
        cap = float(_CAP or 0.0)
    except Exception as exc:
        _logger.debug("Total exposure cap lookup unavailable, defaulting to 0.0: %s", exc)
        cap = 0.0

    exposure_fail = None
    if cap > 0:

        def _positions_reader() -> list[dict[str, Any]]:
            if ad is None:
                raise RuntimeError("OKX 适配器不可用，无法读取持仓核算敞口")
            return [dict(p, venue=target) for p in (ad.positions() or [])]

        def _fail_factory(stage: str, detail: str, **extra: Any) -> dict[str, Any]:
            return {
                "stage": stage,
                "detail": detail,
                "venue": str(extra.pop("venue", target) or target),
                **extra,
            }

        try:
            exposure_fail = _check_exposure(
                venue=target, asset=asset, action=action, margin=margin_unclamped,
                leverage=leverage, total_exposure_cap=cap, all_positions=None,
                positions_reader=_positions_reader, fail_factory=_fail_factory,
            )
        except Exception as exc:
            return False, f"跨所敞口不可核算（fail-closed 拒单）: {exc}"

    try:
        rejection = venue_entry_gate(
            venue=target, asset=asset,
            exposure_fail=exposure_fail,
            position_mode=_position_mode,
            declared_modes=declared, entry_ready_modes=ready,
            mode_checked=mode_checked,
        )
    except Exception as exc:
        return False, f"入场闸门执行失败（fail-closed 拒单）: {exc}"
    if rejection is None:
        return True, ""
    return False, f"{rejection.get('stage')}: {rejection.get('detail')}"


def submit_protected_limit_order(
    inst_id: str,
    side: str,
    pos_side: str,
    size: float,
    price: float,
    tp_px: float,
    sl_px: float,
    venue_ctx: Optional[Dict[str, Any]] = None,
    *,
    confirm_signal_reservation: Any,
    record_open_intent: Any,
    release_signal_reservation: Any,
    route_and_reserve_signal: Any,
    MAX_LEVERAGE: Any,
    MIN_LEVERAGE: Any,
    canonical_base: Any,
    current_environment: Any,
    fetch_ticker: Any,
    okx_rest: Any,
    quantize_size: Any,
    venue_registry: Any,
    confirm_filled_protection: Any = None,
    stop_cooldown_file: Any = None,
) -> Tuple[bool, str]:
    """Submit a protected limit order; acceptance is not treated as a fill."""
    _ = MIN_LEVERAGE
    env = current_environment()
    range_plan = venue_ctx.get("demo_range_plan") if isinstance(venue_ctx, dict) else None
    initial_tp_plan = venue_ctx.get("initial_tp_plan") if isinstance(venue_ctx, dict) else None
    ctx = venue_ctx if isinstance(venue_ctx, dict) else {}
    is_v2_range = ctx.get("playbook") == RANGE_PLAYBOOK and ctx.get("schema_version") == "llm_portfolio_v2"
    range_setup = (ctx.get("entry_plan") or {}).get("range_setup_15m") if is_v2_range else None
    if is_v2_range and not range_setup:
        return False, "range_missing_closed_rejection"
    if range_plan and (not env.simulated or env.mode != "demo"):
        return False, "震荡区间边缘策略仅允许在模拟盘执行"

    def _ctx_num(_key: str) -> float:
        if not isinstance(venue_ctx, dict):
            return 0.0
        try:
            return float(venue_ctx.get(_key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    trial_account = ctx.get("trial_account")
    if trial_account or (ctx.get("entry_plan") or {}).get("demo_trial"):
        if (not trial_account or trial_account != env.identity or env.mode != "demo" or not env.simulated
                or not (ctx.get("entry_plan") or {}).get("demo_trial") or side != "buy" or pos_side != "long"
                or canonical_base(inst_id) != "BTC" or ctx.get("schema_version") != "llm_portfolio_v2"):
            return False, "trial_invalid_scope"
    reservation = None
    target_venue = _active_venue()
    if isinstance(venue_ctx, dict):
        routing = route_and_reserve_signal(
            inst_id, side, price,
            notional_usdt=_ctx_num("notional_usdt"),
            margin_usdt=_ctx_num("margin_usdt"),
            intent_id=str(venue_ctx.get("intent_id") or ""),
            leverage=_ctx_num("leverage"),
        )
        if not routing["ok"]:
            return False, str(routing.get("error") or "路由拒绝")
        reservation = routing.get("reservation")
        target_venue = str(routing.get("venue") or _active_venue()).lower()
        venue_ctx.setdefault("target_venue", target_venue)
        venue_ctx.setdefault("venue", target_venue)
    else:
        _out_log.warning(
            "[US-003 决策面] warn %s 提交未携带 venue_ctx——未经选所路由/预算预留，仅限非 AI 信号通用路径",
            inst_id,
        )

    try:
        from astra_backend.exchanges.listing import ensure_contract_listed

        native_contract = venue_registry.native_symbol_pure(canonical_base(inst_id), target_venue)
        list_env = str(getattr(env, "mode", "") or ("demo" if env.simulated else "live")).lower()
        check = ensure_contract_listed(target_venue, list_env, native_contract)
        if not check.ok:
            _out_log.warning("[listing gate] 拒绝下单 %s→%s (%s): %s", inst_id, native_contract, target_venue, check.reason)
            release_signal_reservation(reservation, "合约对账拒绝")
            return False, f"合约对账拒绝: {check.reason}"
    except Exception as exc:
        _out_log.warning("[listing gate] warn 对账不可用，跳过（不阻塞）: %s", exc)

    # Run funding-rate gate BEFORE final BBO capture so post_only/IOC pricing uses the freshest quote right before POST /order.
    if callable(getattr(okx_rest, "funding_rate", None)):
        max_adverse_fr = float(trading_parameter("ASTRA_MAX_ADVERSE_FUNDING_PCT") or 0.0)
        if max_adverse_fr > 0:
            try:
                fr_row = okx_rest.funding_rate(inst_id, env=env)
                if isinstance(fr_row, dict) and fr_row.get("fundingRate") not in (None, ""):
                    exec_fr = float(fr_row["fundingRate"])
                    fr_adverse = (pos_side == "long" and exec_fr > max_adverse_fr) or (
                        pos_side == "short" and exec_fr < -max_adverse_fr
                    )
                    if fr_adverse:
                        venue_label = "模拟盘" if env.simulated is True else "实盘"
                        dir_label = "做多" if pos_side == "long" else "做空"
                        rej = (
                            f"{venue_label}当期资金费率({exec_fr*100:+.4f}%/8h)严重不利于{dir_label}"
                            f"(阈值 ±{max_adverse_fr*100:.3f}%)，拒绝开仓以防资金费失血"
                        )
                        _out_log.warning("[Funding Guard] 拒单 %s: %s", inst_id, rej)
                        release_signal_reservation(reservation, "资金费率不利拒绝")
                        return False, f"{venue_label}资金费率不利拒绝: {rej}"
            except Exception as exc:
                _out_log.warning("[Funding Guard] warn 执行盘口资金费率获取失败（不阻断）: %s", exc)

    tick_last_raw = None
    anchor_last = 0.0
    exec_spread_pct = 0.0
    exec_bid = 0.0
    exec_ask = 0.0
    ticker_failed = False
    try:
        tick_obj = fetch_ticker(inst_id) or {}
        tick_last_raw = tick_obj.get("last")
        if tick_last_raw:
            anchor_last = float(tick_last_raw)
    except Exception as exc:
        ticker_failed = True
        _out_log.warning("[价格锚定] warn 现价获取失败，尝试回退执行盘口 ticker: %s", exc)

    exec_tick_used = False
    if (anchor_last > 0 or ticker_failed or env.simulated is False) and callable(getattr(okx_rest, "ticker", None)):
        try:
            exec_tick = okx_rest.ticker(inst_id, env=env)
            if isinstance(exec_tick, dict):
                exec_last_raw = exec_tick.get("last")
                if exec_last_raw:
                    exec_last = float(exec_last_raw)
                    exec_bid = float(exec_tick.get("bidPx") or 0.0)
                    exec_ask = float(exec_tick.get("askPx") or 0.0)
                    if exec_last > 0:
                        exec_tick_used = True
                        if exec_bid > 0 and exec_ask >= exec_bid:
                            exec_spread_pct = (exec_ask - exec_bid) / exec_last
                        max_drift = trading_parameter("ASTRA_MAX_VENUE_PRICE_DRIFT_PCT")
                        max_spread = trading_parameter("ASTRA_MAX_VENUE_SPREAD_PCT")
                        venue_label = "模拟盘" if env.simulated is True else "实盘"
                        if anchor_last > 0:
                            drift = abs(exec_last - anchor_last) / anchor_last
                            if max_drift > 0 and drift > max_drift:
                                rej = f"{venue_label}现价({exec_last:g})与主网基准({anchor_last:g})偏离{drift*100:.2f}% > {max_drift*100:.2f}%，拒绝在失真盘口下单"
                                _out_log.warning("[Demo/Venue Drift] 拒单 %s: %s", inst_id, rej)
                                release_signal_reservation(reservation, f"{venue_label}行情偏离拒绝")
                                return False, f"{venue_label}行情偏离拒绝: {rej}"
                        if max_spread > 0 and exec_spread_pct > max_spread:
                            rej = f"{venue_label}盘口点差({exec_spread_pct*100:.2f}%) > {max_spread*100:.2f}%，流动性过差拒绝下单"
                            _out_log.warning("[Demo/Venue Drift] 拒单 %s: %s", inst_id, rej)
                            release_signal_reservation(reservation, "盘口点差过大拒绝")
                            return False, f"盘口点差过大拒绝: {rej}"
                        anchor_last = exec_last
                        tick_last_raw = exec_last_raw
        except Exception as exc:
            _out_log.warning("[价格锚定] warn 执行盘口 ticker 获取失败，退回主网锚定: %s", exc)

    if range_plan:
        if not exec_tick_used:
            release_signal_reservation(reservation, "震荡入场缺少模拟盘口")
            return False, "震荡限价单缺少模拟盘报价"
        if (side == "buy" and not (0 < exec_bid <= exec_ask and anchor_last > range_plan["anchor"] and price < exec_ask)
                or side == "sell" and not (0 < exec_bid <= exec_ask and anchor_last < range_plan["anchor"] and price > exec_bid)):
            release_signal_reservation(reservation, "震荡入场价格边界失效")
            return False, "震荡限价单已穿过失效位置或可能立即吃单"
    if is_v2_range:
        if not exec_tick_used or not 0 < exec_bid <= exec_ask:
            release_signal_reservation(reservation, "震荡入场缺少执行盘口")
            return False, "range_execution_quote_unavailable"
        if not range_setup_fresh(range_setup, int(time.time() * 1000)):
            release_signal_reservation(reservation, "震荡确认已过期")
            return False, "range_confirmation_expired"
    if (initial_tp_plan is not None and env.simulated and anchor_last > 0 and price > 0
            and abs(anchor_last - price) / price > 0.05):
        release_signal_reservation(reservation, "模拟盘与结构位行情偏差过大")
        return False, "模拟盘与结构位行情偏差超过 5%，初始止盈不可用"

    _ai_conf = _ctx_num("confidence")
    _ctx_min_rr = _ctx_num("min_rr_floor")
    if _ctx_min_rr <= 0 and ctx.get("schema_version") in {"candidate_portfolio_v3", "quant_pure"}:
        _ctx_min_rr = 1.6
    _min_rr_runtime = float(trading_parameter("ASTRA_MIN_RISK_REWARD") or 1.4)
    if _ctx_min_rr > 0:
        _min_rr_runtime = min(_min_rr_runtime, _ctx_min_rr)
    # P0-8: match order_risk.validate_quote_geometry_and_rr (only >=82% may dip below runtime min R:R, floor 1.35R).
    _min_rr_floor_override = 1.35 if _ai_conf >= 82.0 else max(1.35, _min_rr_runtime)

    b_ok, brackets_or_err = resolve_execution_brackets(
        inst_id=inst_id, side=side, pos_side=pos_side, price=price, tp_px=tp_px, sl_px=sl_px,
        anchor_last=anchor_last, tick_last_raw=tick_last_raw, exec_tick_used=exec_tick_used,
        exec_bid=exec_bid, exec_ask=exec_ask, exec_spread_pct=exec_spread_pct,
        target_venue=target_venue, env=env, ctx=ctx, venue_ctx=venue_ctx,
        range_plan=range_plan, is_v2_range=is_v2_range, initial_tp_plan=initial_tp_plan,
        min_rr_tp=_min_rr_floor_override,
        reservation=reservation, release_signal_reservation=release_signal_reservation,
    )
    if not b_ok or not isinstance(brackets_or_err, dict):
        return False, str(brackets_or_err)

    effective_px = brackets_or_err["effective_px"]
    effective_tp = brackets_or_err["effective_tp"]
    effective_sl = brackets_or_err["effective_sl"]
    ord_type = brackets_or_err["ord_type"]
    entry_px = brackets_or_err["entry_px"]

    def _run_entry_gate(action_type: str) -> Tuple[bool, str]:
        gate_ok, gate_why = _shared_venue_entry_gate(
            venue=target_venue,
            asset=canonical_base(inst_id),
            action=action_type,
            margin_unclamped=_ctx_num("margin_usdt"),
            leverage=_ctx_num("leverage"),
            confidence=_ctx_num("confidence"),
            current_environment=current_environment,
        )
        if not gate_ok:
            _out_log.warning("[入场闸门] 拒单 %s (%s): %s", inst_id, target_venue.upper(), gate_why)
            if reservation is not None:
                release_signal_reservation(reservation, "入场闸门拒绝")
            return False, f"入场闸门拒绝: {gate_why}"
        return True, ""

    _default_rr_geom = 1.35 if _ai_conf >= 82.0 else 0.0
    _eff_rr_geom = 1.35 if _ai_conf >= 82.0 else (_ctx_min_rr if _ctx_min_rr > 0 else _default_rr_geom)
    g_ok, gate_or_err = validate_pre_submission_gates(
        inst_id=inst_id, side=side, pos_side=pos_side, size=size,
        effective_px=effective_px, effective_tp=effective_tp, effective_sl=effective_sl,
        ord_type=ord_type, entry_px=entry_px, anchor_last=anchor_last,
        exec_tick_used=exec_tick_used, exec_bid=exec_bid, exec_ask=exec_ask,
        exec_spread_pct=exec_spread_pct,
        cross_pct=trading_parameter("ASTRA_MAX_PRICE_CROSS_PCT"),
        far_pct=trading_parameter("ASTRA_MAX_PRICE_FAR_PCT"),
        venue_ctx=venue_ctx, ctx=ctx, env=env, is_v2_range=is_v2_range,
        range_setup=range_setup, stop_cooldown_file=stop_cooldown_file,
        max_leverage=float(MAX_LEVERAGE or 20.0), okx_rest=okx_rest,
        quantize_size=quantize_size,
        ai_conf=_ai_conf,
        min_rr_geom=_eff_rr_geom,
        reservation=reservation,
        release_signal_reservation=release_signal_reservation, gate_checker=_run_entry_gate,
    )
    if not g_ok or not isinstance(gate_or_err, dict):
        return False, str(gate_or_err)

    if trial_account:
        from astra_backend.execution.demo_trial import capped_size

        trial_px = entry_px if entry_px is not None else effective_px
        final_size = capped_size(ctx, min(size, gate_or_err["size"]), trial_px, effective_sl)
        if (final_size <= 0 or target_venue != env.venue or not exec_tick_used
                or current_environment().identity != trial_account):
            release_signal_reservation(reservation, "trial_execution_guard")
            return False, "trial_execution_guard"
        gate_or_err["size"] = final_size

    cl_ord_id: Optional[str] = None
    trace_store = None
    if isinstance(venue_ctx, dict):
        try:
            cl_ord_id, trace_store = open_order_intent_trace(
                venue_ctx=venue_ctx, env=env, target_venue=target_venue,
                inst_id=inst_id, side=side, pos_side=pos_side, ord_type=ord_type,
                effective_px=effective_px, size=gate_or_err["size"],
            )
        except TrialBlocked as exc:
            if str(exc) != "trial_duplicate":
                release_signal_reservation(reservation, str(exc))
            return False, str(exc)
        if trace_store is None:
            # A retry may share an existing reservation. Leave it for verified reconciliation.
            return False, "订单意图写入失败，未提交开仓请求"
        venue_ctx["observed_order_type"] = ord_type

    sub_ok, rows_or_err = submit_order_with_recovery(
        inst_id=inst_id, side=side, pos_side=pos_side, size=gate_or_err["size"],
        ord_type=ord_type, entry_px=entry_px, effective_tp=effective_tp, effective_sl=effective_sl,
        cl_ord_id=cl_ord_id, trace_store=trace_store, venue_ctx=venue_ctx,
        reservation=reservation, okx_rest=okx_rest,
        release_signal_reservation=release_signal_reservation,
    )
    if not sub_ok or not isinstance(rows_or_err, list):
        return False, str(rows_or_err)

    return finalize_accepted_order(
        rows=rows_or_err, inst_id=inst_id, side=side, pos_side=pos_side,
        ord_type=ord_type, target_venue=target_venue,
        effective_tp=effective_tp, effective_sl=effective_sl,
        want_lever=gate_or_err["want_lever"], watch=gate_or_err["watch"],
        scenario_exit=gate_or_err["scenario_exit"], entry_plan=gate_or_err["entry_plan"],
        venue_ctx=venue_ctx, env=env, cl_ord_id=cl_ord_id, trace_store=trace_store,
        reservation=reservation, okx_rest=okx_rest,
        record_open_intent=record_open_intent,
        confirm_signal_reservation=confirm_signal_reservation,
        release_signal_reservation=release_signal_reservation,
        confirm_filled_protection=confirm_filled_protection,
    )
