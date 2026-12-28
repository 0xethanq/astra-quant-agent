"""TraceStore recording and JSON parsing helpers extracted from ``scripts/brain/dispatch.py``."""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.strategy_workbench import ONLINE_STRATEGY_MODE

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def _safe_num(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return default if num != num else num
    except (TypeError, ValueError):
        return default


def _strip_json_fences(raw_text: str) -> str:
    text = str(raw_text or "").strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _parse_brain_json(raw_text: str, *, json_mod: Any, repair_fn: Any) -> Dict[str, Any]:
    cleaned = _strip_json_fences(raw_text)
    try:
        parsed = json_mod.loads(cleaned)
    except ValueError as parse_error:
        try:
            parsed, _repair_report = repair_fn(content=cleaned)
        except ValueError:
            raise parse_error from None
    if not isinstance(parsed, dict):
        raise ValueError("LLM response root must be an object")
    return parsed


def _load_v2_modules():
    try:
        from scripts.brain.portfolio_v2 import (
            PORTFOLIO_PLAN_V2_JSON_SCHEMA,
            build_v2_system_addendum,
            build_validation_repair_prompt,
            validate_and_normalize_portfolio_plan_v2,
        )
        from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    except ImportError:
        from brain.portfolio_v2 import (
            PORTFOLIO_PLAN_V2_JSON_SCHEMA,
            build_v2_system_addendum,
            build_validation_repair_prompt,
            validate_and_normalize_portfolio_plan_v2,
        )
        from brain.snapshot_builder import build_canonical_market_snapshot
    return (
        PORTFOLIO_PLAN_V2_JSON_SCHEMA,
        build_v2_system_addendum,
        build_validation_repair_prompt,
        validate_and_normalize_portfolio_plan_v2,
        build_canonical_market_snapshot,
    )


def _merge_raw_usage(first_res: Any, second_res: Any) -> Any:
    if not isinstance(first_res, dict):
        return second_res
    if not isinstance(second_res, dict):
        return first_res
    u1 = first_res.get("usage") if isinstance(first_res.get("usage"), dict) else {}
    u2 = second_res.get("usage") if isinstance(second_res.get("usage"), dict) else {}
    merged = dict(u1)
    for k in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"):
        if k in u1 or k in u2:
            merged[k] = int(_safe_num(u1.get(k))) + int(_safe_num(u2.get(k)))
    return {"usage": merged} if merged else second_res


def _record_dispatch_trace(
    *,
    runtime_context: Any,
    packages: Any,
    strategy: Any,
    brain_output: Any,
    standard_cache: Any,
    pos_mgmt_list: Any,
    macro_summary: str,
    full_prompt_text: str,
    raw_res: Any,
    t0: float,
    time_mod: Any,
    os_mod: Any,
    council_transcript: dict | None = None,
) -> str | None:
    """Fail-soft persist CanonicalMarketSnapshot + cycle + decision_items into TraceStore."""
    try:
        from astra_backend.council.consensus import trace_votes
        from astra_backend.trace_store import get_trace_store

        _, _, _, _, build_snapshot_fn = _load_v2_modules()
        ctx = runtime_context if isinstance(runtime_context, dict) else {}
        account_key = str(ctx.get("account_key") or "default")
        venue = str(ctx.get("venue") or os_mod.environ.get("ASTRA_EXCHANGE") or "okx")
        okx_env_raw = str(os_mod.environ.get("ASTRA_OKX_ENV") or "").strip().lower()
        sim_flag = okx_env_raw == "demo" or (
            not okx_env_raw
            and str(os_mod.environ.get("OKX_IS_SIMULATED") or "").strip().lower() in ("1", "true", "yes")
        )
        environment = str(ctx.get("environment") or ("demo" if sim_flag else "live"))
        trigger_type = str(
            ctx.get("trigger_type")
            or ("event_wakeup" if os_mod.environ.get("ASTRA_EVENT_WAKEUP_REASON") else "scheduled")
        )

        news_events = ctx.get("news_events") or []
        if os_mod.environ.get("ASTRA_NEWS_WAKE_REVISIONS"):
            trigger_type = "news_event"
        now_ms = int(_safe_num(ctx.get("as_of_ms"), 0.0) or (time_mod.time() * 1000))
        usdt_avail_raw = ctx.get("usdt_available")
        usdt_avail = _safe_num(usdt_avail_raw) if usdt_avail_raw is not None else None
        trace_packages = list(packages or [])
        snapshot = build_snapshot_fn(
            account_key=account_key,
            venue=venue,
            environment=environment,
            as_of_ms=now_ms,
            packages=trace_packages,
            active_positions=ctx.get("active_positions") if isinstance(ctx.get("active_positions"), list) else None,
            pending_orders=ctx.get("pending_orders") if isinstance(ctx.get("pending_orders"), list) else None,
            usdt_available=usdt_avail,
            macro_sentiment=ctx.get("macro_sentiment"),
            news_briefs=ctx.get("news_briefs") if isinstance(ctx.get("news_briefs"), list) else None,
            news_events=news_events,
            memory_lessons=str(ctx.get("trading_memory") or ""),
            strategy_version_id=strategy.get("id") if isinstance(strategy, dict) else None,
            trigger_type=trigger_type,
        )

        if environment == "demo":
            from astra_backend.direction_review.evidence import trace_clock

            snapshot["context"]["direction_clock"] = trace_clock(trace_packages, int(t0 * 1000))

        usage = raw_res.get("usage") if isinstance(raw_res, dict) and isinstance(raw_res.get("usage"), dict) else {}
        tokens_in = int(_safe_num(usage.get("prompt_tokens") or usage.get("input_tokens")))
        tokens_out = int(_safe_num(usage.get("completion_tokens") or usage.get("output_tokens")))
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        tokens_cached = int(_safe_num(details.get("cached_tokens") or usage.get("cache_read_input_tokens")))
        latency_ms = int(max(0.0, (time_mod.time() - t0) * 1000))
        prompt_fp = hashlib.sha256(str(full_prompt_text or "").encode("utf-8")).hexdigest()[:24]

        raw_injected = ctx.get("injected_lesson_ids")
        if isinstance(raw_injected, (list, tuple)):
            injected_lesson_ids = [str(x) for x in raw_injected if str(x or "").strip()]
        else:
            import re as _re
            mem_txt = str(ctx.get("trading_memory") or "")
            injected_lesson_ids = list(dict.fromkeys(_re.findall(r"\[([A-Za-z]+-[A-Za-z0-9_-]{3,24})\]", mem_txt)))

        store = get_trace_store()
        cycle_id = store.record_cycle(
            account_key=account_key,
            venue=venue,
            environment=environment,
            trigger_type=trigger_type,
            as_of_ms=now_ms,
            snapshot=snapshot,
            snapshot_hash=snapshot.get("snapshot_hash"),
            strategy_version_id=strategy.get("id") if isinstance(strategy, dict) else None,
            strategy_schema=ONLINE_STRATEGY_MODE,
            prompt_fingerprint=prompt_fp,
            plan=brain_output if isinstance(brain_output, dict) else None,
            macro_assessment=macro_summary,
            status="completed",
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            injected_lesson_ids=injected_lesson_ids or None,
        )

        if news_events:
            try:
                from scripts.news.events import NewsEventStore

                NewsEventStore().acknowledge(account_key, cycle_id, news_events)
            except Exception as exc:
                _out_log.warning("[NewsEvents] decision acknowledgement failed: %s", type(exc).__name__)

        pkg_by_inst = {
            str(p.get("instId") or ""): p
            for p in (packages or [])
            if isinstance(p, dict) and p.get("instId")
        }
        conflicts_list = (
            brain_output.get("regime_conflicts")
            if isinstance(brain_output, dict) and isinstance(brain_output.get("regime_conflicts"), list)
            else []
        )
        conflict_by_inst = {
            str(c.get("instId") or ""): c
            for c in conflicts_list
            if isinstance(c, dict) and c.get("instId")
        }

        items: List[Dict[str, Any]] = []
        if isinstance(standard_cache, dict):
            for inst_id, row in standard_cache.items():
                if not isinstance(row, dict) or not isinstance(row.get("decision"), dict):
                    continue
                dec = row["decision"]
                act = str(dec.get("action") or "WAIT")
                pkg = pkg_by_inst.get(str(inst_id), {})
                if dec.get("gate_blocked"):
                    item_status = "blocked"
                elif act in ("BUY_LONG", "SELL_SHORT"):
                    item_status = "selected"
                else:
                    item_status = "wait"
                mctx = row.get("market_context") if isinstance(row.get("market_context"), dict) else {}
                conflict = dict(conflict_by_inst.get(str(inst_id), {}))
                conflict.pop("seat_votes", None)
                conflict.pop("veto", None)
                votes = trace_votes(council_transcript, str(inst_id))
                if votes:
                    conflict["seat_votes"] = votes
                items.append({
                    "item_kind": "entry",
                    "inst_id": str(inst_id),
                    "action": act,
                    "rank": dec.get("portfolio_rank"),
                    "setup_type": dec.get("playbook"),
                    "regime_label": (
                        pkg.get("market_regime")
                        or mctx.get("market_regime")
                        or pkg.get("market_regime_4state")
                        or mctx.get("market_regime_4state")
                    ),
                    "confidence": dec.get("confidence"),
                    "calibrated_confidence": dec.get("calibrated_confidence"),
                    "execution_style": dec.get("execution_style"),
                    "risk_weight_r": dec.get("risk_weight_r"),
                    "planned_entry_px": dec.get("entry_price"),
                    "planned_sl_px": dec.get("stop_loss_price"),
                    "planned_tp_px": dec.get("take_profit_price"),
                    "net_rr_after_cost": dec.get("net_rr_after_cost"),
                    "edge_cost_multiple": dec.get("edge_cost_multiple"),
                    "thesis_card": dec.get("thesis_card"),
                    "evidence_refs": dec.get("evidence_refs"),
                    "conflict_analysis": conflict or None,
                    "status": item_status,
                    "reject_stage": "gate" if dec.get("gate_blocked") else None,
                    "reject_code": "gate_blocked" if dec.get("gate_blocked") else None,
                    "reject_detail": dec.get("gate_reason") or None,
                })

        for pm in (pos_mgmt_list or []):
            if not isinstance(pm, dict) or not pm.get("instId"):
                continue
            pm_flags = {
                k: pm[k]
                for k in ("reduce_pct", "reversal_watch", "invalidation_triggered", "reason")
                if pm.get(k) is not None
            }
            items.append({
                "item_kind": "position_mgmt",
                "inst_id": str(pm.get("instId")),
                "action": str(pm.get("action") or "HOLD"),
                "confidence": pm.get("confidence"),
                "planned_sl_px": pm.get("suggested_sl_price"),
                "planned_tp_px": pm.get("suggested_tp1_price"),
                "conflict_analysis": pm_flags or None,
                "status": "selected",
            })

        if items:
            store.upsert_decision_items(cycle_id, items)
        return cycle_id
    except Exception as trace_err:
        _out_log.warning("[AI Brain Batch] ⚠️ TraceStore attribution skipped (non-fatal): %s", trace_err)
        return None
