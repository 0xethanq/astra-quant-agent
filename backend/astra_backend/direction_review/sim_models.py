"""Data models, smart-routing parity, and portfolio cooldown helpers for archived-plan simulation."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

_ZERO = Decimal("0")
_ONE = Decimal("1")


def _dec(val: Any, default: Decimal = _ZERO) -> Decimal:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = Decimal(str(val))
        return out if out.is_finite() else default
    except (ArithmeticError, ValueError):
        return default


@dataclass(frozen=True)
class ArmSpec:
    name: str
    direction_pause: bool = False
    release_bars: int = 2
    forbid_pullback_ioc: bool = False
    strict_limit_fill: bool = True
    adverse_conflict_first: bool = True
    slippage_mult: Decimal = Decimal("1")
    delay_minutes: int = 0
    passive_distance: str | None = None


DEFAULT_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec(name="A"),
    ArmSpec(name="G1", direction_pause=True, release_bars=1),
    ArmSpec(name="G2", direction_pause=True, release_bars=2),
    ArmSpec(name="E", forbid_pullback_ioc=True),
    ArmSpec(name="G1+E", direction_pause=True, release_bars=1, forbid_pullback_ioc=True),
    ArmSpec(name="G2+E", direction_pause=True, release_bars=2, forbid_pullback_ioc=True),
)


@dataclass
class SimOrder:
    order_id: str
    cycle_id: str
    decision_ms: int
    active_from_ms: int
    expires_ms: int
    symbol: str
    inst_id: str
    side: str
    order_type: str  # "ioc" | "post_only" | "limit"
    requested_style: str
    planned_px: Decimal
    stop_px: Decimal
    tp_px: Decimal
    atr: Decimal
    risk_weight_r: Decimal
    leverage: Decimal
    group: str
    confidence: Decimal
    strategy_version_id: str
    e_demoted: bool = False


@dataclass
class SimPosition:
    position_id: str
    cycle_id: str
    decision_ms: int
    opened_ms: int
    symbol: str
    inst_id: str
    side: str
    order_type: str
    requested_style: str
    entry_px: Decimal
    qty: Decimal
    remaining_qty: Decimal
    initial_stop_px: Decimal
    stop_px: Decimal
    tp1_px: Decimal
    tp2_px: Decimal
    atr: Decimal
    leverage: Decimal
    margin_locked: Decimal
    risk_usdt: Decimal
    entry_fee: Decimal
    funding_pnl: Decimal = _ZERO
    realized_gross: Decimal = _ZERO
    realized_fees: Decimal = _ZERO
    tp1_done: bool = False
    group: str = "none"
    e_demoted: bool = False
    post_stop_reentry: bool = False


@dataclass
class SimTrade:
    position_id: str
    cycle_id: str
    decision_ms: int
    opened_ms: int
    closed_ms: int
    symbol: str
    side: str
    order_type: str
    requested_style: str
    entry_px: Decimal
    exit_px: Decimal
    gross_pnl: Decimal
    fees: Decimal
    funding_pnl: Decimal
    net_pnl: Decimal
    exit_reason: str
    group: str
    e_demoted: bool
    post_stop_reentry: bool
    decision_day_bjt: str
    decision_day_utc: str
    hold_ms: int


@dataclass
class ArmState:
    spec: ArmSpec
    initial_equity: Decimal
    cash: Decimal
    pauses: dict[tuple[str, str, str], Any] = field(default_factory=dict)
    open_orders: dict[str, SimOrder] = field(default_factory=dict)
    positions: dict[str, SimPosition] = field(default_factory=dict)
    trades: list[SimTrade] = field(default_factory=list)
    stops_by_side: dict[str, list[int]] = field(default_factory=lambda: {"long": [], "short": []})
    counts: Counter = field(default_factory=Counter)
    order_events: list[dict[str, Any]] = field(default_factory=list)
    equity_peak: Decimal = _ZERO
    max_drawdown_pct: Decimal = _ZERO
    seq: int = 0
    applied_funding: set[tuple[str, int]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.equity_peak = self.initial_equity


def cluster_waves(stamps_s: list[int], window_s: int = 900) -> list[int]:
    if not stamps_s:
        return []
    ordered = sorted(stamps_s)
    waves = [ordered[0]]
    for ts in ordered[1:]:
        if ts - waves[-1] > window_s:
            waves.append(ts)
        else:
            waves[-1] = ts
    return waves


def portfolio_pause_reason(stops_by_side: dict[str, list[int]], side: str, now_s: int) -> str:
    longs = [t for t in stops_by_side["long"] if 0 <= now_s - t < 43200]
    shorts = [t for t in stops_by_side["short"] if 0 <= now_s - t < 43200]
    all_waves = cluster_waves(longs + shorts, 900)
    for a, c in zip(all_waves, all_waves[2:]):
        if c - a <= 21600 and now_s - c < 21600:
            return "portfolio_three_stop_waves"
    side_waves = cluster_waves(longs if side == "long" else shorts, 900)
    for a, b in zip(side_waves, side_waves[1:]):
        if b - a <= 10800 and now_s - b < 10800:
            return "direction_two_stop_waves"
    if side_waves and now_s - side_waves[-1] < 3600:
        return "direction_stop_pause"
    return ""


def resolve_smart_mode_parity(
    style: str,
    *,
    planned_px: Decimal,
    market_px: Decimal,
    is_long: bool,
    confidence: Decimal,
    atr: Decimal,
    forbid_pullback_ioc: bool,
    breadth_opposed: bool,
) -> tuple[str, bool, str]:
    """Return (order_type_or_reject, e_demoted, reason) matching order_validation.py."""
    s = (style or "market_ioc").strip().lower()
    if s == "post_only_maker":
        return "post_only", False, "post_only_maker"
    if s == "market_ioc":
        return "ioc", False, "market_ioc"
    if market_px <= 0 or planned_px <= 0:
        return "limit", False, "missing_market_px"
    is_crossing = (is_long and planned_px >= market_px) or ((not is_long) and planned_px <= market_px)
    if forbid_pullback_ioc and breadth_opposed:
        if is_crossing:
            return "reject", True, "e_no_chase_crossing"
        return "post_only", True, "e_demoted_to_limit"
    dist = abs(planned_px - market_px) / market_px
    atr_pct = (atr / market_px) if atr > 0 else _ZERO
    eff_dist = max(Decimal("0.0025"), min(Decimal("0.005"), atr_pct * Decimal("0.25"))) if atr_pct > 0 else Decimal("0.0025")
    hi_conf_dist = max(Decimal("0.006"), eff_dist * Decimal("2"))
    if is_crossing or dist <= eff_dist or (confidence >= Decimal("76") and dist <= hi_conf_dist):
        return "ioc", False, "smart_pullback_to_ioc"
    return "post_only", False, "pullback_passive_limit"
