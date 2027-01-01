"""Compare actual same-tick equity observations. Never interpolate missing trades or returns."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.shadow_runner import _read_session
from astra_backend.time_utils import BJ_TZ

DAY = 86_400_000


def record_baseline(directory: Path, primary_id, now_ms, equity, *, activation=None):
    if equity is None or not Decimal(str(equity)).is_finite() or Decimal(str(equity)) <= 0:
        return
    path = directory / "baseline.json"
    with file_lock(path):
        data = _read_session(path) or {}
        same_run = data.get("version_id") == primary_id and data.get("activation") == activation
        points = data.get("points", []) if same_run else []
        if points and points[-1]["ts_ms"] >= now_ms:
            return
        points.append({"ts_ms": now_ms, "equity": str(equity)})
        _atomic_write_json(path, {"version_id": primary_id, "activation": activation, "points": points[-4096:]})


def _stats(points):
    if len(points) < 2:
        return None
    initial = Decimal(str(points[0]["equity"]))
    if initial <= 0:
        return None
    peak = initial
    drawdown = Decimal(0)
    curve = []
    for point in points:
        value = Decimal(str(point["equity"]))
        peak = max(peak, value)
        drawdown = max(drawdown, 100 * (peak - value) / peak)
        curve.append([point["ts_ms"], float(round(100 * (value - initial) / initial, 4))])
    return {"return_pct": curve[-1][1], "drawdown_pct": float(round(drawdown, 2)),
            "curve": curve[:-1:max(1, len(curve) // 180)] + curve[-1:]}


def compare(directory, primary_id, sessions, *, window, now_ms, activation=None, simulated_id=None):
    baseline = _read_session(directory / "baseline.json") or {}
    cutoff = now_ms - {"24h": DAY, "7d": 7 * DAY, "30d": 30 * DAY, "common": 31 * DAY}[window]
    sources = {}
    # None identifies the built-in primary before the first explicit activation.
    if simulated_id:
        if simulated_id in sessions:
            sources["primary"] = [p for p in sessions[simulated_id]["equity_curve"] if "calls" in p]
    elif "version_id" in baseline and baseline["version_id"] == primary_id and baseline.get("activation") == activation:
        sources["primary"] = baseline.get("points", [])
    for key, session in sessions.items():
        if key == simulated_id:
            continue
        sources[key] = [p for p in session.get("equity_curve", [])
                        if p["ts_ms"] != session.get("started_at_ms") or "calls" in p]
    indexed = {}
    for key, series in sources.items():
        observed = [p for p in series if cutoff <= p["ts_ms"] <= now_ms]
        segment = observed[-1].get("segment") if observed else None
        indexed[key] = {p["ts_ms"]: p for p in observed if p.get("segment") == segment}
    populated = [set(series) for key, series in indexed.items() if key != "primary" and len(series) >= 2]
    shadow_ticks = set.intersection(*populated) if populated else set()
    primary_ticks = set(indexed.get("primary", {}))
    shared = shadow_ticks & primary_ticks
    # Keep historical shadow curves during a switch, without comparing them to a new run.
    if populated and len(shared) < 2:
        indexed.pop("primary", None)
        ticks = sorted(shadow_ticks)
    else:
        ticks = sorted(shared if populated else primary_ticks)
    rows = {}
    if len(ticks) >= 2:
        for key, series in indexed.items():
            if len(series) < 2:
                continue
            points = [series[ts] for ts in ticks]
            row = _stats(points)
            if not row:
                continue
            row["samples"] = len(points)
            for metric in ("due", "successful", "compared", "gaps", "events"):
                if metric in points[0] and metric in points[-1]:
                    row[metric] = points[-1][metric] - points[0][metric]
            rows[key] = row
            if key == "primary":
                row["equity_usdt"] = points[-1]["equity"]
                if not simulated_id:
                    continue
            trades = (sessions[simulated_id if key == "primary" else key].get("adapter_state") or {}).get("trades") or []
            pnl = [Decimal(str(tr["net_pnl"])) for tr in trades
                   if "net_pnl" in tr and ticks[0] < tr["ts_ms"] <= ticks[-1]]
            wins, losses = [x for x in pnl if x > 0], [-x for x in pnl if x < 0]
            row.update(trades=len(pnl), win_rate=round(100 * len(wins) / len(pnl), 1) if pnl else None,
                       profit_factor=float(round(sum(wins) / sum(losses), 2)) if losses else None,
                       calls=points[-1].get("calls", 0) - points[0].get("calls", 0),
                       divergences=points[-1].get("divergences", 0) - points[0].get("divergences", 0),
                       cost_usd=str(Decimal(str(points[-1].get("cost", 0))) - Decimal(str(points[0].get("cost", 0)))))
            row["observation_only"] = (
                ticks[-1] - ticks[0] < 28 * DAY or row.get("events", 0) < 30 or bool(row.get("gaps"))
                or bool(simulated_id and rows.get("primary", {}).get("gaps"))
            )
            if key != "primary" and "primary" in rows:
                row["alpha_pct"] = round(row["return_pct"] - rows["primary"]["return_pct"], 4)
    def score(key):
        row = rows[key]
        return (-row["return_pct"], row["drawdown_pct"], -(row["profit_factor"] or 0))

    ranking = sorted((key for key in rows if key != "primary"), key=lambda key: (score(key), key))
    for i, key in enumerate(ranking):
        previous = ranking[i - 1] if i else None
        rows[key]["rank"] = rows[previous]["rank"] if previous and score(previous) == score(key) else i + 1
    return {"simulated_id": simulated_id, "window": window, "start_ms": ticks[0] if rows else None, "end_ms": ticks[-1] if rows else None,
            "rows": rows, "ranking": ranking}


def yesterday_report(directory, now_ms):
    """Freeze yesterday's matched results before the first new baseline observation."""
    today = datetime.fromtimestamp(now_ms / 1000, tz=BJ_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    end = int(today.timestamp() * 1000) - 1
    day = datetime.fromtimestamp(end / 1000, tz=BJ_TZ).date().isoformat()
    path = directory / "yesterday.json"
    cached = _read_session(path)
    if cached and cached.get("day") == day:
        return cached
    if not directory.is_dir():
        return {"day": day, "window": "24h", "start_ms": None, "end_ms": None, "rows": {}, "ranking": []}
    with file_lock(path):
        cached = _read_session(path)
        if cached and cached.get("day") == day:
            return cached
        baseline = _read_session(directory / "baseline.json") or {}
        sessions = {}
        for arm in sorted((directory / "arms").glob("*.json")):
            data = _read_session(arm)
            if data and data.get("candidate_version_id"):
                sessions.setdefault(data["candidate_version_id"], data)
        report = compare(directory, baseline.get("version_id"), sessions, window="24h", now_ms=end,
                         activation=baseline.get("activation"))
        report.update(day=day, primary_id=baseline.get("version_id"))
        if not cached or cached["day"] < day:
            _atomic_write_json(path, report)
        return report


def recent_trades(session):
    trades = (session.get("adapter_state") or {}).get("trades") or []
    fields = ("ts_ms", "base", "pos_side", "contracts", "price", "entry_price", "exit_price",
              "net_pnl", "fee", "exit_reason", "decision_reason")
    return [{key: tr[key] for key in fields if key in tr} for tr in reversed(trades[-100:])]
