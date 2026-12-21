"""Causal lesson attribution via `decision_cycles.injected_lesson_ids_json` -> `position_lifecycle`."""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Optional

_logger = logging.getLogger(__name__)


def _parse_ids(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x or "").strip()]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return [str(x) for x in parsed if str(x or "").strip()] if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _position_r(row: Dict[str, Any]) -> Optional[float]:
    open_px = float(row.get("open_px") or 0.0)
    close_px = float(row.get("close_px") or 0.0)
    init_sl = float(row.get("initial_sl_px") or 0.0)
    side = str(row.get("pos_side") or "").lower()
    if open_px > 0 and close_px > 0 and init_sl > 0 and abs(open_px - init_sl) > 1e-12 and side in ("long", "short"):
        diff = (close_px - open_px) if side == "long" else (open_px - close_px)
        return diff / abs(open_px - init_sl)
    return None


def _arm_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"sample_size": 0, "win_rate_pct": 0.0, "mean_r": None, "net_pnl": 0.0}
    pnls = [float(r.get("net_pnl") or 0.0) for r in rows]
    wins = sum(1 for p in pnls if p > 0)
    rs = [v for v in (_position_r(r) for r in rows) if v is not None]
    return {
        "sample_size": n,
        "win_rate_pct": round(wins / n * 100.0, 2),
        "mean_r": round(sum(rs) / len(rs), 4) if rs else None,
        "net_pnl": round(sum(pnls), 4),
    }


def _load_closed_with_lessons(
    store: Any,
    *,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    limit: int = 500,
) -> List[tuple[Dict[str, Any], set[str]]]:
    clauses = ["p.state = 'closed'", "p.open_cycle_id IS NOT NULL", "p.open_cycle_id != ''"]
    params: List[Any] = []
    if account_key is not None:
        clauses.append("p.account_key = ?")
        params.append(str(account_key))
    if venue is not None:
        clauses.append("p.venue = ?")
        params.append(str(venue))
    if environment is not None:
        clauses.append("p.environment = ?")
        params.append(str(environment))
    params.append(max(1, min(2000, int(limit))))

    sql = (
        "SELECT p.position_uid, p.inst_id, p.pos_side, p.open_px, p.close_px, "
        "p.initial_sl_px, p.net_pnl, p.open_cycle_id, c.injected_lesson_ids_json "
        "FROM position_lifecycle p "
        "INNER JOIN decision_cycles c ON c.cycle_id = p.open_cycle_id "
        "WHERE " + " AND ".join(clauses) + " "
        "ORDER BY p.close_ts_ms DESC LIMIT ?"
    )
    with store._lock:
        with store._open(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
    out: List[tuple[Dict[str, Any], set[str]]] = []
    for r in rows:
        d = dict(r)
        ids = set(_parse_ids(d.pop("injected_lesson_ids_json", None)))
        out.append((d, ids))
    return out


def evaluate_causal_lesson_impact(
    lesson_id: str,
    *,
    trace_store: Any = None,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    min_samples_per_arm: int = 5,
    limit: int = 500,
) -> Dict[str, Any]:
    """Compare closed position outcomes when ``lesson_id`` was injected vs not injected."""
    if trace_store is None:
        from astra_backend.trace_store import get_trace_store
        trace_store = get_trace_store()

    linked = _load_closed_with_lessons(
        trace_store,
        account_key=account_key,
        venue=venue,
        environment=environment,
        limit=limit,
    )
    lid = str(lesson_id).strip()
    treated = [pos for pos, ids in linked if lid in ids]
    control = [pos for pos, ids in linked if lid not in ids]

    t_stats = _arm_stats(treated)
    c_stats = _arm_stats(control)
    sufficient = (
        t_stats["sample_size"] >= max(1, int(min_samples_per_arm))
        and c_stats["sample_size"] >= max(1, int(min_samples_per_arm))
    )
    wr_delta = round(t_stats["win_rate_pct"] - c_stats["win_rate_pct"], 2) if sufficient else None
    r_delta = (
        round(t_stats["mean_r"] - c_stats["mean_r"], 4)
        if (sufficient and t_stats["mean_r"] is not None and c_stats["mean_r"] is not None)
        else None
    )
    return {
        "lesson_id": lid,
        "method": "causal_trace_injection",
        "sufficient_evidence": sufficient,
        "treated": t_stats,
        "control": c_stats,
        "win_rate_delta_pct": wr_delta,
        "expectancy_delta_r": r_delta,
    }


def evaluate_all_causal_lessons(
    lesson_ids: Optional[Iterable[str]] = None,
    *,
    trace_store: Any = None,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    min_samples_per_arm: int = 5,
) -> List[Dict[str, Any]]:
    """Evaluate causal impact for all supplied (or observed) lesson IDs."""
    if trace_store is None:
        from astra_backend.trace_store import get_trace_store
        trace_store = get_trace_store()
    linked = _load_closed_with_lessons(
        trace_store,
        account_key=account_key,
        venue=venue,
        environment=environment,
    )
    if lesson_ids is None:
        ids = sorted({lid for _, id_set in linked for lid in id_set})
    else:
        ids = [str(x).strip() for x in lesson_ids if str(x or "").strip()]
    results = []
    for lid in ids:
        treated = [pos for pos, id_set in linked if lid in id_set]
        control = [pos for pos, id_set in linked if lid not in id_set]
        t_stats = _arm_stats(treated)
        c_stats = _arm_stats(control)
        sufficient = (
            t_stats["sample_size"] >= max(1, int(min_samples_per_arm))
            and c_stats["sample_size"] >= max(1, int(min_samples_per_arm))
        )
        results.append({
            "lesson_id": lid,
            "method": "causal_trace_injection",
            "sufficient_evidence": sufficient,
            "treated": t_stats,
            "control": c_stats,
            "win_rate_delta_pct": round(t_stats["win_rate_pct"] - c_stats["win_rate_pct"], 2) if sufficient else None,
            "expectancy_delta_r": (
                round(t_stats["mean_r"] - c_stats["mean_r"], 4)
                if (sufficient and t_stats["mean_r"] is not None and c_stats["mean_r"] is not None)
                else None
            ),
        })
    return results
