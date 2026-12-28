"""Pure, directional checks. A pass only returns control to the existing risk gates."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

CORE = ("BTC", "ETH", "SOL", "BNB")
SIDES = {"BUY_LONG": "long", "SELL_SHORT": "short"}
BAR_MS = 900_000
FOUR_HOURS = 16 * BAR_MS
_SWING = {"1H_SWING_BULL": "long", "1H_SWING_BEAR": "short", "1H_SWING_CHOP": "chop"}
_POSITION = {"ABOVE_VWAP": "long", "BELOW_VWAP": "short"}


def _bar_end(start, interval: int) -> int | None:
    if isinstance(start, str) and start.isascii() and start.isdigit() and len(start) <= 16:
        start = int(start)
    if type(start) is int and start > 0 and start % interval == 0:
        return start + interval
    return None


def trace_clock(packages: list, started_ms: int) -> dict:
    """Record input timestamps only. The independent factor feed can have another 4h close."""
    clocks = {}
    for package in packages:
        if not isinstance(package, dict) or not package.get("instId"):
            continue
        bars = package.get("bars_1h")
        last = bars[-1] if isinstance(bars, (tuple, list)) and bars else None
        start = last[0] if isinstance(last, (tuple, list)) and last else None
        clocks[package["instId"]] = {
            "prefetched": package.get("source") == "cached_prefetched_and_snapshot",
            "close_1h_ms": _bar_end(start, 4 * BAR_MS),
            "trend_close_4h_ms": _bar_end(package.get("trend_4h_bar_open_ms"), FOUR_HOURS),
        }
    return {"dispatch_started_ms": started_ms, "instruments": clocks}


def clock_status(clock: dict, cutoff: int) -> str:
    if not clock:
        return "legacy_unverified"
    for key, period in (("close_1h_ms", 4 * BAR_MS), ("trend_close_4h_ms", FOUR_HOURS)):
        value = clock.get(key)
        if type(value) is not int:
            return "missing_" + key
        if value > cutoff:
            return "future_" + key
        if value != cutoff // period * period:
            return "stale_" + key
    return "aligned"


@dataclass(frozen=True)
class Evidence:
    group: str
    opposed: int | None
    issue: str | None = None


def classify(pool: dict, symbol: str, side: str) -> Evidence:
    """Use the archived brain labels, never infer direction from execution regime."""
    if side not in SIDES.values() or symbol not in CORE:
        raise ValueError("unsupported direction or symbol")
    positions = []
    for name in CORE:
        row = pool.get(name)
        if not isinstance(row, dict) or row.get("data_quality") != "valid":
            return Evidence("unknown", None, "missing_or_invalid_market")
        factors = row.get("quant_factors") or {}
        profile = factors.get("volume_profile") if isinstance(factors, dict) else None
        value = profile.get("value_area_position") if isinstance(profile, dict) else None
        if value not in _POSITION:
            return Evidence("unknown", None, "unavailable_vwap")
        positions.append(_POSITION[value])
    swing = _SWING.get(pool[symbol].get("structure_1h"))
    if not swing:
        return Evidence("unknown", None, "unknown_1h_label")
    h = swing != "chop" and swing != side
    opposed = sum(value != side for value in positions)
    if opposed >= 3:
        return Evidence("both" if h else "breadth", opposed)
    return Evidence("1h" if h else "none", opposed)


def timing_issue(pool: dict, as_of_ms: int, completed_ms: int) -> str | None:
    """The archive stores the opening time of each confirmed 15m bar."""
    if completed_ms < as_of_ms:
        return "future_snapshot"
    if completed_ms // BAR_MS != as_of_ms // BAR_MS:
        return "new_close_during_decision"
    expected = as_of_ms // BAR_MS * BAR_MS
    for name in CORE:
        bars = pool.get(name, {}).get("closed_15m_evidence")
        if not isinstance(bars, list) or not bars:
            return "missing_15m"
        last = None
        for bar in bars:
            if not isinstance(bar, (list, tuple)) or len(bar) != 2:
                return "invalid_15m"
            start, close = bar
            if (type(start) is not int or start % BAR_MS or type(close) not in (int, Decimal)
                    or not Decimal(close).is_finite() or close <= 0):
                return "invalid_15m"
            if start + BAR_MS > expected:
                return "future_15m"
            if last is not None and start != last:
                return "discontinuous_15m"
            last = start + BAR_MS
        if last != expected:
            return "stale_15m"
    return None


@dataclass(frozen=True)
class VerifiedWatch:
    """Time bounds from an entry watch already checked for price, scope and stop history."""
    created_ms: int
    confirmed_ms: int
    valid_until_ms: int


@dataclass(frozen=True)
class Pause:
    """One strategy, account, instrument and side. Replay reconstructs this from the trace."""
    last_ms: int = -1
    since_ms: int | None = None
    clean_close_ms: int | None = None


def advance(
    prior: Pause, evidence: Evidence, *, completed_ms: int, issue: str | None,
    proposed: bool, watch: VerifiedWatch | None = None, release_bars: int = 2,
) -> tuple[Pause, str]:
    """A watch timestamp is accepted only from a separately verified, still valid guard.

    The fixed-plan replay never fabricates a watch. Backup release requires
    `release_bars` (1 or 2) distinct consecutive clean 15m closes after the pause.
    """
    if release_bars not in (1, 2):
        raise ValueError("release_bars must be 1 or 2")
    if completed_ms <= prior.last_ms:
        return prior, "duplicate_or_out_of_order"
    since = prior.since_ms
    current = completed_ms // BAR_MS * BAR_MS
    if evidence.issue or issue or evidence.group == "unknown":
        return Pause(completed_ms, since), "unavailable"
    if evidence.group == "both":
        if since is None and not proposed:
            return Pause(completed_ms), "no_intent"
        return Pause(completed_ms, since if since is not None else completed_ms), "wait_conflict"
    if since is None:
        return Pause(completed_ms), "baseline"
    if (watch is not None and since <= watch.created_ms < watch.confirmed_ms == current
            and completed_ms < watch.valid_until_ms <= current + BAR_MS):
        return Pause(completed_ms), "confirmed_recheck"
    if current <= since:
        return Pause(completed_ms, since), "wait_fresh_close"
    if release_bars == 1 or prior.clean_close_ms == current - BAR_MS:
        return Pause(completed_ms), "released_next_decision"
    return Pause(completed_ms, since, current), "wait_second_close"


def build_direction_evidence_token(
    pool: dict,
    symbol: str,
    side: str,
    *,
    as_of_ms: int,
    completed_ms: int,
    strategy_version_id: str = "",
    clock_issue: str | None = None,
) -> dict:
    """Build a serializable point-in-time direction evidence token for execution parity."""
    ev = classify(pool, symbol, side)
    t_issue = clock_issue or ("future_snapshot" if as_of_ms > completed_ms else timing_issue(pool, as_of_ms, completed_ms))
    valid_until_ms = (as_of_ms // BAR_MS + 1) * BAR_MS
    return {
        "symbol": symbol,
        "side": side,
        "group": ev.group,
        "opposed": ev.opposed,
        "breadth_opposed": ev.group in ("both", "breadth"),
        "h1_opposed": ev.group in ("both", "1h"),
        "issue": ev.issue or t_issue,
        "as_of_ms": int(as_of_ms),
        "completed_ms": int(completed_ms),
        "valid_until_ms": int(valid_until_ms),
        "strategy_version_id": str(strategy_version_id or ""),
        "evidence_version": f"{int(as_of_ms)}:{ev.group}:{ev.opposed if ev.opposed is not None else 'na'}",
    }
