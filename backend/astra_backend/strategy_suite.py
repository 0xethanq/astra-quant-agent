"""Version-local strategy settings shared by the workbench, exchange and trading paths."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from operator import ge, gt, le, lt

from astra_backend.strategy_models import SuitePolicy


def freeze_suite(spec: dict) -> dict:
    """Freeze local defaults once. Never mutate a previously published version."""
    from astra_backend.playbook_registry import load_playbook_registry
    from astra_backend.strategy_workbench_risk import tighten_confidence_tiers

    policy = SuitePolicy.model_validate(spec.get("suite") or {}).model_dump(exclude_none=True)
    if spec["mode"] in {"candidate_portfolio_v3", "quant_pure"}:
        registry = load_playbook_registry()["playbooks"]
        weights = policy["weights"]
        for key, item in registry.items():
            weights.setdefault(key, item["weight"])
        policy["states"] = {key: policy["states"].get(key, row["state"].lower()) for key, row in registry.items()}
    spec["suite"] = policy
    snapshot = spec.get("risk_snapshot")
    if snapshot:
        tighten_confidence_tiers(snapshot)
        if spec.get("cadence_minutes"):
            snapshot["ASTRA_AI_DECISION_INTERVAL_MINUTES"] = spec["cadence_minutes"]
        for key in spec.get("risk_overrides") or {}:
            spec["risk_overrides"][key] = snapshot[key]
    if spec.get("council_enabled") or spec.get("veto_mode") == "council_veto":
        if not spec.get("council_draft"):
            from astra_backend.strategy_hub.exporter import _sanitized_council_payload

            spec["council_snapshot"] = _sanitized_council_payload()
    if spec.get("prompt_snapshot") and not spec.get("prompt_mode"):
        spec["prompt_mode"] = "pinned"
    return spec


def council_for_version(version: dict | None, local: dict) -> dict:
    """Resolve role credentials locally, with local cost and timeout ceilings."""
    snapshot = (version or {}).get("council_draft") or (version or {}).get("council_snapshot")
    if not snapshot or not (version or {}).get("suite"):
        return local
    config = {**snapshot, "roles": {}}
    for key in ("timeout_seconds", "max_cycle_budget_usd", "max_cycle_tokens"):
        cap = local.get(key)
        if cap and cap > 0:
            config[key] = min(cap, config.get(key) or cap)
    for rid, role in snapshot["roles"].items():
        seat = (local.get("roles") or {}).get(rid) or {}
        config["roles"][rid] = {**role, "model_id": seat.get("model_id") or ""}
    return config


def factor_passes(policy: dict, features: dict, direction: str) -> bool:
    """A missing observation cannot be counted as a matched factor."""
    rules = policy.get("long" if direction == "BUY_LONG" else "short") or []
    if not rules:
        return True
    score = total = 0
    for rule in rules:
        value = rule["value"]
        try:
            lhs = Decimal(str(features.get(rule["feature"])))
            rhs = Decimal(str(features.get(value) if isinstance(value, str) else value))
        except InvalidOperation:
            return False
        if not lhs.is_finite() or not rhs.is_finite():
            return False
        weight = rule["weight"]
        total += weight
        if {">": gt, ">=": ge, "<": lt, "<=": le}[rule["op"]](lhs, rhs):
            score += weight
    return 100 * score >= policy["min_score"] * total


def quote_allowed(policy: dict, entry, bid, ask, is_long: bool) -> bool:
    spread = policy.get("max_spread_bps")
    drift = policy.get("max_drift_bps")
    if not spread and not drift:
        return True
    try:
        price, buy, sell = (Decimal(str(x)) for x in (entry, bid, ask))
        if not all(x.is_finite() for x in (price, buy, sell)) or not (price > 0 and 0 < buy < sell):
            return False
        if spread and (sell - buy) * 20000 > spread * (buy + sell):
            return False
        adverse = sell - price if is_long else price - buy
        return not drift or adverse * 10000 <= price * drift
    except InvalidOperation:
        return False


def within_limit(reference, limit, is_long: bool, bps: int) -> bool:
    """Unbounded market orders cannot guarantee a configured adverse price limit."""
    try:
        ref, px = Decimal(str(reference)), Decimal(str(limit))
        if not ref.is_finite() or not px.is_finite() or min(ref, px) <= 0:
            return False
        return (px - ref if is_long else ref - px) * 10000 <= ref * bps
    except InvalidOperation:
        return False
