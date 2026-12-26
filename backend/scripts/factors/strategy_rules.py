"""Evaluate versioned rule conditions against the same 4H features in trading and replay."""
from __future__ import annotations

import operator

from scripts.factors.dual_engine import _canonical_base, _extract_features_from_package, evaluate_dual_engine_pool
from scripts.factors.initial_take_profit import select_initial_take_profit

OPERATORS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}


def _matches(conditions: list, features: dict) -> bool:
    if not conditions:
        return False
    for condition in conditions:
        left = features.get(condition["feature"])
        operand = condition["value"]
        right = features.get(operand) if isinstance(operand, str) else operand
        if left is None or right is None or not OPERATORS[condition["op"]](left, right):
            return False
    return True


def _evaluate(package: dict, features: dict, rules: dict, *, min_net_rr: float, max_gross_rr: float) -> dict:
    inst_id = package["instId"]
    name = package.get("name") or inst_id
    wait = {"instId": inst_id, "name": name, "triggered": False, "action": "WAIT"}
    long = _matches(rules["long"], features)
    short = _matches(rules["short"], features)
    price = float(package.get("price") or 0)
    atr = float(features.get("atr_4h") or 0)
    if price <= 0 or atr <= 0 or long == short:
        return {**wait, "summary_reason": "Rules did not yield a unique direction with valid market data"}

    precision = int(package.get("precision", 2))
    entry = round(price, precision)
    stop_atr = rules["stop_atr"]
    stop = round(entry + (-1 if long else 1) * stop_atr * atr, precision)
    levels = features.get("tp_resistance_4h" if long else "tp_support_4h") or []
    plan = {"atr_4h": atr, "levels": levels, "min_net_rr": min_net_rr,
            "max_gross_rr": max_gross_rr, "precision": precision}
    target, reason = select_initial_take_profit(entry=entry, stop=stop, is_long=long, plan=plan)
    if target is None:
        return {**wait, "summary_reason": reason}
    adx = features.get("adx_4h")
    vol_ratio = features.get("vol_ratio_4h")
    ema_spread = features.get("ema_spread_4h_pct")
    conf = 78.0
    if isinstance(adx, (int, float)) and adx >= 22.0:
        conf += 4.0
    if isinstance(vol_ratio, (int, float)) and vol_ratio >= 1.2:
        conf += 3.0
    if isinstance(ema_spread, (int, float)) and ((long and ema_spread > 0) or ((not long) and ema_spread < 0)):
        conf += 2.0
    if not any(isinstance(v, (int, float)) for v in (adx, vol_ratio, ema_spread)):
        conf = 82.0
    return {
        **wait, "triggered": True, "action": "BUY_LONG" if long else "SELL_SHORT",
        "setup_type": "CUSTOM_4H_RULES", "confidence": min(90.0, conf), "entry_price": entry,
        "stop_loss_price": stop, "take_profit_price": target["price"], "initial_tp_plan": plan,
        "initial_tp": target, "sl_atr_mult": stop_atr, "trail_atr_mult": rules["trail_atr"],
        "atr_4h": atr, "summary_reason": "Matched versioned 4H entry rules",
        "factor_evidence": ", ".join(f"{c['feature']} {c['op']} {c['value']}" for c in rules["long" if long else "short"]),
        "metrics": features,
    }


def evaluate_rule_pool(packages, rules=None, *, min_net_rr: float, max_gross_rr: float, entry_policy: str = "original"):
    if rules is None:
        return evaluate_dual_engine_pool(
            packages, min_net_rr=min_net_rr, max_gross_rr=max_gross_rr, entry_policy=entry_policy,
        )

    features = {package["instId"]: _extract_features_from_package(package) for package in packages}
    btc = next((features[p["instId"]]["ret_14d_pct"] for p in packages
                if _canonical_base(p.get("name") or p["instId"]) == "BTC"), None)
    signals = {
        p["instId"]: _evaluate(p, {**features[p["instId"]], "btc_ret_14d_pct": btc}, rules,
                                 min_net_rr=min_net_rr, max_gross_rr=max_gross_rr)
        for p in packages
    }
    return signals, [signal for signal in signals.values() if signal["triggered"]], btc


def evaluate_rule_pool_bundle(
    packages,
    rules=None,
    *,
    min_net_rr: float,
    max_gross_rr: float,
    entry_policy: str = "original",
    as_of_ms: int | None = None,
    round_trip_cost_bps: float = 14.0,
    include_range_repricing: bool = False,
    allow_experimental: bool = False,
    open_positions: list | None = None,
    playbook_policy: dict | None = None,
    cost_bps_by_symbol: dict | None = None,
):
    """Build multi-timeframe OpportunityBundle + PositionReevalObjects atop evaluate_rule_pool."""
    from scripts.factors.opportunity_bundle import build_opportunity_bundle

    return build_opportunity_bundle(
        packages,
        rules=rules,
        min_net_rr=min_net_rr,
        max_gross_rr=max_gross_rr,
        entry_policy=entry_policy,
        as_of_ms=as_of_ms,
        round_trip_cost_bps=round_trip_cost_bps,
        include_range_repricing=include_range_repricing,
        allow_experimental=allow_experimental,
        open_positions=open_positions,
        playbook_policy=playbook_policy,
        cost_bps_by_symbol=cost_bps_by_symbol,
    )
