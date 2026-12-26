"""Multi-timeframe OpportunityBundle and PositionReevalObject engine.

Extends the 4H S4/S5 rule pool with structured 1H post-shock (fade/continuation) and
15m wide-range repricing candidates, plus thesis-based open-position re-evaluation.
Follows ``plan_local/regime-study-2025-2026/research.md`` empirical guardrails:
- ``wide_range_repricing`` remains shadow-gated by default (negative net expectancy in 3 half-years);
- ``shock_confirm_fade`` and ``shock_continuation`` default to shadow-gated until rolling OOS
  and cross-venue cost validation clears the configured net-edge floor.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Dict, List, Optional, Sequence

from scripts.factors.dual_engine import _canonical_base
from scripts.factors.range_repricing import build_range_setup, closed_range_bars
from scripts.factors.strategy_rules import evaluate_rule_pool
import logging
_logger = logging.getLogger(__name__)

DEFAULT_ROUND_TRIP_COST_BPS = 14.0  # 5 bps maker/taker x 2 + 2 bps slippage x 2


def _net_rr(entry: float, stop: float, target: float, is_long: bool, cost_bps: float) -> float:
    if entry <= 0 or stop <= 0 or target <= 0:
        return 0.0
    reward = (target - entry) / entry if is_long else (entry - target) / entry
    risk = (entry - stop) / entry if is_long else (stop - entry) / entry
    if reward <= 0 or risk <= 0:
        return 0.0
    cost_pct = max(0.0, cost_bps) / 10_000.0
    return round(max(0.0, reward - cost_pct) / (risk + cost_pct), 4)


def _pkg_spread_bps(pkg: Dict[str, Any]) -> float:
    bid = _sf(pkg.get("bidPx"))
    ask = _sf(pkg.get("askPx"))
    px = _sf(pkg.get("price"))
    if bid > 0 and ask >= bid and px > 0:
        return round(((ask - bid) / px) * 10_000.0, 2)
    return max(0.0, _sf(pkg.get("spread_bps"), 0.0))


def _pkg_btc_beta(pkg: Dict[str, Any]) -> float:
    rs = pkg.get("relative_strength") if isinstance(pkg.get("relative_strength"), dict) else {}
    beta = _sf(rs.get("btc_beta"), 0.0)
    if beta <= 0:
        mc = pkg.get("macro_cross") if isinstance(pkg.get("macro_cross"), dict) else {}
        beta = _sf(mc.get("btc_beta_72h"), 0.0)
    return max(0.5, min(1.5, abs(beta))) if beta > 0 else 1.0


def aggregate_15m_to_1h(bars_15m: Sequence[Sequence[Any]], *, as_of_ms: Optional[int] = None) -> List[List[float]]:
    """Aggregate chronological closed 15m OHLCV bars into closed 1H OHLCV bars."""
    if not bars_15m:
        return []
    hour_ms = 3_600_000
    buckets: Dict[int, List[Sequence[Any]]] = {}
    for row in bars_15m:
        try:
            ts = int(float(row[0]))
            if as_of_ms is not None and ts + 900_000 > as_of_ms:
                continue
            bucket_ts = (ts // hour_ms) * hour_ms
            if as_of_ms is not None and bucket_ts + hour_ms > as_of_ms:
                continue
            buckets.setdefault(bucket_ts, []).append(row)
        except (TypeError, ValueError, IndexError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    out: List[List[float]] = []
    for bts in sorted(buckets):
        rows = buckets[bts]
        if len(rows) < 4:
            continue
        rows = sorted(rows, key=lambda r: int(float(r[0])))
        try:
            o = float(rows[0][1])
            h = max(float(r[2]) for r in rows)
            low_px = min(float(r[3]) for r in rows)
            c = float(rows[-1][4])
            v = sum(float(r[5]) if len(r) > 5 else 0.0 for r in rows)
            if c > 0 and h >= low_px > 0:
                out.append([float(bts), o, h, low_px, c, v])
        except (TypeError, ValueError, IndexError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return out


@dataclass
class OpportunityCandidate:
    inst_id: str
    name: str
    playbook: str
    direction: str  # BUY_LONG | SELL_SHORT
    timeframe: str  # 4h | 1h | 15m
    structure_state: str
    entry_price: float
    invalidation_price: float
    target_price: float
    hold_horizon_hours: float
    expected_gross_edge_bps: float
    expected_net_edge_bps: float
    confidence: float
    shadow_only: bool = False
    evidence: Dict[str, Any] = field(default_factory=dict)
    candidate_id: str = ""
    cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS
    net_rr_after_cost: float = 0.0
    sl_atr_mult: float = 0.0
    trail_atr_mult: float = 3.0
    atr_4h: float = 0.0
    initial_tp: Optional[Dict[str, Any]] = None
    initial_tp_plan: Optional[Dict[str, Any]] = None
    spread_bps: float = 0.0
    recommended_execution_style: str = "market_ioc"
    btc_beta: float = 1.0

    def __post_init__(self) -> None:
        if not self.candidate_id:
            self.candidate_id = f"{self.playbook}:{self.inst_id}:{self.direction}:{self.timeframe}"
        if self.net_rr_after_cost <= 0:
            self.net_rr_after_cost = _net_rr(
                self.entry_price,
                self.invalidation_price,
                self.target_price,
                self.direction == "BUY_LONG",
                self.cost_bps,
            )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PositionReevalObject:
    inst_id: str
    pos_side: str  # long | short
    entry_playbook: str
    entry_regime: str
    current_regime: str
    thesis_intact: bool
    invalidation_triggered: bool
    hold_value_bps: float
    exit_value_bps: float
    recommended_action: str  # HOLD | CLOSE_THESIS_INVALIDATED | REVERSE_AFTER_CLOSE
    reverse_candidate: Optional[Dict[str, Any]] = None
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class OpportunityBundle:
    as_of_ms: Optional[int]
    candidates: List[OpportunityCandidate] = field(default_factory=list)
    shadow_candidates: List[OpportunityCandidate] = field(default_factory=list)
    reevals: List[PositionReevalObject] = field(default_factory=list)
    btc_ret_14d_pct: Optional[float] = None
    round_trip_cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "as_of_ms": self.as_of_ms,
            "btc_ret_14d_pct": self.btc_ret_14d_pct,
            "round_trip_cost_bps": self.round_trip_cost_bps,
            "candidates": [c.to_dict() for c in self.candidates],
            "shadow_candidates": [c.to_dict() for c in self.shadow_candidates],
            "reevals": [r.to_dict() for r in self.reevals],
        }


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _edge_bps(entry: float, target: float, is_long: bool, cost_bps: float) -> tuple[float, float]:
    if entry <= 0 or target <= 0:
        return 0.0, -cost_bps
    gross = ((target - entry) / entry if is_long else (entry - target) / entry) * 10_000.0
    return round(gross, 2), round(gross - cost_bps, 2)


def evaluate_1h_shock_candidates(
    inst_id: str,
    name: str,
    bars_1h: Sequence[Sequence[Any]],
    price: float,
    *,
    precision: int = 2,
    round_trip_cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS,
    allow_experimental: bool = False,
) -> List[OpportunityCandidate]:
    """Generate 1H post-shock fade and continuation candidates from closed 1H OHLCV."""
    if not bars_1h or len(bars_1h) < 25 or price <= 0:
        return []
    window = bars_1h[-25:]
    try:
        closes = [float(b[4]) for b in window]
        highs = [float(b[2]) for b in window]
        lows = [float(b[3]) for b in window]
        opens = [float(b[1]) for b in window]
        vols = [float(b[5]) if len(b) > 5 else 0.0 for b in window]
    except (TypeError, ValueError, IndexError):
        return []

    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, len(window))]
    atr_1h = sum(trs[-14:]) / max(1, min(14, len(trs)))
    if atr_1h <= 0:
        return []

    # Scan 2-4h impulse bars (prioritizing t-3) and confirm fade vs volume-backed continuation
    recent_close = closes[-1]
    prev_close = closes[-2]
    out: List[OpportunityCandidate] = []
    for offset in (3, 2, 4):
        if len(window) <= offset + 1:
            continue
        prior_24_hi = max(highs[:-offset])
        prior_24_lo = min(lows[:-offset])
        shock_open = opens[-offset]
        shock_close = closes[-offset]
        shock_move = shock_close - shock_open
        if abs(shock_move) < 1.8 * atr_1h:
            continue

        shock_up = shock_move > 0
        avg_vol = sum(vols[:-offset]) / max(1, len(vols[:-offset]))
        vol_ratio = (vols[-offset] / avg_vol) if avg_vol > 0 else 1.0
        path_len = sum(abs(closes[i] - closes[i - 1]) for i in range(len(closes) - offset, len(closes)))
        efficiency = abs(recent_close - shock_open) / max(1e-9, path_len)

        shock_evidence = {
            "atr_1h": round(atr_1h, 6),
            "shock_atr": round(abs(shock_move) / atr_1h, 2),
            "vol_ratio": round(vol_ratio, 2) if avg_vol > 0 else None,
            "path_efficiency": round(efficiency, 3),
            "shock_offset": offset,
            "shock_open": shock_open,
            "shock_close": shock_close,
            "prior_high": prior_24_hi,
            "prior_low": prior_24_lo,
            "close_1h": recent_close,
        }
        reclaimed_into_zone = (
            (shock_up and recent_close < shock_close and recent_close <= prior_24_hi and (offset == 2 or prev_close < shock_close))
            or (not shock_up and recent_close > shock_close and recent_close >= prior_24_lo and (offset == 2 or prev_close > shock_close))
        )
        if reclaimed_into_zone:
            direction = "SELL_SHORT" if shock_up else "BUY_LONG"
            is_long = direction == "BUY_LONG"
            entry = round(price, precision)
            stop = round((max(highs[-offset:]) + 0.75 * atr_1h) if shock_up else (min(lows[-offset:]) - 0.75 * atr_1h), precision)
            target = round(shock_open, precision)
            if (is_long and stop < entry < target) or (not is_long and target < entry < stop):
                gross_bps, net_bps = _edge_bps(entry, target, is_long, round_trip_cost_bps)
                out.append(OpportunityCandidate(
                    inst_id=inst_id,
                    name=name,
                    playbook="shock_confirm_fade",
                    direction=direction,
                    timeframe="1h",
                    structure_state="POST_SHOCK_RECLAIM",
                    entry_price=entry,
                    invalidation_price=stop,
                    target_price=target,
                    hold_horizon_hours=12.0,
                    expected_gross_edge_bps=gross_bps,
                    expected_net_edge_bps=net_bps,
                    confidence=70.0,
                    shadow_only=not allow_experimental,
                    cost_bps=round_trip_cost_bps,
                    net_rr_after_cost=_net_rr(entry, stop, target, is_long, round_trip_cost_bps),
                    sl_atr_mult=0.75,
                    trail_atr_mult=2.5,
                    atr_4h=round(atr_1h * 2.0, precision),
                    recommended_execution_style="pullback_limit",
                    evidence=shock_evidence,
                ))
                break
        else:
            accepted_new_range = (
                (shock_up and recent_close >= shock_close and recent_close > prior_24_hi)
                or (not shock_up and recent_close <= shock_close and recent_close < prior_24_lo)
            )
            vol_confirmed = (avg_vol <= 0) or (vol_ratio >= 1.1)
            if accepted_new_range and vol_confirmed:
                direction = "BUY_LONG" if shock_up else "SELL_SHORT"
                is_long = direction == "BUY_LONG"
                entry = round(price, precision)
                stop = round(shock_open, precision)
                valid_stop_side = (stop < entry) if is_long else (stop > entry)
                risk_px = abs(entry - stop)
                if valid_stop_side and risk_px > 0:
                    target = round(entry + (1 if is_long else -1) * 2.0 * risk_px, precision)
                    gross_bps, net_bps = _edge_bps(entry, target, is_long, round_trip_cost_bps)
                    out.append(OpportunityCandidate(
                        inst_id=inst_id,
                        name=name,
                        playbook="shock_continuation",
                        direction=direction,
                        timeframe="1h",
                        structure_state="POST_SHOCK_ACCEPTANCE",
                        entry_price=entry,
                        invalidation_price=stop,
                        target_price=target,
                        hold_horizon_hours=12.0,
                        expected_gross_edge_bps=gross_bps,
                        expected_net_edge_bps=net_bps,
                        confidence=68.0,
                        shadow_only=not allow_experimental,
                        cost_bps=round_trip_cost_bps,
                        net_rr_after_cost=_net_rr(entry, stop, target, is_long, round_trip_cost_bps),
                        sl_atr_mult=1.8,
                        trail_atr_mult=3.0,
                        atr_4h=round(atr_1h * 2.0, precision),
                        recommended_execution_style="market_ioc",
                        evidence=shock_evidence,
                    ))
                    break
    return out


def evaluate_range_repricing_candidate(
    inst_id: str,
    name: str,
    bars_15m: Sequence[Sequence[Any]],
    as_of_ms: int,
    *,
    precision: int = 2,
    round_trip_cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS,
    include_range_repricing: bool = False,
) -> Optional[OpportunityCandidate]:
    """Evaluate 15m wide-range repricing setup (shadow-gated by default per empirical study)."""
    if not bars_15m or not as_of_ms:
        return None
    closed = closed_range_bars(bars_15m, as_of_ms=as_of_ms)
    setup = build_range_setup(closed, as_of_ms=as_of_ms)
    if not setup:
        return None
    direction = setup["action"]
    is_long = direction == "BUY_LONG"
    entry = round(float(closed[-1][4]), precision)
    midpoint = round(float(setup["midpoint"]), precision)
    extreme = float(setup["wick_extreme"])
    buf = max(1e-8, (float(setup["high"]) - float(setup["low"])) * 0.05)
    stop = round(extreme - buf if is_long else extreme + buf, precision)
    if not ((is_long and stop < entry < midpoint) or (not is_long and midpoint < entry < stop)):
        return None
    gross_bps, net_bps = _edge_bps(entry, midpoint, is_long, round_trip_cost_bps)
    return OpportunityCandidate(
        inst_id=inst_id,
        name=name,
        playbook="wide_range_repricing",
        direction=direction,
        timeframe="15m",
        structure_state="RANGE_FAILED_BREAK",
        entry_price=entry,
        invalidation_price=stop,
        target_price=midpoint,
        hold_horizon_hours=4.0,
        expected_gross_edge_bps=gross_bps,
        expected_net_edge_bps=net_bps,
        confidence=62.0,
        shadow_only=not include_range_repricing,
        cost_bps=round_trip_cost_bps,
        net_rr_after_cost=_net_rr(entry, stop, midpoint, is_long, round_trip_cost_bps),
        sl_atr_mult=1.5,
        trail_atr_mult=2.0,
        recommended_execution_style="post_only_maker",
        evidence={
            "range_low": setup["low"],
            "range_high": setup["high"],
            "midpoint": midpoint,
            "confirmed_ms": setup["confirmed_ms"],
        },
    )


def resolve_position_side(position: Dict[str, Any]) -> str:
    """Net positions use signed quantity. Never guess a side from zero or missing data."""
    for field in ("posSide", "pos_side", "side"):
        side = str(position.get(field) or "").strip().lower()
        if side in {"long", "short"}:
            return side
    signed = position.get("size_signed")
    if signed is None:
        signed = position.get("pos")
    try:
        size = Decimal(str(signed))
    except InvalidOperation:
        return ""
    if not size.is_finite() or not size:
        return ""
    return "long" if size > 0 else "short"


def evaluate_position_reeval(
    position: Dict[str, Any],
    bundle: OpportunityBundle,
    *,
    round_trip_cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS,
) -> PositionReevalObject:
    """Re-evaluate an open position against its entry thesis and opposite-side candidates.

    Strictly separates thesis-invalidated exit from any reverse-entry candidate so both
    decisions carry independent post-cost expected value.
    """
    inst_id = str(position.get("instId") or "")
    pos_side = resolve_position_side(position)
    is_long = pos_side == "long"
    entry_playbook = str(position.get("entry_playbook") or position.get("dual_engine_setup") or "S4_DONCHIAN_BREAKOUT")
    entry_regime = str(position.get("entry_regime") or position.get("market_regime") or "UNKNOWN")
    current_regime = str(position.get("current_regime") or position.get("market_regime") or entry_regime)
    mark_px = _sf(position.get("markPx") or position.get("mark_price"))
    sl_px = _sf(position.get("trailingStopPx") or position.get("initialStopPx") or position.get("initial_sl_px"))
    tp_px = _sf(position.get("takeProfitPx") or position.get("take_profit_price"))

    invalidation_triggered = False
    if pos_side and mark_px > 0 and sl_px > 0:
        invalidation_triggered = (is_long and mark_px <= sl_px) or (not is_long and mark_px >= sl_px)

    opposite_dir = "SELL_SHORT" if is_long else "BUY_LONG"
    same_dir = "BUY_LONG" if is_long else "SELL_SHORT"
    opp_cands = [
        c for c in bundle.candidates
        if pos_side and c.inst_id == inst_id and c.direction == opposite_dir and not c.shadow_only
    ]
    same_cands = [
        c for c in bundle.candidates
        if pos_side and c.inst_id == inst_id and c.direction == same_dir and not c.shadow_only
    ]

    hold_value_bps = 0.0
    if pos_side and mark_px > 0 and tp_px > 0:
        _, hold_value_bps = _edge_bps(mark_px, tp_px, is_long, round_trip_cost_bps * 0.5)
    elif same_cands:
        hold_value_bps = max(c.expected_net_edge_bps for c in same_cands)

    best_opp = max(opp_cands, key=lambda c: c.expected_net_edge_bps) if opp_cands else None
    from astra_backend.market_data.snapshot_schema import normalize_regime_direction

    tm_cur = position.get("trend_momentum") if isinstance(position.get("trend_momentum"), dict) else {}
    entry_dir = normalize_regime_direction(
        entry_regime,
        macro_4h_regime=position.get("entry_macro_4h_regime"),
    )
    current_dir = normalize_regime_direction(
        current_regime,
        macro_4h_regime=position.get("macro_4h_regime") or tm_cur.get("macro_4h_regime"),
        trend_4h=position.get("trend_4h"),
    )
    regime_flipped = (
        (entry_dir == "BULL" and current_dir == "BEAR")
        or (entry_dir == "BEAR" and current_dir == "BULL")
    )
    thesis_intact = not invalidation_triggered and not (regime_flipped and best_opp is not None)

    exit_value_bps = round(-0.5 * round_trip_cost_bps, 2) if thesis_intact else round(max(0.0, -hold_value_bps) - 0.5 * round_trip_cost_bps, 2)
    reverse_payload: Optional[Dict[str, Any]] = None
    recommended = "HOLD"
    reason = "Entry thesis remains intact"

    if not thesis_intact:
        recommended = "CLOSE_THESIS_INVALIDATED"
        reason = "Invalidation breached or macro regime flipped against entry thesis"
        if best_opp is not None and best_opp.expected_net_edge_bps > round_trip_cost_bps:
            reverse_payload = best_opp.to_dict()
            recommended = "REVERSE_AFTER_CLOSE"
            reason = f"Close invalidated thesis first, then evaluate {best_opp.playbook} ({best_opp.expected_net_edge_bps} bps net)"

    return PositionReevalObject(
        inst_id=inst_id,
        pos_side=pos_side,
        entry_playbook=entry_playbook,
        entry_regime=entry_regime,
        current_regime=current_regime,
        thesis_intact=thesis_intact,
        invalidation_triggered=invalidation_triggered,
        hold_value_bps=round(hold_value_bps, 2),
        exit_value_bps=exit_value_bps,
        recommended_action=recommended,
        reverse_candidate=reverse_payload,
        reason=reason,
    )


def build_opportunity_bundle(
    packages: Sequence[Dict[str, Any]],
    *,
    rules: Optional[Dict[str, Any]] = None,
    min_net_rr: float = 1.6,
    max_gross_rr: float = 2.8,
    entry_policy: str = "original",
    as_of_ms: Optional[int] = None,
    round_trip_cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS,
    include_range_repricing: bool = False,
    allow_experimental: bool = False,
    open_positions: Optional[Sequence[Dict[str, Any]]] = None,
    playbook_policy: Optional[Dict[str, Dict[str, Any]]] = None,
    cost_bps_by_symbol: Optional[Dict[str, float]] = None,
) -> OpportunityBundle:
    """Assemble multi-timeframe OpportunityBundle and PositionReevalObjects from closed bars."""
    _, triggered, btc = evaluate_rule_pool(
        list(packages), rules, min_net_rr=min_net_rr, max_gross_rr=max_gross_rr, entry_policy=entry_policy,
    )
    active_cands: List[OpportunityCandidate] = []
    shadow_cands: List[OpportunityCandidate] = []
    pkg_by_id = {str(p.get("instId") or ""): p for p in packages if isinstance(p, dict) and p.get("instId")}

    def _route_candidate(cand: OpportunityCandidate, pkg: Dict[str, Any]) -> None:
        pb_cfg = (playbook_policy or {}).get(cand.playbook) if isinstance(playbook_policy, dict) else None
        if isinstance(pb_cfg, dict):
            if pb_cfg.get("disabled"):
                return
            if "shadow_only" in pb_cfg:
                cand.shadow_only = bool(pb_cfg["shadow_only"])
        cand.spread_bps = _pkg_spread_bps(pkg)
        cand.btc_beta = _pkg_btc_beta(pkg)
        (shadow_cands if cand.shadow_only else active_cands).append(cand)

    from astra_backend.brain.intraday import PLAYBOOK as reclaim, reclaim_signal

    reclaim_policy = (playbook_policy or {}).get(reclaim)
    if as_of_ms and reclaim_policy and not reclaim_policy.get("disabled"):
        triggered = list(triggered)
        for pkg in pkg_by_id.values():
            signal = reclaim_signal(pkg, as_of_ms)
            if signal:
                triggered.append(signal)
    for sig in triggered:
        inst_id = str(sig.get("instId") or "")
        pkg = pkg_by_id.get(inst_id, {})
        sym_cost = float((cost_bps_by_symbol or {}).get(inst_id, round_trip_cost_bps))
        entry = _sf(sig.get("entry_price"))
        stop = _sf(sig.get("stop_loss_price"))
        target = _sf(sig.get("take_profit_price"))
        is_long = sig.get("action") == "BUY_LONG"
        gross_bps, net_bps = _edge_bps(entry, target, is_long, sym_cost)
        pb = str(sig.get("setup_type") or "S4_DONCHIAN_BREAKOUT")
        spread_bps = _pkg_spread_bps(pkg)
        exec_style = "pullback_limit" if pb == "S5_TREND_PULLBACK" else ("post_only_maker" if spread_bps <= 4.0 else "market_ioc")
        if pb == reclaim:
            exec_style = "market_ioc"
        _route_candidate(
            OpportunityCandidate(
                inst_id=inst_id,
                name=str(sig.get("name") or _canonical_base(inst_id)),
                playbook=pb,
                direction=str(sig.get("action") or "WAIT"),
                timeframe="15m" if pb == reclaim else "4h",
                structure_state="VWAP_RECLAIM" if pb == reclaim else "MACRO_TREND_CONFIRMED",
                entry_price=entry,
                invalidation_price=stop,
                target_price=target,
                hold_horizon_hours=3 if pb == reclaim else 48.0,
                expected_gross_edge_bps=gross_bps,
                expected_net_edge_bps=net_bps,
                confidence=_sf(sig.get("confidence"), 80.0),
                shadow_only=False,
                cost_bps=sym_cost,
                net_rr_after_cost=_net_rr(entry, stop, target, is_long, sym_cost),
                sl_atr_mult=_sf(sig.get("sl_atr_mult"), 2.5),
                trail_atr_mult=_sf(sig.get("trail_atr_mult"), 3.0),
                atr_4h=_sf(sig.get("atr_4h"), 0.0),
                initial_tp=sig.get("initial_tp") if isinstance(sig.get("initial_tp"), dict) else None,
                initial_tp_plan=sig.get("initial_tp_plan") if isinstance(sig.get("initial_tp_plan"), dict) else None,
                spread_bps=spread_bps,
                recommended_execution_style=exec_style,
                btc_beta=_pkg_btc_beta(pkg),
                evidence={
                    **(sig.get("evidence") or {}),
                    "factor_evidence": sig.get("factor_evidence", ""),
                    "atr_4h": sig.get("atr_4h"),
                    "summary_reason": sig.get("summary_reason", ""),
                },
            ),
            pkg,
        )

    for pkg in packages:
        inst_id = str(pkg.get("instId") or "")
        name = str(pkg.get("name") or _canonical_base(inst_id))
        price = _sf(pkg.get("price"))
        precision = int(pkg.get("precision") or 2)
        sym_cost = float((cost_bps_by_symbol or {}).get(inst_id, round_trip_cost_bps))
        bars_15m = pkg.get("range_bars_15m") or pkg.get("bars_15m") or ()
        bars_1h = pkg.get("bars_1h") or pkg.get("candles_1h") or ()
        if not bars_1h and bars_15m:
            bars_1h = aggregate_15m_to_1h(bars_15m, as_of_ms=as_of_ms)
        if bars_1h and price > 0:
            for cand in evaluate_1h_shock_candidates(
                inst_id, name, bars_1h, price, precision=precision,
                round_trip_cost_bps=sym_cost, allow_experimental=allow_experimental,
            ):
                _route_candidate(cand, pkg)

        if bars_15m and as_of_ms:
            rcand = evaluate_range_repricing_candidate(
                inst_id, name, bars_15m, as_of_ms, precision=precision,
                round_trip_cost_bps=sym_cost, include_range_repricing=include_range_repricing,
            )
            if rcand is not None:
                _route_candidate(rcand, pkg)

    active_cands.sort(key=lambda c: (-c.expected_net_edge_bps, -c.confidence))
    shadow_cands.sort(key=lambda c: (-c.expected_net_edge_bps, -c.confidence))
    bundle = OpportunityBundle(
        as_of_ms=as_of_ms,
        candidates=active_cands,
        shadow_candidates=shadow_cands,
        btc_ret_14d_pct=btc,
        round_trip_cost_bps=round_trip_cost_bps,
    )
    if open_positions:
        bundle.reevals = [
            evaluate_position_reeval(pos, bundle, round_trip_cost_bps=round_trip_cost_bps)
            for pos in open_positions
        ]
    return bundle


def evaluate_oos_and_cross_venue_costs(
    window_trades: Sequence[Dict[str, Any]],
    *,
    venue_cost_bps: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute rolling OOS net expectancy by playbook and cross-venue fee/slippage schedule."""
    costs = venue_cost_bps or {
        "okx": 14.0,
        "gate": 16.0,
        "binance": 12.0,
    }
    by_playbook: Dict[str, Dict[str, Any]] = {}
    for row in window_trades:
        pb = str(row.get("playbook") or "unknown")
        gross = _sf(row.get("gross_bps"))
        win_label = str(row.get("window") or "default")
        bucket = by_playbook.setdefault(pb, {"count": 0, "windows": set(), "gross_bps_list": []})
        bucket["count"] += 1
        bucket["windows"].add(win_label)
        bucket["gross_bps_list"].append(gross)

    report: Dict[str, Any] = {}
    for pb, b in by_playbook.items():
        n = b["count"]
        mean_gross = sum(b["gross_bps_list"]) / n if n else 0.0
        venue_net = {
            v: round(mean_gross - cost, 2)
            for v, cost in costs.items()
        }
        positive_all_venues = all(val > 0 for val in venue_net.values())
        report[pb] = {
            "trades": n,
            "windows": sorted(b["windows"]),
            "mean_gross_bps": round(mean_gross, 2),
            "venue_mean_net_bps": venue_net,
            "promote_eligible": n >= 20 and positive_all_venues,
        }
    return report
