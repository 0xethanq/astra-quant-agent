"""Deterministic mark-price protection for managed positions opened from 1.7.

The caller owns the position lock, persists the sample and reconciles the proposed
stop with the venue. The proposal is never evidence that a stop was installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any

D = Decimal
ADVERSE_STOP_R = D(".75")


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
    """Record last stop attempt while preserving the most recent verified stop."""
    state = tracker.get("profit_guard")
    if isinstance(state, dict) and now_s >= state.get("stop_checked_s", 0):
        state.update(
            requested_stop=str(stop),
            stop_checked_s=now_s,
            stop_status="requested" if verified is None else "verified" if verified else "unverified",
        )
        if verified is True:
            state.update(verified_stop=str(stop), verified_s=now_s)


def _adverse_move_confirmed(state: dict, move: Decimal, risk: Decimal, now_s: int) -> bool:
    """Require a worsening mark sequence in the existing -0.55R warning zone."""
    if move > -risk * D(".55"):
        state.pop("adverse", None)
        return False
    window = state.get("adverse")
    if (not isinstance(window, dict) or type(window.get("since_s")) is not int
            or not 0 < window["since_s"] <= state.get("observed_s", 0)
            or now_s - state.get("observed_s", 0) > 90
            or _number(window.get("start_move")) > -risk * D(".55")
            or move > _number(window.get("last_move"))):
        state["adverse"] = dict(since_s=now_s, start_move=str(move), last_move=str(move))
        return False
    window["last_move"] = str(move)
    return (now_s - window["since_s"] >= 60
            and _number(window["start_move"]) - move >= risk * D(".05"))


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
    amend_only: bool = False,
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
    adverse = _adverse_move_confirmed(state, move, risk, now_s)
    state["observed_s"] = now_s
    state["last_r"] = str(round(move / risk, 5))
    state["peak_r"] = str(round(r, 5))
    state["idle_s"] = idle
    if adverse and amend_only:
        # A watchdog may only amend. An earlier profit or stagnation floor
        # is already behind us, so protect the remaining distance instead.
        floor, reason = -risk * ADVERSE_STOP_R, "逆势减险"
        if move < floor + grid:
            floor = move - max(grid * 2, risk * D(".05"))
    elif r >= D(".85"):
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
    elif adverse:
        floor, reason = -risk * ADVERSE_STOP_R, "逆势减险"
    else:
        return None
    if amend_only and move < floor + grid:
        # Watchdog may only amend below/above live mark; clamp a crossed floor
        # to protect remaining distance instead of leaving the stop untouched.
        floor = move - max(grid * 2, risk * D(".05"))
    target = entry + side * floor
    stop = (target / grid).to_integral_value(
        rounding=ROUND_CEILING if long else ROUND_FLOOR
    ) * grid
    if stop <= 0 or side * (stop - old) <= 0 or (side * (stop - entry) >= peak and not (amend_only and move < 0)):
        return None
    crossed = side * (price - stop) <= 0
    if not crossed and side * (stop - old) < min(
        risk * D(".05"), max(grid, _number(atr) * D(".05"))
    ):
        return None
    return GuardDecision(stop, reason, crossed)


def observe_position(
    tracker: dict, *, mark: Any, tick: Any, now_s: int, amend_only: bool = False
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
        amend_only=amend_only,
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


def merge_watchdog_guard(current: dict, saved: dict) -> None:
    """Keep samples and verified tightening made while the trader awaited AI."""
    local, disk = current.get("profit_guard"), saved.get("profit_guard")
    if not isinstance(local, dict) or not isinstance(disk, dict):
        return
    if current.get("side") not in {"long", "short"} or not current.get("instId"):
        return
    if not current.get("guard_account") or not current.get("entryTs") or any(
        current.get(k) != saved.get(k)
        for k in ("guard_account", "position_uid", "entryTs", "entryPx", "initialStopPx", "instId", "side")
    ):
        return
    if disk.get("observed_s", 0) < local.get("observed_s", 0):
        return
    current["profit_guard"] = disk
    old, new = _number(current.get("trailingStopPx")), _number(saved.get("trailingStopPx"))
    verified_stop = _number(disk.get("verified_stop"))
    if verified_stop <= 0 and disk.get("stop_status") == "verified":
        verified_stop = _number(disk.get("requested_stop"))
    if (verified_stop > 0 and new == verified_stop
            and min(old, new) > 0 and (new > old if current["side"] == "long" else new < old)):
        current["trailingStopPx"] = saved["trailingStopPx"]
        current["stage_desc"] = saved.get("stage_desc", current.get("stage_desc"))
