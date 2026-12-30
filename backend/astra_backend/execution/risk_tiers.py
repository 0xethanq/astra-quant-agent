"""Trading-cycle policy. Only the current worker can authorize new exposure."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from enum import IntEnum


class RiskLevel(IntEnum):
    NORMAL = 0
    MILD = 1
    MODERATE = 2
    SEVERE = 3
    EMERGENCY = 4

    @property
    def budget_pct(self) -> int:
        return 100 if self == self.NORMAL else 50 if self == self.MILD else 0


SLOW_MARKET_MS = 3000
CYCLE_MAX_AGE_SECONDS = 2700
LEVELS = {
    "cycle_clean": RiskLevel.NORMAL,
    "market_slow": RiskLevel.MILD,
    "health_market": RiskLevel.MODERATE,
    "health_quote": RiskLevel.MODERATE,
    "reconciliation": RiskLevel.MODERATE,
    "paused": RiskLevel.MODERATE,
    "pool_untrusted": RiskLevel.MODERATE,
    "session_restricted": RiskLevel.MODERATE,
    "health_account": RiskLevel.SEVERE,
    "health_protection": RiskLevel.SEVERE,
    "breaker": RiskLevel.EMERGENCY,
    "breaker_error": RiskLevel.EMERGENCY,
}


def cycle_policy(reason: str, blocked: bool, restricted: bool) -> dict:
    if not reason or LEVELS[reason] < RiskLevel.MODERATE:
        if blocked:
            reason = "reconciliation"
        elif restricted:
            reason = "session_restricted"
    reason = reason or "cycle_clean"
    level = LEVELS[reason]
    return dict(risk_reason=reason, risk_level=level.name.lower(), entry_budget_pct=level.budget_pct)


def fresh_policy(cycle: dict, now: int) -> dict | None:
    """Reject expired, contradictory or unrecognized disclosures. Never use for trading."""
    stamp = cycle.get("written_at_ms")
    reason = cycle.get("risk_reason")
    if (type(stamp) is not int or not (now - CYCLE_MAX_AGE_SECONDS) * 1000 <= stamp < (now + 1) * 1000
            or not isinstance(reason, str) or reason not in LEVELS):
        return None
    policy = cycle_policy(reason, False, False)
    if type(cycle.get("entry_budget_pct")) is not int or any(cycle.get(k) != v for k, v in policy.items()):
        return None
    if type(cycle.get("clean")) is not bool or (cycle["clean"] and reason != "cycle_clean"):
        return None
    if cycle.get("health_block") and cycle["health_block"] != reason:
        return None
    if cycle.get("entries_blocked") is not (policy["entry_budget_pct"] == 0):
        return None
    return policy


def apply_reduced_budget(ctx: dict) -> bool:
    """Commit the smaller budget before reservation and venue sizing. Never round up."""
    try:
        margin = Decimal(str(ctx.get("margin_usdt")))
        leverage = Decimal(str(ctx.get("leverage")))
        ct = Decimal(str(ctx.get("ct_val")))
        minimum = Decimal(str(ctx.get("min_sz")))
        if not all(n.is_finite() and n > 0 for n in (margin, leverage, ct, minimum)):
            return False
        reduced = margin * RiskLevel.MILD.budget_pct / 100
        ctx.update(margin_usdt=str(reduced), notional_usdt=str(reduced * leverage), health_reduced=True)
        return True
    except InvalidOperation:
        return False


def within_reduced_budget(ctx: dict, size, price) -> bool:
    """The venue's minimum-lot fallback must never undo the health cap."""
    try:
        notional = Decimal(str(size)) * Decimal(str(price)) * Decimal(str(ctx.get("ct_val")))
        cap = Decimal(str(ctx.get("notional_usdt")))
        return notional.is_finite() and cap.is_finite() and 0 < notional <= cap
    except InvalidOperation:
        return False
