"""Replay closed trade minutes between shadow decisions, shared across candidates."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging

from astra_backend.shadow_rules import apply_lock
from astra_backend.editions import active_venue
from astra_backend.exchanges.base import canonical_base
from scripts.factors.closed_bars import select_closed_bars

_MINUTE_MS = 60_000
_MAX_MINUTES = 60
_log = logging.getLogger(__name__)


def _closed_bars(rows, start_ms, now_ms, interval_ms):
    bars = {}
    for row in select_closed_bars(rows, interval_ms=interval_ms, as_of_ms=now_ms):
        try:
            ts = int(row[0])
            prices = [Decimal(str(v)) for v in row[1:5]]
        except (InvalidOperation, ValueError, TypeError, OverflowError) as exc:
            _log.debug("Invalid shadow candle (%s)", type(exc).__name__)
            continue
        if ts < start_ms or ts % interval_ms or not all(p.is_finite() and p > 0 for p in prices):
            continue
        op, high, low, close = prices
        if not low <= min(op, close) <= max(op, close) <= high:
            continue
        bars[ts] = dict(ts_ms=ts + interval_ms - 1, end_ms=ts + interval_ms, open=str(op), high=str(high),
                        low=str(low), close=str(close))
    return bars


def has_snapshot_range(factor, now_ms):
    """The trader carries OHLC in closed range bars. These never prove a fill."""
    if (factor.get("high") or factor.get("high_15m")) and (factor.get("low") or factor.get("low_15m")):
        return True
    interval = 15 * _MINUTE_MS
    latest = (now_ms // interval - 1) * interval
    bars = _closed_bars(factor.get("range_bars_15m"), latest, now_ms, interval)
    return latest in bars


def _starts(last_ms, orders, positions):
    # A decision can land mid-minute. Once closed, that minute is usable only
    # for exposure that existed before its open, never for a newly placed order.
    boundary = last_ms // _MINUTE_MS * _MINUTE_MS
    starts = {}
    for items, field in ((orders, "created_time_ms"), (positions, "opened_ts_ms")):
        for item in items:
            since = item.get(field) or last_ms
            start = boundary if since < boundary else boundary + _MINUTE_MS
            base = item["base"]
            starts[base] = max(start, starts.get(base, 0))
    return starts


def _public_minutes(venue, iid, start, *, marks):
    if not marks:
        from scripts.market_data_service import fetch_candles
        return fetch_candles(iid, bar="1m", limit=_MAX_MINUTES + 2, timeout=3.0)
    from scripts.backtest.ingest_history import history_fetchers

    fetch, _, _ = history_fetchers(venue)
    return fetch(iid, bar="1m", cutoff_ms=start, mark=True, max_pages=1)


def load_trade_minutes(arms, symbols, now_ms, venue, warehouse, *, online=False, marks=False):
    """Read at most one hour of closed minutes per exposed instrument outside arm locks."""
    end_ms = now_ms // _MINUTE_MS * _MINUTE_MS
    earliest = end_ms - _MAX_MINUTES * _MINUTE_MS
    starts = {}
    for arm in arms:
        last = arm.get("last_step_at_ms")
        if not last:
            continue
        for base, start in _starts(last, arm["open_orders"], arm["open_positions"]).items():
            if earliest <= start < end_ms:
                starts[base] = min(starts.get(base, end_ms), start)
    by_symbol = {}
    for iid in dict.fromkeys(symbols):
        start = starts.get(canonical_base(iid))
        if not start or len(by_symbol) >= 8:
            continue
        bars = by_symbol[iid] = {}
        try:
            rows = warehouse.query_candles(venue + "-mark" if marks else venue, iid, "1m", start, end_ms - _MINUTE_MS, limit=_MAX_MINUTES)
            bars.update(_closed_bars(rows, start, now_ms, _MINUTE_MS))
        except Exception as exc:
            _log.warning("Shadow minute warehouse unavailable for %s (%s)", iid, type(exc).__name__)
        if online and venue == active_venue() and len(bars) < (end_ms - start) // _MINUTE_MS:
            try:
                rows = _public_minutes(venue, iid, start, marks=marks)
                for ts, bar in _closed_bars(rows, start, now_ms, _MINUTE_MS).items():
                    bars.setdefault(ts, bar)
            except Exception as exc:
                _log.warning("Shadow minute feed unavailable for %s (%s)", iid, type(exc).__name__)
    return by_symbol


def advance_shadow_market(adapter, session, now_ms, snapshot, minutes, *, marks=None):
    """Only consume continuous prefixes. Never reuse a decision bar's pre-order range."""
    state = session.get("adapter_state") or {}
    last = session.get("last_step_at_ms") or now_ms
    starts = _starts(last, (state.get("open_orders") or {}).values(), (state.get("positions") or {}).values())
    if not starts:
        adapter.step(snapshot)
        return False
    end = now_ms // _MINUTE_MS * _MINUTE_MS
    batches = {}
    missing = set(starts)
    for iid in snapshot:
        base = canonical_base(iid)
        start = starts.get(base)
        if start is None or end - start > _MAX_MINUTES * _MINUTE_MS:
            continue
        for ts in range(start, end, _MINUTE_MS):
            bar = minutes.get(iid, {}).get(ts)
            if not bar:
                break
            batches.setdefault(ts, {})[iid] = bar
        else:
            missing.discard(base)
    for ts in sorted(batches):
        if marks is None:
            adapter.step(batches[ts])
            continue
        batch = batches[ts]
        observed = {iid: marks[iid][ts] for iid in batch if ts in marks.get(iid, {})}
        if len(observed) != len(batch):
            missing.update(canonical_base(iid) for iid in batch if iid not in observed)
            session["mark_gaps"] = session.get("mark_gaps", 0) + 1
        adapter.step(batch, mark_snapshot=observed)
        # No retroactive stop: this close can only protect subsequent minutes.
        apply_lock(adapter, session, observed, ts + _MINUTE_MS)
    session["minute_bars_replayed"] = session.get("minute_bars_replayed", 0) + sum(map(len, batches.values()))
    if missing:
        session["minute_gaps"] = session.get("minute_gaps", 0) + 1
    adapter.step({iid: dict(c, open=c["close"], high=c["close"], low=c["close"]) for iid, c in snapshot.items()})
    return bool(missing)
