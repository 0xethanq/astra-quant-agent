"""Closed 4H trend confirmation for the opt-in dual engine."""

from decimal import Decimal, InvalidOperation


def confirm_trend(
    *,
    breakout,
    close,
    price,
    atr,
    fast,
    slow,
    retest,
    adx,
    volume,
    momentum,
    btc,
    channel_high,
    channel_low,
    shock,
):
    """Return direction, evidence score and frozen quote bounds, or reject."""
    try:
        values = [
            Decimal(str(x))
            for x in (
                close,
                price,
                atr,
                fast,
                slow,
                0 if breakout else retest,
                adx,
                volume,
                momentum,
                btc,
                channel_high,
                channel_low,
                shock,
            )
        ]
    except InvalidOperation:
        return None
    if not all(x.is_finite() for x in values):
        return None
    c, p, a, ema, slow_ema, boundary, strength, vol, ret, macro, high, low, tr = values
    if min(c, p, a, ema, slow_ema, low) <= 0 or high <= low or not 0 < tr < 3:
        return None
    direction = 1 if ret > 0 else -1
    if direction * (ema - slow_ema) <= 0 or direction * macro <= -5 or strength < 20:
        return None
    if breakout:
        level = high if direction == 1 else low
        if vol < Decimal("1.2") or direction * (c - level) < a / 10:
            return None
    else:
        level = boundary
        if (
            abs(ret) <= 4
            or vol < 1
            or level <= 0
            or direction * (c - level) <= 0
            or direction * (c - ema) <= 0
            or a * 100 >= c * 6
        ):
            return None
    lower = max(c - a / 2, level if direction == 1 else Decimal(0))
    upper = min(c + a / 2, level) if direction == -1 else c + a / 2
    if not lower < p < upper:
        return None
    score = (
        76
        + 4 * (strength >= 25)
        + 4 * (vol >= Decimal("1.5"))
        + 3 * (direction * macro > 0)
    )
    return direction, score, {"low": str(lower), "high": str(upper)}
