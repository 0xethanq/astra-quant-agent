"""Shared confidence policy for order sizing, previews and holding time."""

from __future__ import annotations

import math
from typing import Any, Mapping

from scripts import risk_constants as rc
from astra_backend.math_utils import safe_float

TIME_MULTIPLIERS = {"low": 0.85, "mid": 1.0, "high": 1.50}
CHOP_TIME_MULTIPLIER = 0.75
CHOP_REGIMES = {"CHOP", "CHOP_RANGE", "CHOP_MEAN_REVERSION"}


def thresholds_valid(values: Mapping[str, Any]) -> bool:
    return (0 <= float(values["ASTRA_MIN_ENTRY_CONFIDENCE"])
            < float(values["ASTRA_MID_CONF_THRESHOLD"])
            < float(values["ASTRA_HIGH_CONF_THRESHOLD"]) <= 100)


def confidence_tier_plan(
    values: Mapping[str, Any] | None = None, *, instrument_cap: float = 0,
) -> list[dict[str, Any]]:
    settings = {
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": rc.trading_parameter("ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"),
        "ASTRA_MIN_ENTRY_CONFIDENCE": rc.trading_parameter("ASTRA_MIN_ENTRY_CONFIDENCE"),
        "ASTRA_MID_CONF_THRESHOLD": rc.trading_parameter("ASTRA_MID_CONF_THRESHOLD"),
        "ASTRA_HIGH_CONF_THRESHOLD": rc.trading_parameter("ASTRA_HIGH_CONF_THRESHOLD"),
        "ASTRA_MIN_LEVERAGE": rc.trading_parameter("ASTRA_MIN_LEVERAGE"),
        "ASTRA_MAX_LEVERAGE": rc.trading_parameter("ASTRA_MAX_LEVERAGE"),
        "ASTRA_LOW_CONF_RISK_SCALE": rc.trading_parameter("ASTRA_LOW_CONF_RISK_SCALE"),
        "ASTRA_TIME_STOP_HOURS": rc.trading_parameter("ASTRA_TIME_STOP_HOURS"),
        **(values or {}),
    }
    if not settings["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"] or not thresholds_valid(settings):
        return []
    c_min = float(settings["ASTRA_MIN_ENTRY_CONFIDENCE"])
    c_mid = float(settings["ASTRA_MID_CONF_THRESHOLD"])
    c_high = float(settings["ASTRA_HIGH_CONF_THRESHOLD"])
    minimum = max(1, float(settings["ASTRA_MIN_LEVERAGE"]))
    maximum = max(1, float(settings["ASTRA_MAX_LEVERAGE"]))
    minimum = min(minimum, maximum)
    span = maximum - minimum
    # The venue adapters submit whole-number leverage; round caps down.
    cap = math.floor(min(maximum, instrument_cap) if instrument_cap >= 1 else maximum)
    effective_minimum = min(cap, math.ceil(minimum))

    def level(fraction: float) -> float:
        rounded = math.floor(minimum + fraction * span + 0.5)
        return min(cap, max(effective_minimum, rounded))

    risk = min(0.80, max(0.15, float(settings["ASTRA_LOW_CONF_RISK_SCALE"])))
    hours = max(0.0, float(settings["ASTRA_TIME_STOP_HOURS"]))
    return [
        {
            "tier": tier,
            "confidence_range": [lower, upper],
            "leverage_range": list(leverage),
            "risk_scale_r": weight,
            "max_hold_hours": round(hours * TIME_MULTIPLIERS[tier], 4),
            "chop_hold_hours": round(hours * TIME_MULTIPLIERS[tier] * CHOP_TIME_MULTIPLIER, 4),
            "time_stop_mult": TIME_MULTIPLIERS[tier],
            "execution_bias": execution,
        }
        for tier, lower, upper, leverage, weight, execution in (
            ("low", c_min, c_mid, (effective_minimum, level(0.25)), risk, "pullback_limit"),
            ("mid", c_mid, c_high, (level(0.50), level(0.50)), (risk + 1.0) / 2, "pullback_limit"),
            ("high", c_high, 100.0, (level(0.75), cap), 1.0, "smart"),
        )
    ]


def apply_confidence_tier(
    decision: Mapping[str, Any], *, instrument_cap: float = 0,
    values: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute action attributes from effective confidence. Existing gate enforces the entry floor."""
    plan = confidence_tier_plan(values, instrument_cap=instrument_cap)
    if not plan:
        return {}
    confidence = safe_float(decision.get("calibrated_confidence", decision.get("confidence")))
    if confidence < plan[0]["confidence_range"][0]:
        return {}
    selected = next(row for row in reversed(plan) if confidence >= row["confidence_range"][0])
    lo, hi = selected["leverage_range"]
    requested_leverage = safe_float(decision.get("requested_leverage", decision.get("leverage")))
    leverage = min(hi, max(lo, math.floor(requested_leverage or lo)))
    style = str(decision.get("requested_execution_style", decision.get("execution_style")) or "")
    if decision.get("playbook") == "wide_range_repricing":
        style = "post_only_maker"
    elif selected["tier"] in ("low", "mid"):
        # Allow smart IOC/pullback hybrid routing instead of locking non-range entries to post_only_maker
        # (which caused severe adverse selection on filled-vs-canceled trend/breakout intents).
        style = "pullback_limit"
    elif style not in ("post_only_maker", "pullback_limit", "market_ioc"):
        style = "pullback_limit"
    return {
        "confidence_tier": selected["tier"],
        "leverage": leverage,
        "risk_weight_r": selected["risk_scale_r"],
        "time_stop_mult": selected["time_stop_mult"],
        "execution_style": style,
    }


def describe_tier(row: Mapping[str, Any]) -> str:
    c_min, c_max = row["confidence_range"]
    lev_min, lev_max = row["leverage_range"]
    close = "]" if row["tier"] == "high" else ")"
    leverage = f"{lev_min:g}x" if lev_min == lev_max else f"{lev_min:g}–{lev_max:g}x"
    hours = row["max_hold_hours"]
    time_stop = f"{hours:g}h（震荡 {row['chop_hold_hours']:g}h）" if hours > 0 else "关闭"
    return (f"[{c_min:g}%, {c_max:g}%{close} · {leverage} · "
            f"{row['risk_scale_r']:g}R · 无进展超时 {time_stop} · {row['execution_bias']}")
