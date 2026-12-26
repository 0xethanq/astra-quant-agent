"""Unified pure-Python Exit & Position Management Guard Kernel.

Shared single source of truth between Live execution (`scripts/trader/position_exit.py`,
`scale_out.py`, `position_mgmt.py`) and Sandbox Replay (`astra_backend/sandbox/`,
`astra_backend/replay/`). Contains zero I/O and zero exchange network calls so live
execution and historical replay evaluate identical stop-ratchet, TP1 breakeven,
signed time-stop/decay, 4H chandelier, and AI position-management guard semantics.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Optional

CHOP_REGIME_LABELS = frozenset({
    "CHOP",
    "CHOP_MEAN_REVERSION",
    "LOW_VOL_CHOP",
    "RANGE",
    "RANGE_CHOP",
    "WIDE_RANGE_CHOP",
})

DEFAULT_SCALE_OUT_RATIO = 0.50
DEFAULT_TP1_BE_MIN_PCT = 0.0030
DEFAULT_TP1_BE_LOCK_R = 0.20


def is_chop_regime(regime: Any) -> bool:
    """Return True if ``regime`` represents a chop / range-bound market state."""
    key = str(regime or "").strip().upper()
    return key in CHOP_REGIME_LABELS or "CHOP" in key


def align_stop_price(price: float, tick_size: float, *, is_long: bool, prec: int = 8) -> float:
    """Align a protective price conservatively to ``tick_size`` (long: ceil, short: floor)."""
    px = float(price or 0.0)
    if px <= 0:
        return 0.0
    tick = float(tick_size or 0.0)
    if tick > 0:
        d_px = Decimal(str(px))
        d_tick = Decimal(str(tick))
        steps = (d_px / d_tick).to_integral_value(rounding=ROUND_CEILING if is_long else ROUND_FLOOR)
        return float(steps * d_tick)
    return round(px, max(0, int(prec)))


def compute_tp1_breakeven_sl(
    entry_px: float,
    initial_stop_px: float,
    is_long: bool,
    *,
    min_be_pct: float = DEFAULT_TP1_BE_MIN_PCT,
    lock_r: float = DEFAULT_TP1_BE_LOCK_R,
    tick_size: float = 0.0,
    prec: int = 8,
) -> float:
    """Compute post-TP1 breakeven stop: ``entry ± max(min_be_pct * entry, lock_r * 1R)``."""
    entry = float(entry_px or 0.0)
    if entry <= 0:
        return 0.0
    init_sl = float(initial_stop_px or 0.0)
    r_dist = 0.0
    if init_sl > 0:
        cand_r = (entry - init_sl) if is_long else (init_sl - entry)
        if cand_r > 0:
            r_dist = cand_r
    offset = max(entry * max(0.0, float(min_be_pct)), r_dist * max(0.0, float(lock_r)))
    raw_be = (entry + offset) if is_long else (entry - offset)
    if raw_be <= 0:
        return 0.0
    return align_stop_price(raw_be, tick_size, is_long=is_long, prec=prec)


@dataclass(frozen=True)
class TimeStopEvaluation:
    effective_max_hours: float
    signed_move: float
    no_progress: bool
    stagnating: bool
    time_stop_due: bool
    tightened_sl: Optional[float]


def evaluate_time_stop_and_decay(
    *,
    entry_px: float,
    cur_px: float,
    initial_stop_px: float,
    old_sl_px: float,
    is_long: bool,
    held_hours: float,
    max_hold_hours: float,
    atr_ref: float,
    time_stop_band: float = 0.15,
    is_chop: bool = False,
    chop_time_multiplier: float = 0.75,
    time_stop_mult: float = 1.0,
    time_decay_stop_r: float = 0.55,
    tick_size: float = 0.0,
    prec: int = 8,
) -> TimeStopEvaluation:
    """Evaluate signed-progress time stop and half-way stagnation stop tightening.

    Uses **signed** favorable progress (``sign * (cur_px - entry_px) <= band * ref``),
    so underwater positions properly qualify as lacking progress and trigger time stop.
    """
    entry = float(entry_px or 0.0)
    cur = float(cur_px or 0.0)
    init_sl = float(initial_stop_px or 0.0)
    old_sl = float(old_sl_px or 0.0)
    sign = 1.0 if is_long else -1.0
    risk = max(0.0, sign * (entry - init_sl)) if (entry > 0 and init_sl > 0) else 0.0
    signed_move = sign * (cur - entry) if (entry > 0 and cur > 0) else 0.0

    eff_hours = max(0.0, float(max_hold_hours or 0.0)) * max(0.1, float(time_stop_mult or 1.0))
    if is_chop and eff_hours > 0:
        eff_hours *= max(0.1, float(chop_time_multiplier or 0.75))

    ref = float(atr_ref or 0.0) or risk
    band_px = max(0.0, float(time_stop_band or 0.0) * ref)
    no_progress = entry > 0 and cur > 0 and (signed_move <= band_px)
    age = max(0.0, float(held_hours or 0.0))
    stagnating = eff_hours > 0 and age >= (eff_hours / 2.0) and no_progress
    time_stop_due = stagnating and age >= eff_hours

    tightened_sl: Optional[float] = None
    decay_r = float(time_decay_stop_r or 0.0)
    if stagnating and not time_stop_due and decay_r > 0 and risk > 0 and cur > 0:
        cand_sl = entry - sign * decay_r * risk
        cand_sl = align_stop_price(cand_sl, tick_size, is_long=is_long, prec=prec)
        if is_long:
            if cand_sl > old_sl and cand_sl < cur:
                tightened_sl = cand_sl
        else:
            if cand_sl > cur and (old_sl <= 0 or cand_sl < old_sl):
                tightened_sl = cand_sl

    return TimeStopEvaluation(
        effective_max_hours=eff_hours,
        signed_move=signed_move,
        no_progress=no_progress,
        stagnating=stagnating,
        time_stop_due=time_stop_due,
        tightened_sl=tightened_sl,
    )


@dataclass(frozen=True)
class ChandelierStepResult:
    new_watermark: float
    candidate_sl: float
    sl_tightened: bool
    new_sl: float


def evaluate_chandelier_4h_step(
    *,
    is_long: bool,
    cur_px: float,
    watermark_px: float,
    old_sl_px: float,
    atr_4h: float,
    trail_mult: float = 3.0,
    min_step_atr_frac: float = 0.05,
    tick_size: float = 0.0,
    prec: int = 8,
    intrabar_extreme_px: Optional[float] = None,
) -> ChandelierStepResult:
    """Monotonic 4H Chandelier stop step with minimum hysteresis and tick alignment."""
    cur = float(cur_px or 0.0)
    wm = float(watermark_px or 0.0) or cur
    ext = float(intrabar_extreme_px) if intrabar_extreme_px is not None and float(intrabar_extreme_px) > 0 else cur
    new_wm = max(wm, cur, ext) if is_long else min(wm, cur, ext)
    atr_val = max(0.0, float(atr_4h or 0.0))
    old_sl = float(old_sl_px or 0.0)
    if atr_val <= 0 or cur <= 0 or new_wm <= 0:
        return ChandelierStepResult(new_watermark=new_wm, candidate_sl=old_sl, sl_tightened=False, new_sl=old_sl)

    dist = atr_val * max(0.5, float(trail_mult or 3.0))
    raw_sl = (new_wm - dist) if is_long else (new_wm + dist)
    cand_sl = align_stop_price(raw_sl, tick_size, is_long=is_long, prec=prec)
    min_step = max(float(min_step_atr_frac) * atr_val, float(tick_size or 0.0))

    if is_long:
        tightened = cand_sl > 0 and cand_sl < cur and (old_sl <= 0 or (cand_sl - old_sl) >= min_step - 1e-12)
        new_sl = max(old_sl, cand_sl) if tightened else old_sl
    else:
        tightened = cand_sl > cur and (old_sl <= 0 or (old_sl - cand_sl) >= min_step - 1e-12)
        new_sl = (min(old_sl, cand_sl) if old_sl > 0 else cand_sl) if tightened else old_sl

    return ChandelierStepResult(
        new_watermark=new_wm,
        candidate_sl=cand_sl,
        sl_tightened=tightened,
        new_sl=new_sl,
    )


@dataclass(frozen=True)
class AiPmGuardResult:
    allowed: bool
    reason: str
    effective_sl: Optional[float] = None
    effective_tp: Optional[float] = None


def validate_ai_pm_instruction(
    *,
    action: str,
    confidence: float,
    is_long: bool,
    entry_px: float,
    cur_px: float,
    initial_stop_px: float,
    current_sl_px: float,
    current_tp_px: float,
    held_minutes: Optional[float] = None,
    reduced_count: int = 0,
    invalidation_triggered: bool = False,
    verified_risk: bool = False,
    suggested_sl: Optional[float] = None,
    suggested_tp: Optional[float] = None,
    min_close_conf: float = 85.0,
    min_reduce_conf_inval: float = 75.0,
    min_reduce_conf_normal: float = 80.0,
    emergency_conf: float = 92.0,
    min_hold_minutes: float = 0.0,
    min_profit_r: float = 0.0,
    allow_adverse_tp: bool = False,
) -> AiPmGuardResult:
    """Unified Live/Replay guardrails for AI position management instructions."""
    act = str(action or "HOLD").strip().upper()
    conf = float(confidence or 0.0)
    entry = float(entry_px or 0.0)
    cur = float(cur_px or 0.0)
    init_sl = float(initial_stop_px or 0.0)
    r_den = abs(entry - init_sl) if (entry > 0 and init_sl > 0) else 0.0
    signed_mv = ((cur - entry) if is_long else (entry - cur)) if (entry > 0 and cur > 0) else 0.0
    cur_r = (signed_mv / r_den) if r_den > 0 else 0.0

    if act == "CLOSE_MARKET":
        if conf < min_close_conf:
            return AiPmGuardResult(False, f"close_confidence_below_{min_close_conf:g}")
        if r_den > 0 and min_profit_r > 0 and 0.0 < cur_r < min_profit_r and conf < emergency_conf and not verified_risk:
            return AiPmGuardResult(False, "below_min_profit_r_for_ai_tp")
        if r_den > 0 and -0.75 < cur_r < 0.0 and not (invalidation_triggered and verified_risk) and conf < emergency_conf:
            return AiPmGuardResult(False, "unverified_loss_close_blocked")
        if min_hold_minutes > 0 and held_minutes is not None and 0.0 <= held_minutes < min_hold_minutes and conf < emergency_conf and cur_r > -0.6:
            return AiPmGuardResult(False, "below_min_hold_minutes")
        return AiPmGuardResult(True, "ok")

    if act == "REDUCE_PARTIAL":
        min_req = min_reduce_conf_inval if invalidation_triggered else min_reduce_conf_normal
        if conf < min_req:
            return AiPmGuardResult(False, f"reduce_confidence_below_{min_req:g}")
        if r_den > 0 and 0.0 <= cur_r < min_profit_r and conf < emergency_conf and not verified_risk:
            return AiPmGuardResult(False, "below_min_profit_r_for_ai_reduce")
        if int(reduced_count or 0) >= 1:
            return AiPmGuardResult(False, "already_reduced_once")
        if min_hold_minutes > 0 and held_minutes is not None and 0.0 <= held_minutes < min_hold_minutes and conf < emergency_conf:
            return AiPmGuardResult(False, "below_min_hold_minutes")
        return AiPmGuardResult(True, "ok")

    if act in {"UPDATE_SL", "UPDATE_SL_TP"}:
        eff_sl: Optional[float] = None
        if suggested_sl is not None and float(suggested_sl) > 0:
            s_sl = float(suggested_sl)
            cur_sl = float(current_sl_px or 0.0)
            if is_long:
                if s_sl >= cur > 0:
                    return AiPmGuardResult(False, "sl_crosses_market")
                if cur_sl > 0 and s_sl <= cur_sl:
                    return AiPmGuardResult(False, "sl_not_tighter")
            else:
                if s_sl <= cur and cur > 0:
                    return AiPmGuardResult(False, "sl_crosses_market")
                if cur_sl > 0 and s_sl >= cur_sl:
                    return AiPmGuardResult(False, "sl_not_tighter")
            eff_sl = s_sl
        eff_tp: Optional[float] = None
        if act == "UPDATE_SL_TP" and suggested_tp is not None and float(suggested_tp) > 0:
            tp_chk = validate_ai_pm_instruction(
                action="UPDATE_TP",
                confidence=conf,
                is_long=is_long,
                entry_px=entry,
                cur_px=cur,
                initial_stop_px=init_sl,
                current_sl_px=current_sl_px,
                current_tp_px=current_tp_px,
                suggested_tp=suggested_tp,
                allow_adverse_tp=allow_adverse_tp,
            )
            if tp_chk.allowed:
                eff_tp = tp_chk.effective_tp
        if eff_sl is None and eff_tp is None:
            return AiPmGuardResult(False, "no_effective_update")
        return AiPmGuardResult(True, "ok", effective_sl=eff_sl, effective_tp=eff_tp)

    if act == "UPDATE_TP":
        if suggested_tp is None or float(suggested_tp) <= 0:
            return AiPmGuardResult(False, "missing_tp")
        s_tp = float(suggested_tp)
        cur_tp = float(current_tp_px or 0.0)
        if is_long:
            if cur > 0 and s_tp <= cur:
                return AiPmGuardResult(False, "tp_not_above_market")
            if not allow_adverse_tp and cur_tp > 0 and s_tp < cur_tp:
                return AiPmGuardResult(False, "adverse_tp_blocked")
        else:
            if cur > 0 and s_tp >= cur:
                return AiPmGuardResult(False, "tp_not_below_market")
            if not allow_adverse_tp and cur_tp > 0 and s_tp > cur_tp:
                return AiPmGuardResult(False, "adverse_tp_blocked")
        return AiPmGuardResult(True, "ok", effective_tp=s_tp)

    return AiPmGuardResult(False, f"unsupported_action:{act}")


__all__ = [
    "CHOP_REGIME_LABELS",
    "DEFAULT_SCALE_OUT_RATIO",
    "DEFAULT_TP1_BE_MIN_PCT",
    "DEFAULT_TP1_BE_LOCK_R",
    "TimeStopEvaluation",
    "ChandelierStepResult",
    "AiPmGuardResult",
    "is_chop_regime",
    "align_stop_price",
    "compute_tp1_breakeven_sl",
    "evaluate_time_stop_and_decay",
    "evaluate_chandelier_4h_step",
    "validate_ai_pm_instruction",
]
