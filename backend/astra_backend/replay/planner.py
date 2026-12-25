"""Replay signal conversion, per-bar package assembly, and post-close re-evaluation."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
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
    RANGE_PLAYBOOK,
    RANGE_WINDOW,
    build_range_setup,
    closed_range_bars,
    range_price_valid,
)
from scripts.factors.strategy_rules import evaluate_rule_pool
from scripts.order_risk import validate_quote_geometry_and_rr
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk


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
    signals: list[dict[str, Any]] = []
    mgmt_actions: dict[str, str] = {}
    entry_actions: dict[str, str] = {}
    cancelled_order_ids: set[str] = set()
    closing_bases: set[str] = set()

    if allow_management:
        for pend_item in plan.get("pending_orders_management") or []:
            if not isinstance(pend_item, dict):
                continue
            if str(pend_item.get("action") or "").upper() != "CANCEL":
                continue
            ord_id = str(pend_item.get("ordId") or pend_item.get("order_id") or "")
            inst_id = str(pend_item.get("instId") or "")
            if ord_id and inst_id:
                cancelled_order_ids.add(ord_id)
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
            )
            if not guard.allowed:
                counts["pm_blocked"] = int(counts.get("pm_blocked") or 0) + 1
                continue
            counts[pm_act] += 1
            if pm_act == "CLOSE_MARKET":
                closing_bases.add(base)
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
            confidence = float(d.get("confidence", 0))
            cal_conf = float(d.get("calibrated_confidence", confidence))
        except (KeyError, ValueError, TypeError):
            counts["invalid_outputs"] += 1
            continue

        style = str(d.get("execution_style") or "market_ioc").strip().lower()
        order_type = "post_only" if style == "post_only_maker" else ("limit" if style == "pullback_limit" else "market")
        price = p["price"]
        range_setup = p.get("range_setup_15m") if d.get("playbook") == RANGE_PLAYBOOK else None
        if range_setup and (base in live or not range_price_valid(range_setup, price, target=target)):
            counts["range_entry_no_longer_valid"] += 1
            continue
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

        ok, _, rr = validate_quote_geometry_and_rr(
            action_norm, exec_px, target, stop,
            confidence=confidence, calibrated_confidence=cal_conf, min_rr_floor=risk["min_rr"],
        )
        if not ok or rr < risk["min_rr"] or (risk["max_rr"] > 0 and rr > risk["max_rr"]):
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
        scen_exit = None
        if range_setup:
            scen_exit = {
                "playbook": "wide_range_repricing",
                "invalidation_price": range_setup.get("invalidation_price") or stop,
            }
        owned[base] = {
            "watermark": exec_px,
            "hwm": exec_px,
            "lwm": exec_px,
            "distance": distance,
            "atr_4h": atr,
            "trail_mult": trail_mult,
            "entry_regime": p.get("market_regime"),
            **({"range_setup_15m": range_setup, "range_target": target, "scenario_exit": scen_exit} if range_setup else {}),
        }
        try:
            from scripts.risk_constants import trading_parameter as _rp_param

            ts_hours = float(risk.get("time_stop_hours") if risk.get("time_stop_hours") is not None else (_rp_param("ASTRA_TIME_STOP_HOURS") or 0.0))
            ts_band = float(_rp_param("ASTRA_TIME_STOP_ATR_BAND") or 0.15)
            ts_decay_r = float(_rp_param("ASTRA_TIME_DECAY_STOP_R") or 0.55)
        except Exception:
            ts_hours, ts_band, ts_decay_r = float(risk.get("time_stop_hours") or 0.0), 0.15, 0.55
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
            "auto_tp1": not bool(range_setup),
            "time_stop_hours": ts_hours,
            "time_stop_band": ts_band,
            "time_decay_stop_r": ts_decay_r,
            "entry_regime": str(p.get("market_regime") or "UNKNOWN"),
        }
        if order_type in ("limit", "post_only"):
            order_sig["expires_at_ms"] = timestamp_ms + cadence_ms * 2
        if range_setup:
            order_sig["expires_at_ms"] = range_setup["confirmed_ms"] + CONFIRMATION_WINDOW * BAR_MS
        new_orders.append(order_sig)

    if trace_entry is not None:
        trace_entry["management_actions"] = mgmt_actions
        trace_entry["actions"] = entry_actions

    return signals + new_orders


def build_bar_packages(
    *,
    adapter: Any,
    timestamp: int,
    as_of: int,
    start_day: Any,
    minutes: dict[str, list[Any]],
    four_hours: dict[str, Any],
    oi_data: dict[str, list[dict[str, Any]]],
    is_v2: bool,
    is_v3: bool,
) -> list[dict[str, Any]]:
    row_idx = (timestamp - _ms(start_day)) // BAR_MS
    fn_4h = replay_attr("compute_4h_features", compute_4h_features)
    pkgs = []
    for symbol, (times, history) in four_hours.items():
        close_idx = bisect_right(times, as_of)
        features = fn_4h(history[max(0, close_idx - 100):close_idx], exclude_live_bar=False)
        price = float(minutes[symbol][row_idx][4])
        recent_15m = minutes[symbol][max(0, row_idx - 11):row_idx + 1]
        range_fields: dict[str, Any] = {}
        if is_v2 or is_v3:
            start_idx = max(0, row_idx + 1 - RANGE_WINDOW - CONFIRMATION_WINDOW)
            range_bars = closed_range_bars(minutes[symbol][start_idx:row_idx + 1], as_of_ms=as_of)
            range_fields["range_setup_15m"] = build_range_setup(range_bars, as_of_ms=as_of)
            if is_v3:
                from scripts.factors.opportunity_bundle import aggregate_15m_to_1h

                bars_15m_ext = minutes[symbol][max(0, row_idx + 1 - 128):row_idx + 1]
                range_fields["range_bars_15m"] = range_bars
                range_fields["bars_1h"] = aggregate_15m_to_1h(bars_15m_ext, as_of_ms=as_of)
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
            **range_fields,
            "precision": 8,
            "name": canonical_base(symbol),
            "atr_4h": features.get("atr_4h"),
            "atr_1h": round(float(features["atr_4h"]) * 0.5, 8) if features.get("atr_4h") is not None else None,
            "macro_4h": macro_4h,
            "structure_1h": structure_1h,
            "market_regime": market_regime,
            "fundingRate": fr,
            "funding_rate_available": True,
            "smart_money": {"oi_usd": oi_usd} if oi_usd is not None else None,
            "data_quality": "valid",
        })
    return pkgs


def allocate_legacy_bar_orders(
    *,
    mode: str,
    version: dict[str, Any],
    packages: list[dict[str, Any]],
    adapter: Any,
    live: dict[str, dict],
    owned: dict[str, dict],
    minutes: dict[str, list[Any]],
    row_idx: int,
    as_of: int,
    entry_policy: str,
    prompt: str,
    risk: dict[str, Any],
    eff_risk_ratio: float,
    specs: dict[str, dict[str, Any]],
    decisions: Counter[str],
    trace_row: dict[str, Any],
    decide: Callable[..., dict[str, Any]],
    decision_trace: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    from astra_backend.brain.veto import build_veto_prompts, merge_veto_results

    fn_eval_pool = replay_attr("evaluate_rule_pool", evaluate_rule_pool)
    candidates: dict[str, Any] = {}
    if mode != "llm":
        signals, triggered, btc = fn_eval_pool(
            packages, version.get("rules"),
            min_net_rr=risk["min_rr"], max_gross_rr=risk["max_rr"],
            entry_policy=entry_policy,
        )
        for signal in signals.values():
            if reason := signal.get("entry_guard_block"):
                decisions["entry_guard_blocked"] += 1
                decisions[f"entry_guard_{reason}"] += 1
        candidates = {row["instId"]: row for row in triggered}
        if mode == "hybrid" and triggered:
            sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p["name"] in live}
            system, user = build_veto_prompts(triggered, signals, packages, set(sides), sides, btc, str(as_of))
            response = decide(system, user)
            candidates = merge_veto_results(signals, response, packages)["decisions"]
    else:
        context = [
            {
                "symbol": p["instId"],
                "price": p["price"],
                "4h": {key: value for key, value in p["features_4h"].items() if key != "trend_guard_4h"},
                "15m": minutes[p["instId"]][max(0, row_idx - 11):row_idx + 1],
            }
            for p in packages
        ]
        user = json.dumps(
            {"as_of": as_of, "equity": adapter.equity, "positions": list(live.values()), "risk_budget": risk, "market": context},
            ensure_ascii=False,
        )
        response = decide(prompt, user)
        candidates = response.get("decisions") or {}
        if not isinstance(candidates, dict):
            decisions["invalid_outputs"] += 1
            decision_trace.append(trace_row)
            return []

    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg["state"] == "live" and leg.get("sl_trigger_px")
    }
    open_risk = estimate_portfolio_open_risk_r(
        all_factors=[
            {"instId": pos["instId"], "ctVal": pos["ct_val"],
             "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                          "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
            for base, pos in live.items()
        ],
        trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=eff_risk_ratio,
        max_risk_per_trade_usdt=risk["risk_usdt"],
    )
    one_r = adapter.equity * eff_risk_ratio
    if risk["risk_usdt"] > 0:
        one_r = min(one_r, risk["risk_usdt"])
    orders: list[dict[str, Any]] = []
    for p in packages:
        base, symbol = p["name"], p["instId"]
        d = candidates.get(symbol) or {}
        action = d.get("action") if isinstance(d, dict) else None
        act_norm = action if action in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
        trace_row["actions"][symbol] = act_norm
        decisions[act_norm] += 1
        if action not in {"BUY_LONG", "SELL_SHORT"} or base in live:
            continue
        try:
            entry, stop, target = (float(d[key]) for key in ("entry_price", "stop_loss_price", "take_profit_price"))
            confidence = float(d.get("confidence", 0))
        except (KeyError, ValueError, TypeError):
            decisions["invalid_outputs"] += 1
            continue
        price = p["price"]
        if entry > 0:
            ratio = price / entry
            stop, target = stop * ratio, target * ratio
        ok, _, rr = validate_quote_geometry_and_rr(
            action, price, target, stop, confidence=confidence, min_rr_floor=risk["min_rr"],
        )
        if not ok or rr < risk["min_rr"] or (risk["max_rr"] > 0 and rr > risk["max_rr"]):
            decisions["risk_rejected"] += 1
            continue
        scale = float(d.get("veto_risk_scale") or 1) if mode == "hybrid" else 1.0
        side = "long" if action == "BUY_LONG" else "short"
        same_side = sum(pos["side"] == side for pos in live.values()) + sum(o["pos_side"] == side for o in orders)
        remaining_r = risk["max_portfolio_open_r"] - open_risk
        if (len(live) + len(orders) >= risk["max_positions"] or same_side >= risk["max_direction"]
                or remaining_r <= 0.15):
            decisions["risk_rejected"] += 1
            continue
        ct_val, step_sz, min_sz = _spec_values(specs.get(base))
        free_margin = adapter.equity - sum(pos["margin_locked"] for pos in live.values())
        free_margin -= sum(o["contracts"] * o.get("ct_val", 1.0) * o["price"] / risk["leverage"] for o in orders)
        sizing, risk_usdt, _ = size_for_stop_risk(
            equity_usdt=adapter.equity, entry_px=price, stop_px=stop, ct_val=ct_val, leverage=risk["leverage"],
            step_sz=step_sz, min_sz=min_sz, max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
            risk_per_trade_ratio=eff_risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
            risk_scale=min(scale * risk["max_initial_entry_r"], remaining_r),
        ) if free_margin > 0 else (0, 0, 0)
        if sizing <= 0:
            decisions["risk_rejected"] += 1
            continue
        open_risk += risk_usdt / one_r
        atr = float(d.get("atr_4h") or (p.get("features_4h") or {}).get("atr_4h") or p.get("atr") or p.get("atr_1h") or 0)
        distance = atr * float(d.get("trail_atr_mult") or 3)
        if distance > 0:
            owned[base] = {"watermark": price, "distance": distance}
        orders.append({
            "symbol": symbol, "action": action, "contracts": sizing, "price": price,
            "ct_val": ct_val, "order_type": "market", "pos_side": side,
            "leverage": risk["leverage"], "margin_mode": "cross",
            "stop_loss_price": stop, "take_profit_price": target,
            "entry_regime": str(p.get("market_regime") or "UNKNOWN"),
        })
    decision_trace.append(trace_row)
    return orders


def evaluate_post_close_reeval(
    *,
    adapter: Any,
    timestamp: int,
    closed_watches: list[dict],
    is_v2: bool,
    is_v3: bool,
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
) -> list[dict[str, Any]]:
    if (not is_v2 and not is_v3) or not closed_watches:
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
    if is_v3:
        from astra_backend.playbook_registry import effective_playbook_policy
        from astra_backend.brain.portfolio_allocator import allocate_portfolio_v3
        from astra_backend.brain.veto import (
            build_v3_veto_prompts,
            extract_v3_custom_instruction,
            parse_v3_veto_response,
        )
        from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

        pb_pol = effective_playbook_policy(version)
        sub_bundle = evaluate_rule_pool_bundle(
            sub_pkgs,
            rules=version.get("rules"),
            min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
            max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
            entry_policy=entry_policy,
            as_of_ms=as_of,
            include_range_repricing=bool(version.get("include_range_repricing")),
            allow_experimental=bool(version.get("allow_experimental_playbooks")),
            open_positions=enriched,
            playbook_policy=pb_pol,
        )
        veto_revs: dict[str, dict[str, Any]] = {}
        if (
            mode == "candidate_portfolio_v3"
            and str(version.get("veto_mode") or "llm").lower() != "deterministic"
            and sub_bundle.candidates
        ):
            v_sys, v_usr = build_v3_veto_prompts(
                sub_bundle.candidates,
                sub_bundle.reevals,
                sub_pkgs,
                {},
                0.0,
                str(as_of),
                custom_instruction=extract_v3_custom_instruction(version),
            )
            raw_v = decide(v_sys, v_usr, schema_ver=mode)
            veto_revs = dict(
                parse_v3_veto_response(
                    raw_v if isinstance(raw_v, dict) else {},
                    sub_bundle.candidates,
                    fail_closed=not bool(raw_v),
                ).get("veto_reviews") or {}
            )
        sub_alloc = allocate_portfolio_v3(
            bundle=sub_bundle,
            packages=sub_pkgs,
            live_positions=enriched,
            pending_orders=_list_open_orders(adapter),
            equity_usdt=adapter.equity,
            free_margin_usdt=getattr(adapter, "free_margin", None),
            risk=risk,
            playbook_policy=pb_pol,
            veto_reviews=veto_revs,
            strategy_mode=mode,
            instrument_specs=specs,
            stops_by_key=stops,
            cadence_ms=cadence_ms,
            timestamp_ms=timestamp,
        )
        decisions["stage5_reeval_runs"] += 1
        return list(sub_alloc.get("orders") or [])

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
    user_payload = json.dumps({
        "stage": "stage5_post_close_reeval",
        "watched_closes": closed_watches,
        "canonical_snapshot": snap,
        "risk_budget": risk,
    }, ensure_ascii=False)
    raw_resp = decide(prompt, user_payload, schema_ver=PORTFOLIO_V2_SCHEMA_VERSION)
    if not raw_resp:
        return []
    norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
        raw_resp,
        packages=sub_pkgs,
        active_inst_ids={str(p.get("instId") or "") for p in live_now.values()},
        usdt_available=adapter.equity,
        min_leverage=2,
        max_leverage=max(2, int(risk["leverage"])),
        min_net_rr=risk["min_rr"],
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
