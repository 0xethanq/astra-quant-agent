"""Closed-bar evidence for short-horizon PortfolioPlanV2 range trades."""
from __future__ import annotations

import math
from itertools import pairwise

from scripts.factors.closed_bars import select_closed_bars

BAR_MS = 15 * 60_000
RANGE_WINDOW = 24
CONFIRMATION_WINDOW = 4
RANGE_RISK_WEIGHT = 0.5
RANGE_PLAYBOOK = "wide_range_repricing"


def closed_range_bars(rows, *, as_of_ms):
    return select_closed_bars(
        rows, interval_ms=BAR_MS, as_of_ms=as_of_ms, limit=RANGE_WINDOW + CONFIRMATION_WINDOW,
    )


def _bounds(bars):
    high = max(bar[1] for bar in bars)
    low = min(bar[2] for bar in bars)
    width = high - low
    if width <= 0:
        return None
    tolerance = 0.10 * width
    upper_touches = [i for i, bar in enumerate(bars) if bar[1] >= high - tolerance]
    lower_touches = [i for i, bar in enumerate(bars) if bar[2] <= low + tolerance]
    if upper_touches[-1] - upper_touches[0] < 4 or lower_touches[-1] - lower_touches[0] < 4:
        return None
    if abs(bars[-1][3] - bars[0][3]) > width * 0.5:
        return None
    return low, high


def build_range_setup(bars, *, as_of_ms):
    """Find the latest failed break of a six-hour box. Keep it for up to four 15m closes."""
    try:
        prices = [(int(bar[0]), float(bar[2]), float(bar[3]), float(bar[4])) for bar in bars]
    except (ValueError, TypeError, OverflowError, IndexError):
        return None
    if len(prices) <= RANGE_WINDOW or not BAR_MS <= as_of_ms - prices[-1][0] < 2 * BAR_MS:
        return None
    if any(t <= 0 or not (0 < lo <= close <= hi < math.inf) for t, hi, lo, close in prices):
        return None
    if any(b[0] - a[0] != BAR_MS for a, b in pairwise(prices)):
        return None

    for i in range(len(prices) - 1, max(RANGE_WINDOW - 1, len(prices) - CONFIRMATION_WINDOW - 1), -1):
        bounds = _bounds(prices[i - RANGE_WINDOW:i])
        if bounds is None:
            continue
        low, high = bounds
        stamp, bar_high, bar_low, close = prices[i]
        midpoint = (low + high) / 2
        if bar_low < low < close < midpoint and bar_high <= high:
            action, extreme = "BUY_LONG", bar_low
        elif midpoint < close < high < bar_high and bar_low >= low:
            action, extreme = "SELL_SHORT", bar_high
        else:
            continue
        setup = {
            "action": action, "low": low, "high": high, "midpoint": midpoint,
            "wick_extreme": extreme, "confirmed_ms": stamp + BAR_MS,
        }
        if all(range_price_valid(setup, bar[3]) for bar in prices[i + 1:]):
            return setup
    return None


def range_price_valid(setup, price, *, target=None):
    midpoint = setup["midpoint"]
    if setup["action"] == "BUY_LONG":
        return setup["low"] < price < min(midpoint, target or midpoint)
    return max(midpoint, target or midpoint) < price < setup["high"]


def range_setup_fresh(setup, as_of_ms):
    return 0 <= as_of_ms - setup["confirmed_ms"] < CONFIRMATION_WINDOW * BAR_MS


def range_pending_reason(setup, bars, *, target, as_of_ms):
    if not range_setup_fresh(setup, as_of_ms):
        return "range_confirmation_expired"
    if any(
        int(bar[0]) >= setup["confirmed_ms"]
        and not range_price_valid(setup, float(bar[4]), target=target)
        for bar in bars
    ):
        return "range_closed_breakout_or_target_reached"
    return ""


def range_bracket_reason(setup, action, entry, stop, target):
    if not setup or setup["action"] != action:
        return "range_missing_closed_rejection"
    low, high = setup["low"], setup["high"]
    edge_width = (high - low) * 0.20
    midpoint, extreme = setup["midpoint"], setup["wick_extreme"]
    if action == "BUY_LONG":
        valid = 0 < stop < extreme < low <= entry <= low + edge_width and entry < target <= midpoint
    else:
        valid = midpoint <= target < entry and high - edge_width <= entry <= high < extreme < stop < math.inf
    return "" if valid else "range_bracket_outside_confirmed_structure"
