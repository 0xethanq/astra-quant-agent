"""Legacy replay bar packages and order allocation."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
import json
from typing import Any, Callable
from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.loader import BAR_MS, _derive_short_term_regime, _ms, _spec_values
from scripts.factors.dual_engine import compute_4h_features
from scripts.factors.range_repricing import CONFIRMATION_WINDOW, RANGE_WINDOW, build_range_setup, closed_range_bars
from scripts.factors.strategy_rules import evaluate_rule_pool
from scripts.order_risk import validate_quote_geometry_and_rr
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk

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
        if is_v3:
            fr = adapter.observed_funding_rate(symbol)
        else:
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
            "funding_rate_available": fr is not None,
            **({"funding_rate_unit": "fraction", "oiUsd": oi_usd} if is_v3 else {}),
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
