"""Replay signal conversion, per-bar package assembly, and post-close re-evaluation."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
from typing import Any, Callable, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.loader import (
    BAR_MS,
    _derive_short_term_regime,
    _enrich_positions_for_v2,
    _list_open_orders,
    _ms,
    _sf,
    _spec_values,
)
from scripts.factors.dual_engine import compute_4h_features
from scripts.factors.range_repricing import (
    CONFIRMATION_WINDOW,
    RANGE_WINDOW,
    build_range_setup,
    closed_range_bars,
)
from scripts.order_risk import validate_quote_geometry
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk


def price_breakout_maker(order: dict, package: dict, specs: dict) -> dict:
    """Rest S4 at the simulated same-side quote when its reference is the last trade."""
    if order.get("order_type") != "post_only":
        return order
    if order.get("playbook") != "S4_DONCHIAN_BREAKOUT" and not order.get("suite_maker_only"):
        return order
    symbol = order.get("symbol") or ""
    spec = specs.get(canonical_base(symbol)) or specs.get(symbol) or {}
    try:
        last, bid, ask, limit, tick = (
            Decimal(str(x)) for x in (
                package.get("price"), package.get("bidPx"), package.get("askPx"),
                order.get("price"), spec.get("tickSz") or spec.get("tick_size") or "0.00000001",
            )
        )
        if not (0 < bid < last < ask and last == limit and tick > 0):
            return order
        buy = order.get("action") == "BUY_LONG"
        if not buy and order.get("action") != "SELL_SHORT":
            return order
        units = ((bid if buy else ask) / tick).to_integral_value(
            rounding=ROUND_FLOOR if buy else ROUND_CEILING
        )
        quote = units * tick
        stop = Decimal(str(order.get("stop_loss_price")))
        if quote <= 0 or (quote <= stop if buy else quote >= stop):
            return order
        return {**order, "price": str(quote)}
    except InvalidOperation:
        return order


def build_management_signals(
    *, plan: dict, packages: list, live: dict, timestamp_ms: int, stops: dict,
    prot_legs: list, counts: Counter, mgmt_actions: dict, risk_values: Optional[dict] = None,
) -> list[dict[str, Any]]:
    """Apply portfolio exit guards before dispatching sandbox management actions."""
    from scripts.risk_constants import DEFAULTS

    signals: list[dict[str, Any]] = []
    limits = {**DEFAULTS, **(risk_values or {})}
    exit_limits = {
        "min_hold_minutes": _sf(limits["ASTRA_AI_CLOSE_MIN_HOLD_MINUTES"], DEFAULTS["ASTRA_AI_CLOSE_MIN_HOLD_MINUTES"]),
        "min_profit_r": _sf(limits["ASTRA_AI_CLOSE_MIN_PROFIT_R"], DEFAULTS["ASTRA_AI_CLOSE_MIN_PROFIT_R"]),
        "emergency_conf": _sf(limits["ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE"], DEFAULTS["ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE"]),
    } if risk_values is not None else {}
    for pend_item in plan.get("pending_orders_management") or []:
        if not isinstance(pend_item, dict):
            continue
        if str(pend_item.get("action") or "").upper() != "CANCEL":
            continue
        ord_id = str(pend_item.get("ordId") or pend_item.get("order_id") or "")
        inst_id = str(pend_item.get("instId") or "")
        if ord_id and inst_id:
            counts["CANCEL_ORDER"] += 1
            signals.append({"action": "CANCEL_ORDER", "symbol": inst_id, "order_id": ord_id})

    from astra_backend.execution.exit_kernel import validate_ai_pm_instruction

    tp_map = {
        (leg["base"], leg["pos_side"]): float(leg["tp_trigger_px"])
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("tp_trigger_px")
    }
    pkg_px_map = {
        str(p.get("instId") or ""): _sf(p.get("price"), 0.0)
        for p in packages
        if isinstance(p, dict) and p.get("instId")
    }
    for pm_item in plan.get("position_management") or []:
        if not isinstance(pm_item, dict):
            continue
        inst_id = str(pm_item.get("instId") or "")
        base = canonical_base(inst_id)
        pos = live.get(base)
        if not pos:
            continue
        pm_act = str(pm_item.get("action") or "HOLD").upper()
        mgmt_actions[inst_id] = pm_act
        if pm_act == "HOLD":
            continue
        pos_side = str(pos.get("side") or pos.get("posSide") or "long").lower()
        is_long_pos = pos_side == "long"
        raw_conf = pm_item.get("confidence")
        eff_conf = _sf(raw_conf, 90.0 if pm_item.get("invalidation_triggered") else 85.0) if raw_conf is not None else (
            92.0 if pm_item.get("invalidation_triggered") else 85.0
        )
        opened_ms = int(pos.get("opened_ts_ms") or timestamp_ms)
        held_min = max(0.0, (timestamp_ms - opened_ms) / 60_000.0) if timestamp_ms > 0 else None
        cur_mark_px = float(pos.get("mark_price") or pkg_px_map.get(inst_id) or pos.get("entry_price") or 0.0)
        guard = validate_ai_pm_instruction(
            action=pm_act,
            confidence=eff_conf,
            is_long=is_long_pos,
            entry_px=float(pos.get("entry_price") or 0.0),
            cur_px=cur_mark_px,
            initial_stop_px=float(pos.get("initial_sl_px") or 0.0),
            current_sl_px=float(stops.get((base, pos_side)) or pos.get("initial_sl_px") or 0.0),
            current_tp_px=float(tp_map.get((base, pos_side)) or 0.0),
            held_minutes=held_min,
            reduced_count=int(pos.get("reduced_count") or 0),
            invalidation_triggered=bool(pm_item.get("invalidation_triggered")),
            suggested_sl=pm_item.get("suggested_sl_price"),
            suggested_tp=pm_item.get("suggested_tp2_price"),
            **exit_limits,
        )
        if not guard.allowed:
            counts["pm_blocked"] = int(counts.get("pm_blocked") or 0) + 1
            continue
        counts[pm_act] += 1
        if pm_act == "CLOSE_MARKET":
            signals.append({
                "action": "CLOSE_MARKET",
                "symbol": inst_id,
                "pos_side": pos_side,
                "reversal_watch": bool(pm_item.get("reversal_watch")),
                "invalidation_triggered": bool(pm_item.get("invalidation_triggered")),
                "reason": str(pm_item.get("reason") or ""),
                "exit_reason": "AI_CLOSE_MARKET",
            })
        elif pm_act == "REDUCE_PARTIAL":
            signals.append({
                "action": "REDUCE_PARTIAL",
                "symbol": inst_id,
                "pos_side": pos_side,
                "reduce_pct": float(pm_item.get("reduce_pct") or 0.50),
                "exit_reason": "AI_REDUCE_PARTIAL",
            })
        elif pm_act in {"UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP"}:
            signals.append({
                "action": pm_act,
                "symbol": inst_id,
                "pos_side": pos_side,
                "stop_loss_price": guard.effective_sl,
                "take_profit_price": guard.effective_tp,
                "tp1_px": pm_item.get("suggested_tp1_price"),
                "tighten_only": pm_act in {"UPDATE_SL", "UPDATE_SL_TP"},
            })
    return signals


def build_orders_from_v2_plan(
    *,
    plan: dict[str, Any],
    packages: list[dict[str, Any]],
    adapter: Any,
    live: dict[str, dict],
    owned: dict[str, dict],
    risk: dict[str, Any],
    risk_ratio: float,
    cadence_ms: int,
    timestamp_ms: int,
    instrument_specs: Optional[dict[str, dict]] = None,
    decisions_counter: Optional[Counter] = None,
    trace_entry: Optional[dict[str, Any]] = None,
    only_symbols: Optional[set[str]] = None,
    allow_management: bool = True,
) -> list[dict[str, Any]]:
    """Convert normalized PortfolioPlanV2 into replay/shadow adapter signals with risk & correlation checks."""
    counts = decisions_counter if decisions_counter is not None else Counter()
    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("sl_trigger_px")
    }
    mgmt_actions: dict[str, str] = {}
    entry_actions: dict[str, str] = {}
    signals = build_management_signals(
        plan=plan, packages=packages, live=live, timestamp_ms=timestamp_ms, stops=stops,
        prot_legs=prot_legs, counts=counts, mgmt_actions=mgmt_actions,
    ) if allow_management else []
    cancelled_order_ids = {o["order_id"] for o in signals if o["action"] == "CANCEL_ORDER"}
    closing_bases = {canonical_base(o["symbol"]) for o in signals if o["action"] == "CLOSE_MARKET"}

    active_open_orders = [
        o for o in _list_open_orders(adapter)
        if str(o.get("order_id") or "") not in cancelled_order_ids
    ]
    pending_order_bases = {canonical_base(o.get("base") or o.get("symbol") or "") for o in active_open_orders}
    open_risk = estimate_portfolio_open_risk_r(
        all_factors=[
            {"instId": pos["instId"], "ctVal": pos["ct_val"],
             "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                          "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
            for base, pos in live.items() if base not in closing_bases
        ],
        trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=risk_ratio,
        max_risk_per_trade_usdt=risk["risk_usdt"],
    )
    one_r = adapter.equity * risk_ratio
    if risk["risk_usdt"] > 0:
        one_r = min(one_r, risk["risk_usdt"])

    pkg_by_inst = {p["instId"]: p for p in packages}
    corr_cap_r = float(risk.get("max_correlated_r") or 2.0)
    correlated_r_by_side = {"long": 0.0, "short": 0.0}
    for base, pos in live.items():
        if base in closing_bases:
            continue
        p_side = str(pos.get("side") or "long").lower()
        entry_px = float(pos.get("entry_price") or 0.0)
        sl_px = float(stops.get((base, p_side), pos.get("initial_sl_px")) or 0.0)
        downside = max(0.0, entry_px - sl_px) if p_side == "long" else max(0.0, sl_px - entry_px)
        pos_r = (downside * float(pos.get("amount") or 0.0) * float(pos.get("ct_val") or 1.0) / one_r) if one_r > 0 else 0.0
        pkg = pkg_by_inst.get(pos.get("instId") or "", {})
        beta = abs(_sf((pkg.get("relative_strength") or {}).get("btc_beta"), 1.0))
        correlated_r_by_side[p_side] += pos_r * max(0.5, min(1.5, beta))

    raw_decisions = plan.get("decisions") if isinstance(plan.get("decisions"), dict) else {}
    ranked_packages = sorted(
        packages,
        key=lambda p: (
            int((raw_decisions.get(p["instId"]) or {}).get("portfolio_rank") or 99),
            -_sf((raw_decisions.get(p["instId"]) or {}).get("calibrated_confidence")
                 or (raw_decisions.get(p["instId"]) or {}).get("confidence"), 0.0),
        ),
    )
    new_orders: list[dict[str, Any]] = []
    for p in ranked_packages:
        symbol = str(p.get("instId") or p.get("symbol") or "")
        base = str(p.get("name") or canonical_base(symbol))
        if not symbol or (only_symbols is not None and symbol not in only_symbols):
            continue
        d = raw_decisions.get(symbol) or {}
        action = d.get("action") if isinstance(d, dict) else None
        action_norm = action if action in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
        entry_actions[symbol] = action_norm
        counts[action_norm] += 1
        if action_norm not in {"BUY_LONG", "SELL_SHORT"}:
            continue
        if (base in live and base not in closing_bases) or base in pending_order_bases:
            continue
        try:
            entry, stop, target = (float(d[key]) for key in ("entry_price", "stop_loss_price", "take_profit_price"))
        except (KeyError, ValueError, TypeError):
            counts["invalid_outputs"] += 1
            continue

        style = str(d.get("execution_style") or "market_ioc").strip().lower()
        order_type = "post_only" if style == "post_only_maker" else ("limit" if style == "pullback_limit" else "market")
        price = p["price"]
        if order_type == "market":
            exec_px = price
            if entry > 0:
                ratio = price / entry
                stop, target = stop * ratio, target * ratio
        else:
            exec_px = entry
            if exec_px <= 0:
                counts["invalid_outputs"] += 1
                continue

        ok, _, _ = validate_quote_geometry(action_norm, exec_px, target, stop)
        if not ok:
            counts["risk_rejected"] += 1
            continue

        side = "long" if action_norm == "BUY_LONG" else "short"
        same_side_live = sum(pos["side"] == side for b, pos in live.items() if b not in closing_bases)
        same_side_new = sum(o["pos_side"] == side for o in new_orders)
        live_after_close = len([b for b in live if b not in closing_bases])
        remaining_r = risk["max_portfolio_open_r"] - open_risk
        if (live_after_close + len(new_orders) >= risk["max_positions"]
                or (same_side_live + same_side_new) >= risk["max_direction"]
                or remaining_r <= 0.15):
            counts["risk_rejected"] += 1
            continue

        risk_floor = 0.15 if d.get("confidence_tier") else 0.25
        risk_weight_r = max(risk_floor, min(1.0, _sf(d.get("risk_weight_r"), 1.0)))
        beta = abs(_sf((p.get("relative_strength") or {}).get("btc_beta"), 1.0))
        candidate_r = min(risk_weight_r * risk["max_initial_entry_r"], remaining_r)
        if correlated_r_by_side[side] + candidate_r * max(0.5, min(1.5, beta)) > corr_cap_r + 1e-6:
            counts["risk_rejected"] += 1
            counts["correlated_r_rejected"] += 1
            continue

        free_margin = adapter.equity - sum(
            pos["margin_locked"] for b, pos in live.items() if b not in closing_bases
        )
        free_margin -= sum(
            o["contracts"] * o.get("ct_val", 1.0) * o["price"] / max(1.0, float(o.get("leverage") or risk["leverage"]))
            for o in new_orders
        )
        spec_dict = (instrument_specs or {}).get(base)
        ct_val, step_sz, min_sz = _spec_values(spec_dict)
        order_lev = max(1.0, min(float(risk["leverage"]), _sf(d.get("leverage"), float(risk["leverage"]))))
        sizing, risk_usdt, _ = size_for_stop_risk(
            equity_usdt=adapter.equity, entry_px=exec_px, stop_px=stop, ct_val=ct_val,
            leverage=order_lev, step_sz=step_sz, min_sz=min_sz,
            max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
            risk_per_trade_ratio=risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
            risk_scale=candidate_r,
        ) if free_margin > 0 else (0, 0, 0)
        if sizing <= 0 or one_r <= 0:
            counts["risk_rejected"] += 1
            continue

        open_risk += risk_usdt / one_r
        correlated_r_by_side[side] += (risk_usdt / one_r) * max(0.5, min(1.5, beta))
        atr = float(d.get("atr_4h") or (p.get("features_4h") or {}).get("atr_4h") or p.get("atr") or p.get("atr_1h") or 0)
        trail_mult = float(d.get("trail_atr_mult") or 3)
        distance = atr * trail_mult
        owned[base] = {
            "watermark": exec_px,
            "hwm": exec_px,
            "lwm": exec_px,
            "distance": distance,
            "atr_4h": atr,
            "trail_mult": trail_mult,
            "entry_regime": p.get("market_regime"),
        }
        order_sig: dict[str, Any] = {
            "symbol": symbol,
            "action": action_norm,
            "contracts": sizing,
            "price": exec_px,
            "ct_val": ct_val,
            "order_type": order_type,
            "pos_side": side,
            "leverage": order_lev,
            "margin_mode": "cross",
            "atr": atr,
            "stop_loss_price": stop,
            "take_profit_price": target,
            "tp1_px": float(d.get("tp1_px") or 0.0),
            "auto_tp1": False,
            "time_stop_hours": 0,
            "time_decay_stop_r": 0,
            "entry_regime": str(p.get("market_regime") or "UNKNOWN"),
        }
        if order_type in ("limit", "post_only"):
            order_sig["expires_at_ms"] = timestamp_ms + cadence_ms * 2
        new_orders.append(order_sig)

    if trace_entry is not None:
        trace_entry["management_actions"] = mgmt_actions
        trace_entry["actions"] = entry_actions

    return signals + new_orders


def _bb_width_pct(closes: list[float], period: int = 20) -> Optional[float]:
    if len(closes) < period:
        return None
    win = closes[-period:]
    mid = sum(win) / period
    if mid <= 1e-12:
        return None
    var = sum((x - mid) ** 2 for x in win) / period
    return round((4.0 * (var ** 0.5) / mid) * 100.0, 3)


def _wilder_atr_1h(bars_1h: list[list[float]], period: int = 14) -> Optional[float]:
    if len(bars_1h) < period + 1:
        return None
    trs: list[float] = []
    for idx in range(1, len(bars_1h)):
        _, hi, lo, _, _ = bars_1h[idx][0], bars_1h[idx][2], bars_1h[idx][3], bars_1h[idx][4], bars_1h[idx][5]
        prev_c = bars_1h[idx - 1][4]
        trs.append(max(0.0, hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 8) if atr > 0 else None


def _build_replay_squeeze_context(
    *,
    bars_15m_closed: list[Any],
    history_4h_closed: list[Any],
    as_of: int,
    features_4h: dict[str, Any],
) -> tuple[Optional[float], dict[str, Any], dict[str, Any]]:
    """Build strictly causal 1H/4H squeeze & 24H breakout context for replay snapshots."""
    from scripts.factors.opportunity_bundle import aggregate_15m_to_1h

    bars_1h = aggregate_15m_to_1h(bars_15m_closed, as_of_ms=as_of)
    atr_1h = _wilder_atr_1h(bars_1h)
    if atr_1h is None and features_4h.get("atr_4h") is not None:
        atr_1h = round(float(features_4h["atr_4h"]) * 0.5, 8)

    swing_high_24h: Optional[float] = None
    swing_low_24h: Optional[float] = None
    if len(bars_1h) >= 25:
        prior_24 = bars_1h[-25:-1]
        swing_high_24h = round(max(b[2] for b in prior_24), 8)
        swing_low_24h = round(min(b[3] for b in prior_24), 8)
    elif len(history_4h_closed) >= 7:
        prior_4h = history_4h_closed[-7:-1]
        swing_high_24h = round(max(_sf(b[2]) for b in prior_4h), 8)
        swing_low_24h = round(min(_sf(b[3]) for b in prior_4h), 8)

    bb_width_1h: Optional[float] = None
    bb_rank_1h: Optional[float] = None
    if len(bars_1h) >= 21:
        closes_1h = [b[4] for b in bars_1h]
        bb_width_1h = _bb_width_pct(closes_1h, 20)
        bb_hist = [
            w for idx in range(20, len(closes_1h))
            if (w := _bb_width_pct(closes_1h[:idx], 20)) is not None
        ]
        if len(bb_hist) >= 10:
            prev_bb = bb_hist[-1]
            look = bb_hist[max(0, len(bb_hist) - 73):-1]
            if look:
                bb_rank_1h = round(sum(1 for w in look if w <= prev_bb) / len(look), 3)

    bb_rank_4h: Optional[float] = None
    closes_4h = [_sf(b[4]) for b in history_4h_closed if _sf(b[4]) > 0]
    if len(closes_4h) >= 30:
        bb4_hist = [
            w for idx in range(20, len(closes_4h) + 1)
            if (w := _bb_width_pct(closes_4h[:idx], 20)) is not None
        ]
        if len(bb4_hist) >= 10:
            cur_bb4 = bb4_hist[-1]
            look4 = bb4_hist[max(0, len(bb4_hist) - 43):-1]
            if look4:
                bb_rank_4h = round(sum(1 for w in look4 if w <= cur_bb4) / len(look4), 3)

    vol_ratio_1h: Optional[float] = None
    if len(bars_1h) >= 21:
        v_avg = sum(b[5] for b in bars_1h[-21:-1]) / 20.0
        if v_avg > 0:
            vol_ratio_1h = round(bars_1h[-1][5] / v_avg, 3)
    elif bars_1h and len(history_4h_closed) >= 6:
        v4_vals = [_sf(b[5]) for b in history_4h_closed[-6:] if len(b) > 5 and _sf(b[5]) > 0]
        if v4_vals:
            avg_1h_est = (sum(v4_vals) / len(v4_vals)) / 4.0
            if avg_1h_est > 0:
                vol_ratio_1h = round(bars_1h[-1][5] / avg_1h_est, 3)

    if bb_rank_1h is not None:
        bb_squeeze = bb_rank_1h <= 0.35
    elif bb_rank_4h is not None:
        bb_squeeze = bb_rank_4h <= 0.35
    else:
        bb_squeeze = False

    if bb_squeeze:
        vol_regime = "LOW_SQUEEZE"
    elif (vol_ratio_1h is not None and vol_ratio_1h >= 1.5) or _sf(features_4h.get("vol_ratio_4h")) >= 1.5:
        vol_regime = "EXPANDING"
    else:
        vol_regime = "NORMAL"

    bar_summary_1h = [
        {"o": round(b[1], 8), "h": round(b[2], 8), "l": round(b[3], 8), "c": round(b[4], 8), "v": round(b[5], 2)}
        for b in bars_1h[-3:]
    ]
    anchors: dict[str, Any] = {}
    if swing_high_24h is not None and swing_low_24h is not None:
        anchors["swing_high_24h"] = swing_high_24h
        anchors["swing_low_24h"] = swing_low_24h
    if bar_summary_1h:
        anchors["bar_summary_1h"] = bar_summary_1h
    if features_4h.get("ema21_4h") is not None:
        anchors["ema21_4h"] = features_4h["ema21_4h"]

    quant_factors = {
        "volatility_channel": {
            "bb_squeeze": bb_squeeze,
            "volatility_regime": vol_regime,
            "bb_width_1h": bb_width_1h,
            "bb_width_1h_pct_rank_72h": bb_rank_1h,
            "bb_width_4h_pct": features_4h.get("bb_width_4h_pct"),
            "bb_width_4h_pct_rank": bb_rank_4h,
            "donchian_24h_high": swing_high_24h,
            "donchian_24h_low": swing_low_24h,
        },
        "volume_money_flow": {
            "vol_ratio_1h": vol_ratio_1h,
            "vol_ratio_4h": features_4h.get("vol_ratio_4h"),
        },
    }
    return atr_1h, anchors, quant_factors


def build_bar_packages(
    *,
    adapter: Any,
    timestamp: int,
    as_of: int,
    start_day: Any,
    minutes: dict[str, list[Any]],
    four_hours: dict[str, Any],
    oi_data: dict[str, list[dict[str, Any]]],
    is_v2: bool = True,
    is_v3: bool = False,
) -> list[dict[str, Any]]:
    """Assemble closed-bar market packages for Pure-AI replay cycles."""
    _ = is_v2, is_v3
    from scripts.factors.opportunity_bundle import aggregate_15m_to_1h

    row_idx = (timestamp - _ms(start_day)) // BAR_MS
    fn_4h = replay_attr("compute_4h_features", compute_4h_features)
    pkgs: list[dict[str, Any]] = []
    for symbol, (times, history) in four_hours.items():
        close_idx = bisect_right(times, as_of)
        closed_4h = history[max(0, close_idx - 100):close_idx]
        features = fn_4h(closed_4h, exclude_live_bar=False)
        price = float(minutes[symbol][row_idx][4])
        recent_15m = minutes[symbol][max(0, row_idx - 11):row_idx + 1]
        start_idx = max(0, row_idx + 1 - RANGE_WINDOW - CONFIRMATION_WINDOW)
        range_bars = closed_range_bars(minutes[symbol][start_idx:row_idx + 1], as_of_ms=as_of)
        range_setup = build_range_setup(range_bars, as_of_ms=as_of)
        atr_1h, structural_anchors, quant_factors = _build_replay_squeeze_context(
            bars_15m_closed=minutes[symbol][max(0, row_idx - 399):row_idx + 1],
            history_4h_closed=closed_4h,
            as_of=as_of,
            features_4h=features,
        )
        macro_4h, structure_1h, market_regime = _derive_short_term_regime(features, recent_15m, price)
        oi_rows = [r for r in oi_data.get(symbol, ()) if int(r.get("ts_ms") or 0) <= as_of]
        oi_usd = float(oi_rows[-1]["oi_usd"]) if oi_rows else None
        fr = adapter.fetch_funding_rate(symbol) if symbol in minutes else 0.0
        pkgs.append({
            "instId": symbol,
            "price": price,
            "bidPx": round(price * 0.9998, 6),
            "askPx": round(price * 1.0002, 6),
            "features_4h": features,
            "recent_15m": recent_15m,
            "range_setup_15m": range_setup,
            "structural_anchors": structural_anchors or None,
            "quant_factors": quant_factors,
            "precision": 8,
            "name": canonical_base(symbol),
            "atr_4h": features.get("atr_4h"),
            "atr_1h": atr_1h,
            "macro_4h": macro_4h,
            "structure_1h": structure_1h,
            "market_regime": market_regime,
            "bars_1h": aggregate_15m_to_1h(minutes[symbol][max(0, row_idx - 131):row_idx + 1], as_of_ms=as_of),
            "funding_rate_unit": "fraction",
            "fundingRate": fr,
            "funding_rate_available": fr is not None,
            "smart_money": {"oi_usd": oi_usd} if oi_usd is not None else None,
            "data_quality": "valid",
        })
    return pkgs


def evaluate_post_close_reeval(
    *,
    adapter: Any,
    timestamp: int,
    closed_watches: list[dict],
    is_v2: bool = True,
    is_v3: bool = False,
    version: dict[str, Any],
    mode: str,
    entry_policy: str,
    prompt: str,
    risk: dict[str, Any],
    eff_risk_ratio: float,
    effective_risk_values: dict[str, Any],
    specs: dict[str, dict[str, Any]],
    owned: dict[str, dict],
    cadence_ms: int,
    decisions: Counter[str],
    build_packages_fn: Callable[[Any, int, int], list[dict[str, Any]]],
    decide: Callable[..., dict[str, Any]],
    cost_bps_by_symbol: Optional[dict] = None,
    anonymizer: Any = None,
    dry_run_count_only: bool = False,
) -> list[dict[str, Any]]:
    _ = is_v2, is_v3, mode, entry_policy, cost_bps_by_symbol, dry_run_count_only
    if not closed_watches:
        return []
    from astra_backend.brain.portfolio_v2 import PORTFOLIO_V2_SCHEMA_VERSION, validate_and_normalize_portfolio_plan_v2
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot

    as_of = timestamp + BAR_MS
    watched_ids = {str(w.get("instId") or w.get("symbol") or "") for w in closed_watches}
    watched_ids.discard("")
    if not watched_ids:
        return []
    all_pkgs = build_packages_fn(adapter, timestamp, as_of)
    sub_pkgs = [p for p in all_pkgs if p["instId"] in watched_ids]
    if not sub_pkgs:
        return []
    live_now = {p["base"]: p for p in adapter.positions()}
    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("sl_trigger_px")
    }
    enriched = replay_attr("_enrich_positions_for_v2", _enrich_positions_for_v2)(
        live_now, owned, {p["instId"]: p for p in all_pkgs}, stops,
    )

    snap = build_canonical_market_snapshot(
        venue="sandbox",
        environment="replay",
        as_of_ms=as_of,
        packages=sub_pkgs,
        active_positions=enriched,
        pending_orders=_list_open_orders(adapter),
        usdt_available=adapter.equity,
        strategy_version_id=version.get("id"),
        trigger_type="stage5_post_close_reeval",
    )
    payload_obj = {
        "stage": "stage5_post_close_reeval",
        "watched_closes": closed_watches,
        "canonical_snapshot": snap,
        "risk_budget": risk,
    }
    if anonymizer is not None:
        user_payload, inst_ids_for_schema = anonymizer.anonymize_v2_payload(payload_obj, as_of_ms=as_of)
    else:
        user_payload = json.dumps(payload_obj, ensure_ascii=False)
        inst_ids_for_schema = [str(p["instId"]) for p in sub_pkgs if p.get("instId")]
    raw_resp = decide(prompt, user_payload, schema_ver=PORTFOLIO_V2_SCHEMA_VERSION, inst_ids=inst_ids_for_schema)
    if anonymizer is not None and raw_resp:
        raw_resp = anonymizer.de_anonymize_v2_response(raw_resp)
    if not raw_resp:
        return []
    min_lev = max(1, int(risk.get("min_leverage") or 1))
    max_lev = max(min_lev, int(risk["leverage"]))
    norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
        raw_resp,
        packages=sub_pkgs,
        active_inst_ids={str(p.get("instId") or "") for p in live_now.values()},
        usdt_available=adapter.equity,
        min_leverage=min_lev,
        max_leverage=max_lev,
        strict_v2=False,
        risk_values=effective_risk_values,
    )
    decisions["stage5_reeval_runs"] += 1
    return replay_attr("build_orders_from_v2_plan", build_orders_from_v2_plan)(
        plan=norm_plan,
        packages=sub_pkgs,
        adapter=adapter,
        live=live_now,
        owned=owned,
        risk=risk,
        risk_ratio=eff_risk_ratio,
        cadence_ms=cadence_ms,
        timestamp_ms=timestamp,
        instrument_specs=specs,
        decisions_counter=decisions,
        only_symbols=watched_ids,
        allow_management=False,
    )
