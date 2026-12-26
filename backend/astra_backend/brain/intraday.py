"""Closed 15-minute VWAP reclaim in the direction of a 4-hour trend."""

from __future__ import annotations

from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from scripts.factors.closed_bars import select_closed_bars

PLAYBOOK = "trend_reclaim_15m"
BAR_MS = 900_000
WINDOW = 20


def _number(value: Any) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) > Decimal("1e24"):
        raise ValueError("Invalid market observation")
    return number


def reclaim_signal(pkg: dict, as_of_ms: int) -> dict | None:
    """Only the last closed candle may trigger. The prior 20 define the reference."""
    if pkg.get("data_quality") == "invalid" or pkg.get("market_data_valid") is False:
        return None
    rows = pkg.get("range_bars_15m") or pkg.get("bars_15m")
    if not isinstance(rows, (list, tuple)) or not pkg.get("instId"):
        return None
    try:
        bars = select_closed_bars(
            rows, interval_ms=BAR_MS, as_of_ms=as_of_ms, limit=WINDOW + 1
        )
        if len(bars) != WINDOW + 1:
            return None
        end = as_of_ms // BAR_MS * BAR_MS
        if any(
            int(row[0]) != end - (len(bars) - i) * BAR_MS for i, row in enumerate(bars)
        ):
            return None
        candles = [tuple(map(_number, row[1:6])) for row in bars]
        if any(
            not (0 < lo <= min(o, c) <= max(o, c) <= hi and v > 0)
            for o, hi, lo, c, v in candles
        ):
            return None
        features = pkg.get("features_4h") or {}
        if not isinstance(features, dict):
            return None
        fast, slow, atr4 = (
            _number(features.get(k, pkg.get(k)))
            for k in ("ema21_4h", "ema55_4h", "atr_4h")
        )
        if min(fast, slow, atr4) <= 0 or abs(fast - slow) < atr4 / 4:
            return None
        direction = 1 if fast > slow else -1
        prior, (op, high, low, close, volume) = candles[:-1], candles[-1]
        total = sum(bar[4] for bar in prior)
        vwap = sum((h + lower + c) * v for _, h, lower, c, v in prior) / (3 * total)
        ratio = volume * WINDOW / total
        if high == low or ratio < Decimal("1.2") or direction * (close - op) <= 0:
            return None
        strength = (close - low if direction == 1 else high - close) / (high - low)
        prev = prior[-1][3]
        if (
            strength < Decimal("0.65")
            or direction * (prev - vwap) > 0
            or direction * (close - vwap) <= 0
        ):
            return None
        atr = (
            sum(
                max(h - lower, abs(h - before[3]), abs(lower - before[3]))
                for before, (_, h, lower, _, _) in zip(prior[-15:-1], prior[-14:])
            )
            / 14
        )
        if atr <= 0 or abs(close - vwap) > atr or high - low > 2 * atr:
            return None
        entry = _number(pkg.get("price"))
        guard = {
            "closed_at_ms": end,
            "vwap_20": str(vwap),
            "close_15m": str(close),
            "atr_15m": str(atr),
        }
        if not valid_reclaim_entry(guard, pkg, entry, direction == 1, as_of_ms):
            return None
        bid, ask = _number(pkg["bidPx"]), _number(pkg["askPx"])
        precision = int(pkg.get("precision", 8))
        if not 0 <= precision <= 16:
            return None
        tick = _number(pkg.get("tickSz") or Decimal(1).scaleb(-precision))
        if tick <= 0:
            return None
        # Round away from entry for the stop, toward entry for the target.
        rounding = ROUND_FLOOR if direction == 1 else ROUND_CEILING
        extreme = min(low, prior[-1][2]) if direction == 1 else max(high, prior[-1][1])
        atr1 = _number(pkg.get("atr_1h"))
        if atr1 <= 0:
            return None
        distance = max(
            direction * (entry - extreme) + atr / 4, 2 * atr, atr1 * Decimal("1.25")
        )
        stop = ((entry - direction * distance) / tick).to_integral_value(
            rounding=rounding
        ) * tick
        distance = abs(entry - stop)
        target = (
            (entry + direction * distance * Decimal("2.2")) / tick
        ).to_integral_value(rounding=rounding) * tick
        if min(stop, target) <= 0 or distance > entry * Decimal("0.03"):
            return None
    except (DecimalException, TypeError, ValueError, OverflowError):
        return None

    return {
        "instId": pkg["instId"],
        "name": pkg.get("name"),
        "setup_type": PLAYBOOK,
        "action": "BUY_LONG" if direction == 1 else "SELL_SHORT",
        "entry_price": str(entry),
        "stop_loss_price": str(stop),
        "take_profit_price": str(target),
        "confidence": 82,
        "atr_4h": str(atr4),
        "summary_reason": "4H 趋势对齐，15 分钟放量收复均价"
        if direction == 1
        else "4H 趋势对齐，15 分钟放量跌回均价下方",
        "factor_evidence": f"VWAP20={vwap:.8g}, volume={ratio:.2f}x, close_strength={strength:.2f}",
        "evidence": {
            **guard,
            "atr_1h": str(atr1),
            "previous_close": str(prev),
            "volume_ratio_15m": str(round(ratio, 3)),
            "close_strength": str(round(strength, 3)),
            "spread_bps": str(round((ask - bid) * 10000 / entry, 2)),
            "ema21_4h": str(fast),
            "ema55_4h": str(slow),
        },
    }


def valid_reclaim_entry(
    guard: Any, quote: dict, limit: Any, is_long: bool, now_ms: int
) -> bool:
    """A prior model verdict expires on the next 15m close or loss of the reclaim."""
    if (
        not isinstance(guard, dict)
        or quote.get("market_data_valid") is False
        or quote.get("data_quality") == "invalid"
    ):
        return False
    try:
        if int(guard["closed_at_ms"]) != now_ms // BAR_MS * BAR_MS:
            return False
        vwap, close, atr = (
            _number(guard[k]) for k in ("vwap_20", "close_15m", "atr_15m")
        )
        bid, ask, price = (_number(quote.get(k)) for k in ("bidPx", "askPx", "price"))
        if (
            not (0 < bid < ask and min(vwap, close, atr, price) > 0)
            or (ask - bid) * 10000 > price * 8
            or (close <= vwap if is_long else close >= vwap)
        ):
            return False
        return all(
            abs(px - close) <= atr / 3 and (px > vwap if is_long else px < vwap)
            for px in (bid, ask, price, _number(limit))
        )
    except (DecimalException, KeyError, ValueError, TypeError, OverflowError):
        return False
