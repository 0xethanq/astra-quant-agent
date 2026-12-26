"""Smart order repricing (amend_order) & L2 orderbook liquidity impact gate.

Pure-Python deterministic decision helpers shared by Live order lifecycle /
pre-submit validation and replay/unit tests. Zero exchange I/O inside this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class SmartAmendDecision:
    should_amend: bool
    new_price: float
    reason: str
    new_rr: float = 0.0


def _quantize_maker_price(price: float, tick_size: float, *, is_buy: bool) -> float:
    px = float(price or 0.0)
    if px <= 0:
        return 0.0
    tick = float(tick_size or 0.0)
    if tick > 0:
        d_px = Decimal(str(px))
        d_tick = Decimal(str(tick))
        steps = (d_px / d_tick).to_integral_value(rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
        return float(steps * d_tick)
    return round(px, 6)


def evaluate_smart_amend_candidate(
    *,
    side: str,
    order_px: float,
    cur_px: float,
    bid_px: Optional[float] = None,
    ask_px: Optional[float] = None,
    stop_loss_px: float = 0.0,
    take_profit_px: float = 0.0,
    atr_val: float = 0.0,
    tick_size: float = 0.0,
    reprice_count: int = 0,
    max_reprices: int = 2,
    max_chase_atr: float = 1.2,
    min_rr: float = 1.35,
    post_only: bool = True,
) -> SmartAmendDecision:
    """Decide whether a drifted resting entry order should be amended toward BBO instead of canceled."""
    is_buy = str(side or "").strip().lower() in ("buy", "long", "buy_long")
    if int(reprice_count or 0) >= max(0, int(max_reprices)):
        return SmartAmendDecision(False, 0.0, "max_reprices_reached")
    if order_px <= 0 or cur_px <= 0:
        return SmartAmendDecision(False, 0.0, "invalid_prices")

    tick = max(0.0, float(tick_size or 0.0))
    bid = float(bid_px or 0.0)
    ask = float(ask_px or 0.0)
    if is_buy:
        if post_only:
            anchor = bid if bid > 0 else cur_px
            if ask > 0 and anchor >= ask:
                anchor = ask - (tick if tick > 0 else cur_px * 0.0002)
        else:
            anchor = bid if bid > 0 else cur_px
        new_px = _quantize_maker_price(anchor, tick, is_buy=True)
        if new_px <= order_px:
            return SmartAmendDecision(False, 0.0, "price_not_improving_toward_fill")
    else:
        if post_only:
            anchor = ask if ask > 0 else cur_px
            if bid > 0 and anchor <= bid:
                anchor = bid + (tick if tick > 0 else cur_px * 0.0002)
        else:
            anchor = ask if ask > 0 else cur_px
        new_px = _quantize_maker_price(anchor, tick, is_buy=False)
        if new_px >= order_px:
            return SmartAmendDecision(False, 0.0, "price_not_improving_toward_fill")

    if new_px <= 0:
        return SmartAmendDecision(False, 0.0, "quantized_price_invalid")

    if atr_val > 0 and abs(new_px - order_px) > float(max_chase_atr) * float(atr_val):
        return SmartAmendDecision(False, 0.0, "chase_exceeds_atr_cap")

    # Verify bracket geometry and minimum R:R remain intact after repricing
    sl = float(stop_loss_px or 0.0)
    tp = float(take_profit_px or 0.0)
    new_rr = 0.0
    if sl > 0 and tp > 0:
        if is_buy:
            if not (sl < new_px < tp):
                return SmartAmendDecision(False, 0.0, "bracket_geometry_broken")
            risk = new_px - sl
            reward = tp - new_px
        else:
            if not (tp < new_px < sl):
                return SmartAmendDecision(False, 0.0, "bracket_geometry_broken")
            risk = sl - new_px
            reward = new_px - tp
        if risk <= 0:
            return SmartAmendDecision(False, 0.0, "zero_stop_distance")
        new_rr = round(reward / risk, 3)
        if new_rr < float(min_rr):
            return SmartAmendDecision(False, 0.0, f"repriced_rr_below_min:{new_rr:.2f}<{min_rr:.2f}", new_rr=new_rr)

    return SmartAmendDecision(True, new_px, "ok", new_rr=new_rr)


@dataclass(frozen=True)
class L2LiquidityResult:
    ok: bool
    reason: str
    order_notional_usdt: float
    available_depth_usdt: float
    coverage_ratio: float
    spread_bps: float


def check_l2_liquidity_impact(
    *,
    order_notional_usdt: float,
    side: str,
    depth_snapshot: Optional[Mapping[str, Any]],
    max_spread_bps: float = 25.0,
    min_depth_coverage_ratio: float = 3.0,
    require_depth: bool = False,
) -> L2LiquidityResult:
    """Verify top-5 L2 orderbook depth covers order notional with acceptable spread."""
    notional = max(0.0, float(order_notional_usdt or 0.0))
    if notional <= 0:
        return L2LiquidityResult(True, "zero_notional", 0.0, 0.0, 0.0, 0.0)
    if not isinstance(depth_snapshot, Mapping):
        return L2LiquidityResult(
            not require_depth,
            "l2_depth_missing_fail_closed" if require_depth else "l2_depth_unavailable_soft",
            notional,
            0.0,
            0.0,
            0.0,
        )

    is_buy = str(side or "").strip().lower() in ("buy", "long", "buy_long")
    depth_key = "ask_depth_usdt" if is_buy else "bid_depth_usdt"
    try:
        avail_depth = max(0.0, float(depth_snapshot.get(depth_key) or 0.0))
    except (TypeError, ValueError):
        avail_depth = 0.0
    try:
        spread_bps = max(0.0, float(depth_snapshot.get("spread_bps") or 0.0))
    except (TypeError, ValueError):
        spread_bps = 0.0

    if spread_bps > 0 and max_spread_bps > 0 and spread_bps > float(max_spread_bps):
        return L2LiquidityResult(
            False,
            f"l2_spread_too_wide:{spread_bps:.1f}bps>{max_spread_bps:g}bps",
            notional,
            avail_depth,
            round(avail_depth / notional, 2) if avail_depth > 0 else 0.0,
            spread_bps,
        )

    if avail_depth <= 0:
        return L2LiquidityResult(
            not require_depth,
            "l2_depth_missing_fail_closed" if require_depth else "l2_depth_unavailable_soft",
            notional,
            0.0,
            0.0,
            spread_bps,
        )

    coverage = avail_depth / notional
    if coverage < float(min_depth_coverage_ratio):
        return L2LiquidityResult(
            False,
            f"l2_depth_insufficient:{avail_depth:.0f}U<{min_depth_coverage_ratio:g}x*{notional:.0f}U",
            notional,
            avail_depth,
            round(coverage, 2),
            spread_bps,
        )

    return L2LiquidityResult(True, "ok", notional, avail_depth, round(coverage, 2), spread_bps)


def is_pending_entry(order: Mapping[str, Any]) -> bool:
    """Exclude protective closes and terminal orders from entry budgets and cancels."""
    if any(str(order.get(k, "")).strip().lower() in {"true", "1", "yes"}
           for k in ("reduceOnly", "reduce_only", "closePosition", "close_position")):
        return False
    state = str(order.get("state") or order.get("status") or "").strip().lower()
    if state in {"filled", "closed", "canceled", "cancelled", "expired", "rejected", "finished"}:
        return False
    pos = str(order.get("posSide") or order.get("pos_side") or "").strip().lower()
    side = str(order.get("side") or "").strip().lower()
    return (pos, side) not in {("long", "sell"), ("short", "buy")}


def pending_entry_side(order: Mapping[str, Any]) -> str:
    pos = str(order.get("posSide") or order.get("pos_side") or "").strip().lower()
    if pos in {"long", "short"}:
        return pos
    side = str(order.get("side") or "").strip().lower()
    if side in {"buy", "long", "buy_long"}:
        return "long"
    return "short" if side in {"sell", "short", "sell_short"} else ""


def evaluate_v3_pending_cancels(
    *,
    pending_orders: Any,
    candidates: Any,
    closing_insts: set[str],
    closing_bases: set[str],
    timestamp_ms: int,
    cadence_ms: int,
) -> list[dict[str, Any]]:
    """Generate proactive CANCEL commands for stale or invalidated V3 resting entry orders."""
    from astra_backend.exchanges.base import canonical_base

    cand_by_base: dict[str, list[Any]] = {}
    for c in candidates or ():
        base = canonical_base(getattr(c, "inst_id", "") or "")
        if base:
            cand_by_base.setdefault(base, []).append(c)

    cancels: list[dict[str, Any]] = []
    max_age_ms = max(60_000, int(cadence_ms or 3_600_000) * 2)
    for order in pending_orders or ():
        if not isinstance(order, Mapping):
            continue
        if not is_pending_entry(order):
            continue
        inst_id = str(order.get("instId") or order.get("symbol") or "").strip()
        ord_id = str(order.get("ordId") or order.get("order_id") or "").strip()
        if not inst_id or not ord_id:
            continue
        base = canonical_base(inst_id)
        ord_dir = {"long": "BUY_LONG", "short": "SELL_SHORT"}.get(pending_entry_side(order), "")
        reason = ""
        if inst_id in closing_insts or (base and base in closing_bases):
            reason = "v3_symbol_closing_thesis_invalidated"
        else:
            try:
                c_time = int(order.get("cTime") or order.get("created_time_ms") or 0)
            except (TypeError, ValueError):
                c_time = 0
            if timestamp_ms > 0 and c_time > 0 and (timestamp_ms - c_time) > max_age_ms:
                reason = "v3_pending_order_stale_beyond_2x_cadence"
            elif ord_dir and base in cand_by_base:
                opp_edge = max(
                    (
                        float(getattr(c, "expected_net_edge_bps", 0.0) or 0.0)
                        for c in cand_by_base[base]
                        if not getattr(c, "shadow_only", False)
                        and str(getattr(c, "direction", "") or "") != ord_dir
                    ),
                    default=0.0,
                )
                if opp_edge > 0.0:
                    reason = "v3_opposite_direction_candidate_active"
        if reason:
            cancels.append({
                "action": "CANCEL",
                "instId": inst_id,
                "ordId": ord_id,
                "reason": reason,
            })
    return cancels


__all__ = [
    "SmartAmendDecision",
    "L2LiquidityResult",
    "evaluate_smart_amend_candidate",
    "check_l2_liquidity_impact",
    "evaluate_v3_pending_cancels",
]
