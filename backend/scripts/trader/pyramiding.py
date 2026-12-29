"""Scale-in exposure and protection limits for AI orders."""

from decimal import Decimal

def pyramiding_gate(*, is_long, f, pos_upl, pos_upl_ratio, pos_avg_px, curr_margin,
                    trailing_sl, scale_count, c_accel, oi_quadrant, ai_margin, actual_sz,
                    ct_val, ai_lever, ai_conf, min_scale_in_profit_ratio,
                    max_scale_in_count, min_scale_in_confidence, asset_margin_cap):
    """Allow a protected scale-in within the count and aggregate margin caps."""
    if scale_count >= max_scale_in_count or trailing_sl <= 0 or pos_avg_px <= 0:
        return False, False
    # Do not allow a second leg to compound unprotected principal risk.
    if (trailing_sl < pos_avg_px if is_long else trailing_sl > pos_avg_px):
        return False, False
    margin = Decimal(str(ai_margin))
    if margin <= 0:
        margin = (Decimal(str(actual_sz)) * Decimal(str(ct_val)) * Decimal(str(f["price"]))
                  / max(Decimal(1), Decimal(str(ai_lever))))
    allowed = margin > 0 and Decimal(str(curr_margin)) + margin <= Decimal(str(asset_margin_cap))
    return allowed, allowed
