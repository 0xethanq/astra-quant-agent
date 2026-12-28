"""Pure managed-exit calculation kernel shared by live trading and sandbox replay.

Unifies the 4-stage managed exit math (Tier-0 half-way risk cut, Tier-1 fee-covering
breakeven, Tier-2 ATR/Chandelier profit lock, and Tier-3 kinetic momentum pullback)
so ``scripts/trader/position_exit.py`` and ``astra_backend/sandbox/adapter.py``
evaluate identical thresholds and floor progressions.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from astra_backend.execution.profit_guard import GuardDecision
from astra_backend.math_utils import safe_float

try:
    from scripts.trader.protection import ratcheted_trailing_stop as _default_ratchet
except ImportError:  # pragma: no cover - scripts/ directly on sys.path
    from trader.protection import ratcheted_trailing_stop as _default_ratchet


@dataclass(frozen=True)
class ManagedExitThresholds:
    tier0_risk_cut_trigger: Optional[float]
    risk_cut_sl: Optional[float]
    tier1_breakeven_trigger: float
    tier2_lock_trigger: float
    momentum_tp_trigger: float
    momentum_pullback_buffer: float
    risk_cut_active: bool
    lock_active: bool
    floor_exit_label: str


@dataclass(frozen=True)
class ManagedExitDecision:
    thresholds: ManagedExitThresholds
    dynamic_floor_sl: float
    stage_desc: Optional[str]
    sl_tightened: bool
    exit_action: Optional[str]


def compute_managed_exit_thresholds(
    *,
    is_long: bool,
    entry_px: float,
    atr: float,
    r_unit: float = 0.0,
    is_chop: bool = False,
    peak_profit_px: float = 0.0,
    be_offset_pct: float = 0.0030,
) -> ManagedExitThresholds:
    """Compute unified Tier-0/1/2/3 triggers and pullback buffer."""
    sign = 1 if is_long else -1
    if r_unit > 0:
        tier0_risk_cut_trigger: Optional[float] = 0.80 * r_unit
        risk_cut_sl: Optional[float] = entry_px - sign * 0.40 * r_unit
        tier1_breakeven_trigger = max((1.10 if is_chop else 1.20) * r_unit, be_offset_pct * entry_px)
        tier2_lock_trigger = 1.65 * r_unit
        momentum_tp_trigger = 2.20 * r_unit
    else:
        tier0_risk_cut_trigger = None
        risk_cut_sl = None
        tier1_breakeven_trigger = 1.40 * atr if is_chop else 1.60 * atr
        tier2_lock_trigger = 2.20 * atr
        momentum_tp_trigger = 2.80 * atr

    momentum_pullback_buffer = max(0.95 * atr, min(1.40 * atr, 0.45 * max(peak_profit_px, 0.0)))
    risk_cut_active = tier0_risk_cut_trigger is not None and peak_profit_px >= tier0_risk_cut_trigger
    lock_active = peak_profit_px >= tier1_breakeven_trigger
    floor_exit_label = "阶梯锁利" if lock_active else "阶梯减险"
    return ManagedExitThresholds(
        tier0_risk_cut_trigger=tier0_risk_cut_trigger,
        risk_cut_sl=risk_cut_sl,
        tier1_breakeven_trigger=tier1_breakeven_trigger,
        tier2_lock_trigger=tier2_lock_trigger,
        momentum_tp_trigger=momentum_tp_trigger,
        momentum_pullback_buffer=momentum_pullback_buffer,
        risk_cut_active=risk_cut_active,
        lock_active=lock_active,
        floor_exit_label=floor_exit_label,
    )


def evaluate_managed_exit_step(
    *,
    is_long: bool,
    entry_px: float,
    cur_px: float,
    atr: float,
    prec: int,
    old_sl: float,
    peak_price: Optional[float],
    peak_profit_px: float,
    r_unit: float = 0.0,
    is_chop: bool = False,
    chandelier_atr_mult: float = 1.8,
    tier2_lock_atr_mult: float = 1.0,
    be_offset_pct: float = 0.0030,
    ratchet_fn: Optional[Callable[..., Any]] = None,
    guard: GuardDecision | None = None,
) -> ManagedExitDecision:
    """Evaluate monotonic stop progression and floor/momentum exit triggers."""
    thresholds = compute_managed_exit_thresholds(
        is_long=is_long,
        entry_px=entry_px,
        atr=atr,
        r_unit=r_unit,
        is_chop=is_chop,
        peak_profit_px=peak_profit_px,
        be_offset_pct=be_offset_pct,
    )
    fn = ratchet_fn or _default_ratchet
    base_old_sl = float(old_sl or 0.0)
    ratchet_old_sl = base_old_sl if (is_long or base_old_sl > 0) else 1e18
    dynamic_floor_sl, stage_desc = fn(
        is_long=is_long,
        entry_px=entry_px,
        atr=atr,
        prec=prec,
        peak_profit_px=peak_profit_px,
        old_sl=ratchet_old_sl,
        tier1_breakeven_trigger=thresholds.tier1_breakeven_trigger,
        tier2_lock_trigger=thresholds.tier2_lock_trigger,
        peak_price=peak_price,
        chandelier_atr_mult=chandelier_atr_mult,
        tier0_risk_cut_trigger=thresholds.tier0_risk_cut_trigger,
        risk_cut_sl=thresholds.risk_cut_sl,
        tier2_lock_atr_mult=tier2_lock_atr_mult,
    )
    if not is_long and base_old_sl <= 0 and dynamic_floor_sl >= 1e17:
        dynamic_floor_sl = 0.0

    # Lock fee-covering breakeven plus 0.15R profit cushion in Tier-1 when using the default ratchet
    # (or custom be_offset_pct); preserve explicitly injected custom ratchet_fn overrides.
    if (
        (ratchet_fn is None or abs(be_offset_pct - 0.0030) > 1e-9)
        and thresholds.lock_active
        and peak_profit_px < thresholds.tier2_lock_trigger
    ):
        be_cushion = max(entry_px * max(0.0, float(be_offset_pct)), (0.15 * r_unit) if (r_unit > 0 and ratchet_fn is None) else 0.0)
        custom_be = round(entry_px + be_cushion if is_long else entry_px - be_cushion, prec)
        if custom_be > 0:
            if base_old_sl > 0:
                dynamic_floor_sl = max(base_old_sl, custom_be) if is_long else min(base_old_sl, custom_be)
            else:
                dynamic_floor_sl = custom_be

    # Apply minimum step hysteresis in Tier-2 trailing mode so 1-tick noise doesn't trigger redundant cloud amend REST calls.
    tier2_active = peak_profit_px >= thresholds.tier2_lock_trigger
    min_step = max(0.05 * float(atr or 0.0), 10.0 ** (-int(prec or 2))) if (tier2_active and base_old_sl > 0) else 0.0
    if is_long:
        sl_tightened = (
            dynamic_floor_sl > base_old_sl > 0
            and dynamic_floor_sl < cur_px
            and (not tier2_active or (dynamic_floor_sl - base_old_sl) >= min_step - 1e-12)
        )
        floor_hit = cur_px <= dynamic_floor_sl and (thresholds.lock_active or thresholds.risk_cut_active)
        pullback_hit = (
            peak_price is not None
            and peak_profit_px >= thresholds.momentum_tp_trigger
            and cur_px <= (float(peak_price) - thresholds.momentum_pullback_buffer)
        )
    else:
        sl_tightened = (
            (
                dynamic_floor_sl < base_old_sl
                and base_old_sl > 0
                and dynamic_floor_sl > cur_px
                and (not tier2_active or (base_old_sl - dynamic_floor_sl) >= min_step - 1e-12)
            )
            or (base_old_sl <= 0 and dynamic_floor_sl > cur_px > 0)
        )
        floor_hit = dynamic_floor_sl > 0 and cur_px >= dynamic_floor_sl and (
            thresholds.lock_active or thresholds.risk_cut_active
        )
        pullback_hit = (
            peak_price is not None
            and peak_profit_px >= thresholds.momentum_tp_trigger
            and cur_px >= (float(peak_price) + thresholds.momentum_pullback_buffer)
        )

    if guard is not None:
        candidate = safe_float(guard.stop)
        if (candidate > dynamic_floor_sl if is_long else candidate < dynamic_floor_sl):
            dynamic_floor_sl = candidate
            stage_desc = guard.reason
            thresholds = replace(thresholds, floor_exit_label=guard.reason)
            floor_hit = guard.crossed
            sl_tightened = not floor_hit

    exit_action: Optional[str] = None
    if floor_hit:
        exit_action = "FLOOR_EXIT"
    elif pullback_hit:
        exit_action = "MOMENTUM_PULLBACK"

    return ManagedExitDecision(
        thresholds=thresholds,
        dynamic_floor_sl=dynamic_floor_sl,
        stage_desc=stage_desc,
        sl_tightened=sl_tightened,
        exit_action=exit_action,
    )
