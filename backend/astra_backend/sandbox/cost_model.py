"""Execution cost calibration model (per-symbol & per-order-mode fee/slippage).

Calibrates realistic maker/taker fees and entry/stop slippage from historical
TraceStore fills (`order_intents` + `position_lifecycle`) with strict
fail-closed fallback to conservative defaults when sample counts are low.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import math
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence

from astra_backend.exchanges.base import canonical_base

DEFAULT_MAKER_FEE = 0.0002
DEFAULT_TAKER_FEE = 0.0005
DEFAULT_SLIPPAGE = 0.0002
DEFAULT_STOP_SLIPPAGE = 0.0003
DEFAULT_MIN_SAMPLES = 5

_MIN_FEE_RATE = 0.00005   # 0.5 bps floor to prevent zero-fee demo artifacts
_MAX_FEE_RATE = 0.00200   # 20 bps cap
_MIN_SLIP_RATE = 0.00005  # 0.5 bps floor
_MAX_SLIP_RATE = 0.00500  # 50 bps cap


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _percentile(values: Sequence[float], q: float) -> float:
    """Deterministic linear-interpolated percentile on a non-empty sequence."""
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = _clamp(q, 0.0, 1.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass(frozen=True)
class ExecutionCostProfile:
    maker_fee: float = DEFAULT_MAKER_FEE
    taker_fee: float = DEFAULT_TAKER_FEE
    slippage: float = DEFAULT_SLIPPAGE
    stop_slippage: float = DEFAULT_STOP_SLIPPAGE
    sample_count: int = 0
    favorable_fill_count: int = 0
    raw_median_slippage_bps: Optional[float] = None
    source: str = "default"  # "default" | "calibrated"

    @property
    def maker_fee_bps(self) -> float:
        return float(self.maker_fee) * 10_000.0

    @property
    def taker_fee_bps(self) -> float:
        return float(self.taker_fee) * 10_000.0

    @property
    def slippage_bps(self) -> float:
        return float(self.slippage) * 10_000.0

    @property
    def stop_slippage_bps(self) -> float:
        return float(self.stop_slippage) * 10_000.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "maker_fee": round(self.maker_fee, 6),
            "taker_fee": round(self.taker_fee, 6),
            "slippage": round(self.slippage, 6),
            "stop_slippage": round(self.stop_slippage, 6),
            "maker_fee_bps": round(self.maker_fee_bps, 2),
            "taker_fee_bps": round(self.taker_fee_bps, 2),
            "slippage_bps": round(self.slippage_bps, 2),
            "stop_slippage_bps": round(self.stop_slippage_bps, 2),
            "sample_count": int(self.sample_count),
            "favorable_fill_count": int(self.favorable_fill_count),
            "raw_median_slippage_bps": self.raw_median_slippage_bps,
            "source": self.source,
        }


@dataclass
class ExecutionCostModel:
    """Symbol-aware execution cost container with conservative default fallback."""

    default_profile: ExecutionCostProfile = field(default_factory=ExecutionCostProfile)
    per_symbol: Dict[str, ExecutionCostProfile] = field(default_factory=dict)
    source: str = "default"  # "default" | "calibrated" | "mixed"
    min_samples_per_symbol: int = DEFAULT_MIN_SAMPLES
    total_samples: int = 0

    @property
    def by_symbol(self) -> Dict[str, ExecutionCostProfile]:
        """Backward-compatible alias for ``per_symbol``."""
        return self.per_symbol

    def round_trip_cost_bps_by_symbol(self) -> Dict[str, float]:
        """Return round-trip calibrated cost in bps ``(taker_fee_bps + slippage_bps) * 2`` per symbol."""
        return {
            sym: round((prof.taker_fee_bps + prof.slippage_bps) * 2.0, 4)
            for sym, prof in (self.per_symbol or {}).items()
        }

    def for_symbol(self, symbol: str) -> ExecutionCostProfile:
        base = canonical_base(symbol)
        return self.per_symbol.get(base, self.default_profile)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "min_samples_per_symbol": int(self.min_samples_per_symbol),
            "total_samples": int(self.total_samples),
            "default": self.default_profile.to_dict(),
            "per_symbol": {k: v.to_dict() for k, v in sorted(self.per_symbol.items())},
        }


def _finite_pos(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _finite_signed(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _finite_nonzero_abs(value: Any) -> Optional[float]:
    num = _finite_signed(value)
    if num is None or num == 0.0:
        return None
    return abs(num)


def _is_maker_order_type(order_type: Any) -> bool:
    ot = str(order_type or "").strip().lower()
    return ot in {"limit", "post_only", "maker"}


def _is_stop_exit(close_cause: Any, close_reason: Any) -> bool:
    text = f"{close_cause or ''} {close_reason or ''}".upper()
    return any(tok in text for tok in ("STOP_LOSS", "SL", "LIQUIDAT", "STOP"))


def calibrate_cost_model_from_records(
    order_rows: Iterable[Dict[str, Any]],
    position_rows: Iterable[Dict[str, Any]] = (),
    *,
    min_samples_per_symbol: int = DEFAULT_MIN_SAMPLES,
    default_maker_fee: float = DEFAULT_MAKER_FEE,
    default_taker_fee: float = DEFAULT_TAKER_FEE,
    default_slippage: float = DEFAULT_SLIPPAGE,
    default_stop_slippage: Optional[float] = None,
    ct_val_by_base: Optional[Dict[str, float]] = None,
) -> ExecutionCostModel:
    """Fit per-symbol maker/taker fees and entry/stop slippage from realized fill records."""
    base_stop_slip = (
        float(default_stop_slippage)
        if default_stop_slippage is not None
        else max(float(default_slippage), DEFAULT_STOP_SLIPPAGE)
    )
    default_prof = ExecutionCostProfile(
        maker_fee=float(default_maker_fee),
        taker_fee=float(default_taker_fee),
        slippage=float(default_slippage),
        stop_slippage=base_stop_slip,
        sample_count=0,
        source="default",
    )

    maker_fees: Dict[str, List[float]] = defaultdict(list)
    taker_fees: Dict[str, List[float]] = defaultdict(list)
    entry_slips: Dict[str, List[float]] = defaultdict(list)
    raw_entry_slips_bps: Dict[str, List[float]] = defaultdict(list)
    favorable_fills: Dict[str, int] = defaultdict(int)
    stop_slips: Dict[str, List[float]] = defaultdict(list)
    sample_counts: Dict[str, int] = defaultdict(int)
    ct_map = {canonical_base(k): float(v) for k, v in (ct_val_by_base or {}).items() if _finite_pos(v)}

    total_samples = 0
    for row in order_rows or ():
        if not isinstance(row, dict):
            continue
        state = str(row.get("state") or "filled").strip().lower()
        if state not in {"filled", "partially_filled"}:
            continue
        inst = str(row.get("inst_id") or row.get("instId") or row.get("symbol") or "").strip()
        if not inst:
            continue
        base = canonical_base(inst)
        counted = False

        # Preserve full slippage distribution: negative slippage_bps = favorable price improvement;
        # clamp favorable fills to 0.0 (rather than dropping them) so p65 is not upward-biased.
        slip_bps = _finite_signed(row.get("slippage_bps"))
        if slip_bps is not None:
            raw_entry_slips_bps[base].append(slip_bps)
            if slip_bps < 0.0:
                favorable_fills[base] += 1
            entry_slips[base].append(max(0.0, slip_bps) / 10_000.0)
            counted = True

        fill_px = _finite_pos(row.get("fill_px"))
        filled_sz = _finite_pos(row.get("filled_sz"))
        # OKX V5 / Gate return paid fees as negative numbers (e.g. -0.42 USDT); use abs(fee_usdt).
        fee_usdt = _finite_nonzero_abs(row.get("fee_usdt"))
        if fill_px is not None and filled_sz is not None and fee_usdt is not None:
            ct_val = _finite_pos(row.get("ct_val")) or ct_map.get(base, 1.0)
            notional = fill_px * filled_sz * ct_val
            if notional > 0:
                rate = fee_usdt / notional
                if _MIN_FEE_RATE <= rate <= _MAX_FEE_RATE:
                    if _is_maker_order_type(row.get("order_type")):
                        maker_fees[base].append(rate)
                    else:
                        taker_fees[base].append(rate)
                    counted = True

        if counted:
            sample_counts[base] += 1
            total_samples += 1

    for pos in position_rows or ():
        if not isinstance(pos, dict):
            continue
        inst = str(pos.get("inst_id") or pos.get("instId") or pos.get("symbol") or "").strip()
        if not inst:
            continue
        base = canonical_base(inst)
        counted = False

        ent_slip = _finite_signed(pos.get("entry_slippage_bps"))
        if ent_slip is not None:
            raw_entry_slips_bps[base].append(ent_slip)
            if ent_slip < 0.0:
                favorable_fills[base] += 1
            entry_slips[base].append(max(0.0, ent_slip) / 10_000.0)
            counted = True

        ext_slip = _finite_signed(pos.get("exit_slippage_bps"))
        if ext_slip is not None:
            if _is_stop_exit(pos.get("close_cause"), pos.get("close_reason")):
                stop_slips[base].append(max(0.0, ext_slip) / 10_000.0)
            else:
                raw_entry_slips_bps[base].append(ext_slip)
                if ext_slip < 0.0:
                    favorable_fills[base] += 1
                entry_slips[base].append(max(0.0, ext_slip) / 10_000.0)
            counted = True

        if counted:
            sample_counts[base] += 1
            total_samples += 1

    min_n = max(1, int(min_samples_per_symbol))
    per_symbol: Dict[str, ExecutionCostProfile] = {}

    for base, n in sorted(sample_counts.items()):
        if n < min_n:
            continue
        m_fee = (
            _clamp(median(maker_fees[base]), max(_MIN_FEE_RATE, default_maker_fee * 0.5), _MAX_FEE_RATE)
            if len(maker_fees[base]) >= min(3, min_n)
            else default_prof.maker_fee
        )
        t_fee = (
            _clamp(median(taker_fees[base]), max(_MIN_FEE_RATE, default_taker_fee * 0.5), _MAX_FEE_RATE)
            if len(taker_fees[base]) >= min(3, min_n)
            else default_prof.taker_fee
        )
        # Ensure taker_fee >= maker_fee
        t_fee = max(t_fee, m_fee)

        # Conservative 65th percentile for slippage (prevents under-estimating market impact)
        if entry_slips[base]:
            slip = _clamp(_percentile(entry_slips[base], 0.65), _MIN_SLIP_RATE, _MAX_SLIP_RATE)
        else:
            slip = default_prof.slippage

        if len(stop_slips[base]) >= min(3, min_n):
            stop_slip = _clamp(_percentile(stop_slips[base], 0.70), slip, _MAX_SLIP_RATE)
        else:
            stop_slip = _clamp(max(slip * 1.5, base_stop_slip), slip, _MAX_SLIP_RATE)

        per_symbol[base] = ExecutionCostProfile(
            maker_fee=round(m_fee, 6),
            taker_fee=round(t_fee, 6),
            slippage=round(slip, 6),
            stop_slippage=round(stop_slip, 6),
            sample_count=n,
            favorable_fill_count=int(favorable_fills.get(base, 0)),
            raw_median_slippage_bps=round(median(raw_entry_slips_bps[base]), 2) if raw_entry_slips_bps[base] else None,
            source="calibrated",
        )

    # Global fallback stays conservative default; source reflects whether any symbol calibrated
    if not per_symbol:
        model_source = "default"
    else:
        model_source = "calibrated"

    return ExecutionCostModel(
        default_profile=default_prof,
        per_symbol=per_symbol,
        source=model_source,
        min_samples_per_symbol=min_n,
        total_samples=total_samples,
    )


def calibrate_cost_model_from_trace(
    trace_store: Any = None,
    *,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    min_samples_per_symbol: int = DEFAULT_MIN_SAMPLES,
    default_maker_fee: float = DEFAULT_MAKER_FEE,
    default_taker_fee: float = DEFAULT_TAKER_FEE,
    default_slippage: float = DEFAULT_SLIPPAGE,
    default_stop_slippage: Optional[float] = None,
    ct_val_by_base: Optional[Dict[str, float]] = None,
    limit: int = 2000,
) -> ExecutionCostModel:
    """Query TraceStore (fail-soft) and build a calibrated ExecutionCostModel."""
    try:
        if trace_store is None:
            from astra_backend.trace_store import get_trace_store

            trace_store = get_trace_store()
        clauses = ["state IN ('filled', 'partially_filled')"]
        params: List[Any] = []
        if venue:
            clauses.append("venue = ?")
            params.append(str(venue))
        if environment:
            clauses.append("environment = ?")
            params.append(str(environment))
        where_ord = "WHERE " + " AND ".join(clauses)
        params.append(max(1, int(limit)))

        pos_clauses = ["state = 'closed'"]
        pos_params: List[Any] = []
        if venue:
            pos_clauses.append("venue = ?")
            pos_params.append(str(venue))
        if environment:
            pos_clauses.append("environment = ?")
            pos_params.append(str(environment))
        where_pos = "WHERE " + " AND ".join(pos_clauses)
        pos_params.append(max(1, int(limit)))

        with trace_store._lock:
            conn = trace_store._connect()
            try:
                ord_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT inst_id, order_type, fill_px, filled_sz, fee_usdt, slippage_bps, state "
                        f"FROM order_intents {where_ord} ORDER BY updated_ms DESC LIMIT ?",
                        params,
                    ).fetchall()
                ]
                pos_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT inst_id, close_cause, close_reason, entry_slippage_bps, exit_slippage_bps "
                        f"FROM position_lifecycle {where_pos} ORDER BY close_ts_ms DESC LIMIT ?",
                        pos_params,
                    ).fetchall()
                ]
            finally:
                conn.close()
    except Exception:
        ord_rows, pos_rows = [], []

    return calibrate_cost_model_from_records(
        ord_rows,
        pos_rows,
        min_samples_per_symbol=min_samples_per_symbol,
        default_maker_fee=default_maker_fee,
        default_taker_fee=default_taker_fee,
        default_slippage=default_slippage,
        default_stop_slippage=default_stop_slippage,
        ct_val_by_base=ct_val_by_base,
    )
