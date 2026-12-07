"""Translate exchange order snapshots into cumulative trace fields."""
from __future__ import annotations

from astra_backend.math_utils import safe_float

OPEN_STATES = frozenset({"live", "partially_filled"})
TERMINAL_STATES = frozenset({"filled", "canceled", "rejected"})
_ALIASES = {
    "cancelled": "canceled", "mmp_canceled": "canceled",
    "expired": "canceled", "expired_in_match": "canceled",
}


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
    return fields
