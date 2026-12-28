"""Deterministic mark-price protection for managed positions opened from 1.7.

The caller owns the position lock, persists the sample and reconciles the proposed
stop with the venue. The proposal is never evidence that a stop was installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any

D = Decimal


@dataclass(frozen=True)
class GuardDecision:
    stop: Decimal
    reason: str
    crossed: bool


def _number(raw: Any) -> Decimal:
    try:
        value = D(str(raw))
    except InvalidOperation:
        return D(0)
    return value if value.is_finite() else D(0)


def peak_to_exit_seconds(row: dict) -> int | None:
    """Elapsed seconds from the observed mark peak to the exchange close."""
    from astra_backend.time_utils import parse_instant

    guard = row.get("profit_guard")
    if row.get("status") != "closed" or row.get("is_scale_out_leg") or not isinstance(guard, dict):
        return None
    peak = guard.get("peak_s")
    if type(peak) is not int or peak <= 0:
        return None
    opened = parse_instant(row.get("open_time"))
    closed = parse_instant(row.get("close_time"))
    if not opened or not closed or not int(opened.timestamp()) <= peak <= int(closed.timestamp()):
        return None
    return int(closed.timestamp()) - peak


def record_stop_observation(tracker: dict, stop: Any, now_s: int, verified: bool | None) -> None:
    """Last attempt only. Even successful readback says nothing about later fills."""
    state = tracker.get("profit_guard")
    if isinstance(state, dict) and now_s >= state.get("stop_checked_s", 0):
        state.update(requested_stop=str(stop), stop_checked_s=now_s,
                     stop_status="requested" if verified is None else "verified" if verified else "unverified")


def sample_guard(
    state: dict,
    *,
    long: bool,
    entry: Any,
    initial_stop: Any,
    current_stop: Any,
    mark: Any,
    tick: Any,
    now_s: int,
    opened_s: int,
    atr: Any,
    chop: bool,
    cost_fraction: Any = "0.003",
) -> GuardDecision | None:
    """Observe one comparable mark. Only advance time on new observations."""
    side = 1 if long else -1
    entry, initial, old, price, grid = map(
        _number, (entry, initial_stop, current_stop, mark, tick)
    )
    risk = side * (entry - initial)
    if min(entry, initial, old, price, grid, risk) <= 0 or not 0 < opened_s <= now_s:
        return None
    if now_s < state.get("observed_s", 0):
        return None
    # Never mix basis prices after an add, or peaks belonging to another position.
    if state.get("basis") and _number(state["basis"]) != entry:
        state.clear()
    state["basis"] = str(entry)
    move = side * (price - entry)
    peak = _number(state.get("peak"))
    if move > peak:
        peak = move
        state["peak"] = str(peak)
        state["peak_s"] = now_s
    age = now_s - opened_s
    idle = now_s - state.get("peak_s", opened_s)
    r = peak / risk
    drawdown = peak - move
    fading = idle >= 5400 and drawdown >= risk * D(".25")
    if not fading or now_s - state.get("observed_s", now_s) > 900:
        state.pop("weak_since", None)
    weak = fading and now_s - state.setdefault("weak_since", now_s) >= 60
    state["observed_s"] = now_s
    state["last_r"] = str(round(move / risk, 5))
    state["peak_r"] = str(round(r, 5))
    state["idle_s"] = idle
    if r >= D(".85"):
        cost = entry * max(D(".003"), _number(cost_fraction))
        # A protective order cannot be posted above the observed long peak or
        # below the short trough. Leave two ticks for very tight initial stops.
        floor = max(
            cost, risk * (D(".65") if r >= D("1.5") else D(".25") if r >= 1 else D(0))
        )
        reason = "阶梯锁利"
        if r >= 2 or weak or (chop and r >= 1):
            giveback = (
                D(".20")
                if weak
                else D(".25")
                if chop
                else D(".30")
                if r >= 3
                else D(".40")
            )
            buffer = max(peak * giveback, _number(atr) * D(".20"), grid * 2)
            if peak - buffer > floor:
                floor = peak - buffer
                reason = "动能衰减锁利" if weak else "峰值回撤锁利"
        if floor > peak - 2 * grid:
            return None
    elif age >= 14400 and r < D(".30") and move <= 0 and weak:
        floor, reason = -risk * D(".50"), "停滞减险"
    else:
        return None
    target = entry + side * floor
    stop = (target / grid).to_integral_value(
        rounding=ROUND_CEILING if long else ROUND_FLOOR
    ) * grid
    if stop <= 0 or side * (stop - old) <= 0 or side * (stop - entry) >= peak:
        return None
    crossed = side * (price - stop) <= 0
    if not crossed and side * (stop - old) < min(
        risk * D(".05"), max(grid, _number(atr) * D(".05"))
    ):
        return None
    return GuardDecision(stop, reason, crossed)


def observe_position(
    tracker: dict, *, mark: Any, tick: Any, now_s: int
) -> GuardDecision | None:
    """Share the same mark history across the execution cycle and the watchdog."""
    from astra_backend.execution.exit_kernel import is_chop_regime

    state = tracker.get("profit_guard")
    if not isinstance(state, dict) or tracker.get("side") not in {"long", "short"}:
        return None
    if tracker.get("strategy_exit_policy") != "managed" or tracker.get(
        "dual_engine_setup"
    ):
        return None
    return sample_guard(
        state,
        long=tracker["side"] == "long",
        entry=tracker.get("entryPx"),
        initial_stop=tracker.get("initialStopPx"),
        current_stop=tracker.get("trailingStopPx"),
        mark=mark,
        tick=tick,
        now_s=now_s,
        opened_s=int(_number(tracker.get("entryTs"))),
        atr=tracker.get("real_entry_atr") or tracker.get("atr_1h"),
        chop=is_chop_regime(tracker.get("market_regime")),
    )


def matches_position(tracker: dict, position: dict, account: str, side: str) -> bool:
    """Never advance another account, an unmanaged position or a changed basis."""
    return bool(
        account
        and tracker.get("guard_account") == account
        and isinstance(tracker.get("profit_guard"), dict)
        and tracker.get("side") == side
        and tracker.get("instId") == position.get("instId")
        and _number(position.get("avgPx")) == _number(tracker.get("entryPx")) > 0
        and _number(position.get("markPx")) > 0
        and tracker.get("waterMarkSource") == "mark"
    )
