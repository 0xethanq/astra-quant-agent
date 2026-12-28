"""Local, paired exit sensitivity analysis. No exchange calls or trading writes."""

from collections import Counter
from decimal import Decimal as D
from pathlib import Path
import time

from astra_backend import trading_settings
from astra_backend.editions import active_venue
from astra_backend.sandbox.data_warehouse import CandleWarehouse
from astra_backend.trace_store import get_trace_store
from .diagnostics import _number, matches_symbol


def _r(value):
    return str(round(value, 5))


def _sample(pos):
    entry, stop, close = map(
        _number, (pos.get("open_px"), pos.get("initial_sl_px"), pos.get("close_px"))
    )
    side = {"long": 1, "short": -1}.get(str(pos.get("pos_side")).lower())
    start, end = pos.get("open_ts_ms"), pos.get("close_ts_ms")
    if (
        not side
        or not pos.get("inst_id")
        or not pos.get("position_uid")
        or not all(x and x > 0 for x in (entry, stop, close))
        or side * (entry - stop) <= 0
        or not isinstance(start, int)
        or not isinstance(end, int)
        or not 0 < start < end
    ):
        return None
    return dict(
        market=pos["inst_id"],
        position_uid=pos["position_uid"],
        side=side,
        entry=entry,
        risk=abs(entry - stop),
        close=close,
        start=start,
        end=end,
    )


def _simulate(p, bars, first, last, period, trigger, cost_bps):
    if not bars or len(bars) != (last - first) // period + 1:
        return None
    side, risk, entry = p["side"], p["risk"], p["entry"]
    cost = entry * cost_bps / 10000 / risk
    floor = entry * D(".003")
    actual = side * (p["close"] - entry) / risk
    peak = D(0)
    armed = gap = False
    exit_ms = None
    for index, bar in enumerate(bars):
        op, high, low, close = map(
            _number, (bar["open"], bar["high"], bar["low"], bar["close"])
        )
        if (
            bar["ts_ms"] != first + index * period
            or None in (op, high, low, close)
            or not 0 < low <= min(op, close) <= max(op, close) <= high
        ):
            return None
        favorable, adverse = (high, low) if side == 1 else (low, high)
        # Intrabar ordering is unknown. A new floor starts on the next bar.
        if armed and exit_ms is None and side * (adverse - entry) <= floor:
            opening = side * (op - entry)
            gap = opening < floor
            simulated = min(floor, opening) / risk
            simulated_peak = max(peak, opening / risk)
            exit_ms = bar["ts_ms"] + period
        peak = max(peak, side * (favorable - entry) / risk)
        armed = peak >= trigger and peak * risk > floor
    if exit_ms is None:
        simulated, simulated_peak = actual, peak
    return dict(
        position_uid=p["position_uid"],
        market=p["market"],
        start=p["start"],
        end=p["end"],
        exit_ms=exit_ms,
        gap=gap,
        cost=cost,
        actual=actual - cost,
        simulated=simulated - cost,
        actual_giveback=max(D(0), peak - actual),
        simulated_giveback=max(D(0), simulated_peak - simulated),
    )


def _stats(rows):
    if not rows:
        return None

    def path(key):
        equity = high = dd = giveback = D(0)
        for r in sorted(
            rows,
            key=lambda x: (x["exit_ms"] if key == "simulated" else None) or x["end"],
        ):
            equity += r[key]
            high = max(high, equity)
            dd = max(dd, high - equity)
            giveback += r[key + "_giveback"]
        return dict(net_r=_r(equity), max_drawdown_r=_r(dd), giveback_r=_r(giveback))

    return dict(
        n=len(rows),
        actual=path("actual"),
        simulated=path("simulated"),
        cost_r=_r(sum(x["cost"] for x in rows)),
        early_loss_r=_r(sum(max(D(0), x["actual"] - x["simulated"]) for x in rows)),
        changed=sum(bool(x["exit_ms"]) for x in rows),
        gaps=sum(x["gap"] for x in rows),
    )


def _cohort(warehouse, venue, samples, trigger, cost_bps):
    best = []
    source = None
    overflows = 0
    for bar, period in (("1m", 60000), ("15m", 900000)):
        for feed in (venue + "-mark", venue):
            windows = {
                uid: (
                    feed,
                    p["market"],
                    (p["start"] + period - 1) // period * period,
                    p["end"] // period * period - period,
                )
                for uid, p in samples.items()
            }
            try:
                history = warehouse.query_windows(bar, windows)
            except OverflowError:
                overflows += 1
                continue
            rows = []
            for uid, bars in history.items():
                _, _, first, last = windows[uid]
                row = _simulate(
                    samples[uid], bars, first, last, period, trigger, cost_bps
                )
                if row:
                    rows.append(row)
            if len(rows) > len(best):
                best, source = rows, dict(feed=feed, bar=bar)
            if len(best) == len(samples):
                return best, source, overflows
    return best, source, overflows


def replay_exit_protection(
    symbol="", limit=30, days=0, position_uid="", trigger_hundredths_r=85, cost_bps=12
):
    from scripts.okx_runtime import current_environment

    env, venue = current_environment(), active_venue()
    now = int(time.time())
    positions = get_trace_store().query_closed_positions(
        account_key=env.identity, venue=venue, environment=env.mode, limit=2000
    )
    selected = [
        p
        for p in positions
        if matches_symbol(p.get("inst_id"), symbol)
        and (not position_uid or p.get("position_uid") == position_uid)
        and (not days or (p.get("close_ts_ms") or 0) >= (now - days * 86400) * 1000)
    ][:limit]
    excluded = Counter()
    samples = {}
    for p in selected:
        if p.get("scale_in_count") or p.get("scale_out_phase"):
            excluded["scaled"] += 1
        elif sample := _sample(p):
            samples[sample["position_uid"]] = sample
        else:
            excluded["incomplete_position"] += 1
    trigger = D(trigger_hundredths_r) / 100
    db = trading_settings.config_path(Path(__file__).resolve().parents[2]).with_name(
        "candle_warehouse.db"
    )
    rows, source, overflows = [], None, 0
    if samples and db.is_file():
        rows, source, overflows = _cohort(
            CandleWarehouse(db, readonly=True), venue, samples, trigger, cost_bps
        )
    if len(samples) > len(rows):
        excluded["incomplete_bars" if db.is_file() else "missing_warehouse"] = len(
            samples
        ) - len(rows)
    rows.sort(key=lambda x: (x["start"], x["position_uid"]))
    split = len(rows) * 7 // 10 if len(rows) >= 5 else len(rows)
    holdout = rows[split:]
    train = [r for r in rows[:split] if not holdout or r["end"] <= holdout[0]["start"]]
    overlap = split - len(train)
    examples = sorted(
        train + holdout, key=lambda x: abs(x["actual"] - x["simulated"]), reverse=True
    )[:5]
    return dict(
        edition=venue,
        environment=env.mode,
        as_of_s=now,
        days=days,
        sampled=len(selected),
        source=source,
        trigger_r=str(trigger),
        floor_bps=30,
        cost_bps=cost_bps,
        excluded=dict(excluded),
        over_budget_sources=overflows,
        overlap_excluded=overlap,
        missing_pct=str(round(D(sum(excluded.values())) * 100 / len(selected), 2))
        if selected
        else None,
        in_sample=_stats(train),
        holdout=_stats(holdout),
        examples=[
            dict(
                position_uid=x["position_uid"],
                market=x["market"],
                actual_r=_r(x["actual"]),
                simulated_r=_r(x["simulated"]),
                exit_bar_end_ms=x["exit_ms"],
                gap=x["gap"],
            )
            for x in examples
        ],
        note="Offline sensitivity only. Complete interior candles, next-bar floor, gap at open. "
        "Equal round-trip cost per side of comparison, no funding. R sums and realized drawdown, not fills. "
        "Most covered single feed. Latest 2000 scoped closes searched. No validation claim without holdout.",
    )
