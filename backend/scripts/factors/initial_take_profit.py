"""Point-in-time initial take-profit selection for the 4H engines."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from astra_backend.math_utils import safe_float

# Reachability limits for the initial target. These are policy bounds, not forecasts.
MAX_TARGET_ATR_4H = 8.0
MAX_TARGET_PRICE_FRACTION = 0.25
PROJECTION_ATR_4H = 6.0
SWING_BUFFER_ATR_4H = 0.15
DEFAULT_MIN_NET_RR = 1.6
ROUND_TRIP_FEE_SLIP_PCT = 0.0012


def confirmed_exit_levels(highs, lows, atr):
    """Find salient swing levels whose two confirmation bars have both closed."""
    resistance, support = set(), set()
    if atr is None or atr <= 0:
        return [], []
    for i in range(2, len(highs) - 2):
        left = slice(i - 2, i)
        right = slice(i + 1, i + 3)
        high, low = highs[i], lows[i]
        if high > max(highs[left]) and high >= max(highs[right]):
            if high - max(min(lows[left]), min(lows[right])) >= 0.85 * atr:
                resistance.add(high)
        if low < min(lows[left]) and low <= min(lows[right]):
            if min(max(highs[left]), max(highs[right])) - low >= 0.85 * atr:
                support.add(low)
    return sorted(resistance), sorted(support)


def select_initial_take_profit(*, entry, stop, is_long, plan, tick_size=None):
    """Return the nearest usable target, or a reason the bracket should be rejected."""
    entry, stop = safe_float(entry), safe_float(stop)
    atr = safe_float(plan.get("atr_4h"))
    min_rr = safe_float(plan.get("min_net_rr"), DEFAULT_MIN_NET_RR)
    direction = 1 if is_long else -1
    risk = direction * (entry - stop)
    if min(entry, stop, atr, risk, min_rr) <= 0:
        return None, "初始止盈缺少有效的入场价、初始止损或 ATR4H"

    cost = entry * ROUND_TRIP_FEE_SLIP_PCT
    min_reward = min_rr * (risk + cost) + cost
    max_reward = min(MAX_TARGET_ATR_4H * atr, MAX_TARGET_PRICE_FRACTION * entry)
    max_gross_rr = safe_float(plan.get("max_gross_rr"))
    if max_gross_rr > 0:
        max_reward = min(max_reward, risk * max_gross_rr)
    if min_reward > max_reward:
        return None, f"止盈距离上限内达不到 {min_rr:g}R 净盈亏比"

    levels = plan.get("levels")
    levels = levels if isinstance(levels, (list, tuple)) else ()
    on_path = [px for level in levels if (px := safe_float(level)) > 0 and direction * (px - entry) > 0]
    nearest = (min(on_path) if is_long else max(on_path)) if on_path else None
    barrier_reward = direction * (nearest - entry) - SWING_BUFFER_ATR_4H * atr if nearest else None
    if barrier_reward is not None and barrier_reward < min_reward:
        return None, f"最近4H{'阻力' if is_long else '支撑'} {nearest:g} 前达不到 {min_rr:g}R 净盈亏比"

    if barrier_reward is not None and barrier_reward <= max_reward:
        reward, source = barrier_reward, "4H阻力前" if is_long else "4H支撑前"
    else:
        reward = min(max_reward, max(PROJECTION_ATR_4H * atr, min_reward + 0.1 * atr))
        source = "4H波动投影"

    target = Decimal(str(entry + direction * reward))
    prec = min(12, max(0, int(safe_float(plan.get("precision"), 2))))
    step = Decimal(str(safe_float(tick_size) or 10 ** -prec))
    if step <= 0:
        return None, "初始止盈价格步长无效"
    rounding = ROUND_FLOOR if is_long else ROUND_CEILING
    target = float((target / step).to_integral_value(rounding=rounding) * step)
    reward = direction * (target - entry)
    net_rr = (reward - cost) / (risk + cost)
    if target <= 0 or net_rr + 1e-10 < min_rr or reward > max_reward + max_reward * 1e-10:
        return None, "按交易所步长取整后，初始止盈超出距离或净盈亏比边界"
    return {"price": target, "source": source, "level": nearest if source != "4H波动投影" else None,
            "net_rr": round(net_rr, 3)}, ""
