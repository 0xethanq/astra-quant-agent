"""Translate exchange order snapshots into cumulative trace fields."""
from __future__ import annotations

from astra_backend.math_utils import safe_float
from astra_backend.time_utils import to_millis

OPEN_STATES = frozenset({"live", "partially_filled"})
TERMINAL_STATES = frozenset({"filled", "canceled", "rejected"})
_ALIASES = {
    "cancelled": "canceled", "mmp_canceled": "canceled",
    "expired": "canceled", "expired_in_match": "canceled",
}


def _parse_ts_ms(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = safe_float(raw, -1.0)
    if val != val or val < 1_000_000_000:
        return None
    ms_val = int(to_millis(val))
    return ms_val if 1_000_000_000_000 <= ms_val < 10_000_000_000_000 else None


def order_execution_fields(row, *, fallback_state=None):
    """Normalize the order endpoint shape shared by the three venue adapters."""
    state = str(row.get("state") or "").strip().lower()
    state = _ALIASES.get(state, state)
    if state not in OPEN_STATES | TERMINAL_STATES:
        state = fallback_state
    if state is None:
        return {}

    fields = {"state": state}
    qty = safe_float(row.get("accFillSz", row.get("filledSize")), -1.0)
    if qty >= 0:
        fields["filled_sz"] = qty
    if qty > 0:
        if state in ("live", "accepted"):
            fields["state"] = "partially_filled"
        avg_px = safe_float(row.get("avgPx"))
        if avg_px > 0:
            fields["fill_px"] = avg_px
        if str(row.get("feeCcy") or "").upper() == "USDT":
            fee = safe_float(row.get("fee"), float("nan"))
            if fee == fee:
                fields["fee_usdt"] = fee
        ts_candidates = ("fillTime", "finish_time_ms", "finish_time", "updateTime")
        if fields["state"] == "filled":
            ts_candidates = (*ts_candidates, "uTime")
        for key in ts_candidates:
            parsed_ms = _parse_ts_ms(row.get(key))
            if parsed_ms is not None:
                fields["filled_ms"] = parsed_ms
                break
    return fields
