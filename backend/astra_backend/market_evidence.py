"""Comparable closed-hour evidence. Never derive missing hours from a different timeframe."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation

from scripts.factors.closed_bars import select_closed_bars

HOUR = 3_600_000


def _number(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Invalid market value")
    return result


def hourly_evidence(rows, now_ms):
    end = now_ms // HOUR * HOUR
    result = {"closed_at_ms": end, "source": "closed_1h"}
    bars = select_closed_bars(rows, interval_ms=HOUR, as_of_ms=end, limit=32)
    if len(bars) < 25:
        return {**result, "gap": "insufficient_history"}
    try:
        if any(int(b[0]) != end - i * HOUR for i, b in enumerate(reversed(bars), 1)):
            return {**result, "gap": "missing_hour"}
        values = [tuple(map(_number, b[1:6])) for b in bars]
        if any(not (0 < low <= min(op, close) <= max(op, close) <= high and vol >= 0)
               for op, high, low, close, vol in values):
            return {**result, "gap": "invalid_bar"}
        prior = values[-25:-1]
        volume = sum(b[4] for b in prior[-20:])
        result.update(swing_high_24h=str(max(b[1] for b in prior).normalize()),
                      swing_low_24h=str(min(b[2] for b in prior).normalize()),
                      close=str(values[-1][3].normalize()),
                      previous_close=str(values[-2][3].normalize()))
        if not volume:
            return {**result, "gap": "zero_volume"}
        result["vol_ratio_1h"] = str(round(values[-1][4] * 20 / volume, 6))
        if len(values) < 32:
            return {**result, "gap": "compression_history"}
        # Compare the previous 20-close relative variance with ten earlier windows.
        # Squaring normalized band width preserves its ordering.
        closes = [b[3] for b in values[:-1]]
        widths = []
        for i in range(11):
            window = closes[i:i + 20]
            mean = sum(window) / 20
            widths.append(sum((v - mean) ** 2 for v in window) / mean ** 2)
        result["prior_squeeze"] = sum(w < widths[-1] for w in widths[:-1]) <= 3
        result["compression_at_ms"] = result["closed_at_ms"] - HOUR
        return result
    except (ArithmeticError, ValueError, TypeError):
        return {"closed_at_ms": end, "gap": "invalid_bar"}


def instrument_evidence(package, now_ms):
    evidence = hourly_evidence(package.get("bars_1h"), now_ms)
    funding = None
    unit = package.get("funding_rate_unit", "percent")
    if package.get("funding_rate_available") and unit in {"fraction", "percent"}:
        try:
            rate = _number(package.get("fundingRate"))
            funding = str((rate / 100 if unit == "percent" else rate).normalize())
        except (InvalidOperation, ValueError):
            funding = None
    return {"hourly_evidence": evidence, "funding_rate_fraction": funding}


def market_fingerprint(instruments):
    ordered = sorted(instruments, key=lambda row: row["instId"])
    encoded = json.dumps(ordered, ensure_ascii=False, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:24]
