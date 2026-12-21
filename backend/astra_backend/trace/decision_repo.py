"""Decision-cycle and decision-item persistence operations."""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from astra_backend.trace.schema import (
    CYCLE_COLS,
    compress_snapshot,
    decompress_snapshot,
    json_dumps,
    json_loads,
)


def record_cycle(
    store: Any,
    *,
    cycle_id: Optional[str] = None,
    account_key: str,
    venue: str,
    environment: str,
    trigger_type: str,
    as_of_ms: int,
    snapshot: Any = None,
    snapshot_hash: Optional[str] = None,
    strategy_version_id: Optional[str] = None,
    strategy_schema: Optional[str] = None,
    model_call_id: Optional[int] = None,
    prompt_fingerprint: Optional[str] = None,
    plan: Any = None,
    macro_assessment: Optional[str] = None,
    status: str = "completed",
    error: Optional[str] = None,
    latency_ms: Optional[int] = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_cached: int = 0,
    injected_lesson_ids: Optional[Sequence[str]] = None,
    created_ms: Optional[int] = None,
) -> str:
    cid = cycle_id or store.make_cycle_id(account_key, as_of_ms)
    computed_hash, blob = compress_snapshot(snapshot)
    snap_hash = snapshot_hash or computed_hash
    plan_text = plan if isinstance(plan, str) else json_dumps(plan)
    lessons_json = json_dumps([str(x) for x in injected_lesson_ids if str(x or "").strip()]) if injected_lesson_ids is not None else None
    now_ms = int(created_ms or time.time() * 1000)

    with store._lock:
        with store._open() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO decision_cycles (
                    cycle_id, account_key, venue, environment, strategy_version_id,
                    strategy_schema, trigger_type, as_of_ms, snapshot_hash, snapshot_blob,
                    model_call_id, prompt_fingerprint, plan_json, macro_assessment,
                    status, error, latency_ms, tokens_in, tokens_out, tokens_cached,
                    injected_lesson_ids_json, created_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid, str(account_key), str(venue), str(environment),
                    strategy_version_id, strategy_schema, str(trigger_type), int(as_of_ms),
                    snap_hash, blob if snapshot is not None else None,
                    model_call_id, prompt_fingerprint, plan_text, macro_assessment,
                    str(status), error, latency_ms, int(tokens_in or 0),
                    int(tokens_out or 0), int(tokens_cached or 0), lessons_json, now_ms,
                ),
            )
            conn.commit()
    return cid


def get_cycle(
    store: Any,
    cycle_id: str,
    *,
    include_snapshot: bool = True,
    include_news: bool = False,
) -> Optional[Dict[str, Any]]:
    sql = f"SELECT {CYCLE_COLS} FROM decision_cycles WHERE cycle_id = ?"
    with store._lock:
        with store._open() as conn:
            row = conn.execute(sql, (cycle_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    blob = out.pop("snapshot_blob", None)
    if (include_snapshot or include_news) and blob:
        snap = decompress_snapshot(blob)
        if include_snapshot:
            out["snapshot"] = snap
        if include_news:
            raw_news = ((snap or {}).get("context") or {}).get("news_events") or []
            out["news_events"] = [
                {
                    "event_id": ev.get("event_id"),
                    "revision": ev.get("revision"),
                    "evidence_ref": ev.get("evidence_ref"),
                    "topic": ev.get("topic"),
                    "reason": ev.get("reason"),
                    "assets": ev.get("assets") or [],
                    "updated_at_ms": ev.get("updated_at_ms"),
                    "source_count_at_revision": ev.get("source_count_at_revision"),
                    "headline": ((ev.get("evidence") or [{}])[0] or {}).get("text", ""),
                }
                for ev in raw_news
                if isinstance(ev, dict)
            ]
    out["plan"] = json_loads(out.get("plan_json"))
    raw_lessons = json_loads(out.get("injected_lesson_ids_json"))
    out["injected_lesson_ids"] = list(raw_lessons) if isinstance(raw_lessons, list) else []
    return out


def list_cycles(
    store: Any,
    *,
    account_key: Optional[str] = None,
    venue: Optional[str] = None,
    environment: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    clauses = []
    params: List[Any] = []
    if account_key is not None:
        clauses.append("account_key = ?")
        params.append(str(account_key))
    if venue is not None:
        clauses.append("venue = ?")
        params.append(str(venue))
    if environment is not None:
        clauses.append("environment = ?")
        params.append(str(environment))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(500, int(limit))))
    sql = (
        "SELECT cycle_id, account_key, venue, environment, strategy_version_id, "
        "strategy_schema, trigger_type, as_of_ms, snapshot_hash, model_call_id, "
        "prompt_fingerprint, macro_assessment, status, error, latency_ms, "
        "tokens_in, tokens_out, tokens_cached, injected_lesson_ids_json, created_ms "
        f"FROM decision_cycles {where} ORDER BY created_ms DESC LIMIT ?"
    )
    with store._lock:
        with store._open() as conn:
            rows = conn.execute(sql, params).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        raw_l = json_loads(d.get("injected_lesson_ids_json"))
        d["injected_lesson_ids"] = list(raw_l) if isinstance(raw_l, list) else []
        out.append(d)
    return out


def upsert_decision_items(
    store: Any,
    cycle_id: str,
    items: Sequence[Dict[str, Any]],
    *,
    make_intent_id: Callable[[str, str, str, str], str],
) -> List[str]:
    now_ms = int(time.time() * 1000)
    ids: List[str] = []
    with store._lock:
        with store._open() as conn:
            for item in items:
                kind = str(item.get("item_kind") or "entry")
                inst = str(item.get("inst_id") or item.get("instId") or "")
                act = str(item.get("action") or "WAIT")
                iid = str(item.get("intent_id") or make_intent_id(cycle_id, inst, kind, act))
                ids.append(iid)
                conn.execute(
                    """INSERT OR REPLACE INTO decision_items (
                        intent_id, cycle_id, item_kind, inst_id, action, rank,
                        setup_type, regime_label, confidence, calibrated_confidence,
                        execution_style, risk_weight_r, planned_entry_px, planned_sl_px,
                        planned_tp_px, net_rr_after_cost, edge_cost_multiple,
                        thesis_card_json, evidence_refs_json, conflict_analysis_json,
                        status, reject_stage, reject_code, reject_detail, created_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        iid, cycle_id, kind, inst, act, item.get("rank"),
                        item.get("setup_type"), item.get("regime_label"),
                        item.get("confidence"), item.get("calibrated_confidence"),
                        item.get("execution_style"), item.get("risk_weight_r"),
                        item.get("planned_entry_px"), item.get("planned_sl_px"),
                        item.get("planned_tp_px"), item.get("net_rr_after_cost"),
                        item.get("edge_cost_multiple"),
                        json_dumps(item.get("thesis_card")),
                        json_dumps(item.get("evidence_refs")),
                        json_dumps(item.get("conflict_analysis")),
                        str(item.get("status") or "selected"),
                        item.get("reject_stage"), item.get("reject_code"), item.get("reject_detail"),
                        int(item.get("created_ms") or now_ms),
                    ),
                )
            conn.commit()
    return ids


def update_decision_item_status(
    store: Any,
    intent_id: str,
    status: str,
    *,
    reject_stage: Optional[str] = None,
    reject_code: Optional[str] = None,
    reject_detail: Optional[str] = None,
) -> None:
    with store._lock:
        with store._open() as conn:
            conn.execute(
                """UPDATE decision_items
                   SET status = ?,
                       reject_stage = COALESCE(?, reject_stage),
                       reject_code = COALESCE(?, reject_code),
                       reject_detail = COALESCE(?, reject_detail)
                   WHERE intent_id = ?""",
                (str(status), reject_stage, reject_code, reject_detail, str(intent_id)),
            )
            conn.commit()
