"""Single-version Pure-AI strategy replay loop orchestrator."""
from __future__ import annotations

from collections import Counter
import json
import logging
from typing import Any, Callable, Optional

from astra_backend.replay._shared import replay_attr
from astra_backend.replay.anonymizer import AnonymizationContext, classify_cutoff_exposure
from astra_backend.replay.council_replay import resolve_replay_council_config, run_ai_council_replay_decision
from astra_backend.replay.loader import (
    BAR_MS,
    ReplayRequest,
    _enrich_positions_for_v2,
    _list_open_orders,
    _load_replay_instrument_specs,
    _model_decisions,
    _ms,
)
from astra_backend.replay.metrics import (
    build_playbook_breakdown,
    build_playbook_robustness,
    build_trade_breakdowns,
    inference_counts,
    payoff_ratio,
    rolling_validation,
)
from astra_backend.replay.planner import (
    build_bar_packages,
    build_orders_from_v2_plan,
    evaluate_post_close_reeval,
)
from astra_backend.sandbox.cost_model import ExecutionCostModel
from astra_backend.sandbox.replay import PointInTimeReplayEngine
from astra_backend.strategy_models import ONLINE_STRATEGY_MODE
from scripts.backtest.robustness import compute_arm_robustness

_logger = logging.getLogger(__name__)


def _run_version(
    version: dict,
    request: ReplayRequest,
    *,
    data: Any,
    warehouse: Any,
    runtime: Any,
    risk: dict,
    progress: Any,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    instrument_specs: Optional[dict[str, dict]] = None,
    oi_history: Optional[dict[str, list[dict]]] = None,
    news_event_venue: str = "",
    cost_model: Optional[ExecutionCostModel] = None,
    sub_bars_1m: Optional[dict[str, list[list[Any]]]] = None,
    dry_run_count_only: bool = False,
    anonymization_mode: Optional[str] = None,
    trial_index: int = 0,
    ai_scope: str = "full",
    keep_full_records: bool = False,
    job_budget: Optional[dict[str, Any]] = None,
) -> dict:
    from astra_backend.brain.portfolio_v2 import (
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_portfolio_v2_json_schema,
        build_v2_system_addendum,
        validate_and_normalize_portfolio_plan_v2,
    )
    from scripts.ai_brain_trader import get_effective_system_prompt
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    from scripts.news.events import NewsEventStore, assets_for_instruments

    mode = str(version.get("mode") or "")
    if mode != ONLINE_STRATEGY_MODE:
        raise ValueError("Only AI strategy versions can be replayed.")

    eff_risk_ratio = float(risk.get("risk_ratio") or request.risk_ratio)
    effective_risk_values = {
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
        **(version.get("risk_snapshot") or {}),
        **(version.get("risk_overrides") or {}),
    }
    news_store = NewsEventStore() if news_event_venue else None
    minutes, four_hours, marks, funding = data
    specs = (
        instrument_specs
        if instrument_specs is not None
        else replay_attr("_load_replay_instrument_specs", _load_replay_instrument_specs)(list(minutes))
    )
    oi_data = oi_history or {}
    engine = PointInTimeReplayEngine(
        initial_balance=request.initial_equity,
        instrument_specs=specs or None,
        margin_mode="cross",
        cost_model=cost_model,
    )
    cadence_ms = int(version["cadence_minutes"]) * 60_000
    decisions: Counter[str] = Counter()
    owned: dict[str, dict] = {}
    decision_trace: list[dict[str, Any]] = []
    usage_tracker: dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "provider_cached_tokens": 0,
        "estimated_cost_usd": 0.0,
        "estimated_cost_usd_str": "0.000000",
        "cache_hits": 0,
        "cache_misses": 0,
        "cached_tokens_saved": 0,
        "usage_reported_calls": 0,
        "usage_estimated_calls": 0,
        "truncated_responses": 0,
        "pricing_known": True,
        "budget_halted": False,
    }
    if job_budget is not None:
        usage_tracker["_job_budget"] = job_budget

    ai_counts: Counter[str] = Counter()
    eff_anon = str(anonymization_mode or getattr(request, "anonymization_mode", "off") or "off")
    if eff_anon == "paired_audit":
        eff_anon = "off"
    anonymizer = (
        AnonymizationContext(
            list(minutes),
            start_ms=_ms(request.start),
            initial_prices={sym: float(rows[0][1]) for sym, rows in minutes.items() if rows},
        )
        if eff_anon == "masked_price_normalized"
        else None
    )
    council_requested = bool(version.get("council_enabled"))
    council_cfg = resolve_replay_council_config(version) if (council_requested and not dry_run_count_only) else None
    council_agreements: list[float] = []

    prompt = (
        get_effective_system_prompt(
            profile=version.get("prompt_snapshot"),
            override_text=version.get("prompt_override") or "",
        )
        + build_v2_system_addendum()
    )
    step_count = 0

    def _build_bar_packages(adapter: Any, timestamp: int, as_of: int) -> list[dict[str, Any]]:
        return build_bar_packages(
            adapter=adapter, timestamp=timestamp, as_of=as_of, start_day=request.start,
            minutes=minutes, four_hours=four_hours, oi_data=oi_data, is_v2=True, is_v3=False,
        )

    def decide(system: str, user: str, *, schema_ver: str = PORTFOLIO_V2_SCHEMA_VERSION, inst_ids: Optional[list[str]] = None) -> dict:
        resp_fmt = {
            "type": "json_schema",
            "json_schema": {
                "name": "portfolio_plan_v2",
                "strict": False,
                "schema": build_portfolio_v2_json_schema(inst_ids),
            },
        }
        if council_cfg is not None:
            raw_c, c_meta = run_ai_council_replay_decision(
                council_cfg=council_cfg,
                base_system=system,
                user_payload=user,
                inst_ids=list(inst_ids or ()),
                schema_version=schema_ver,
                response_format=resp_fmt,
                fallback_runtime=runtime or {"model": "replay-ai"},
                warehouse=warehouse,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                decisions_counter=decisions,
                max_total_tokens=request.max_total_tokens,
                max_cost_usd=request.max_cost_usd,
                max_llm_calls=request.max_llm_calls,
                cache_policy=request.cache_policy,
                anonymization_mode=eff_anon,
                trial_index=trial_index,
            )
            if c_meta.get("seat_agreement_pct") is not None:
                council_agreements.append(float(c_meta["seat_agreement_pct"]))
            ai_counts["council_windows"] += 1
            return raw_c

        decisions["model_batches"] += 1
        usage_tracker.pop("last_call", None)
        try:
            fn_model = replay_attr("_model_decisions", _model_decisions)
            return fn_model(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                runtime or {"model": "replay-ai"},
                warehouse,
                schema_version=schema_ver,
                cache_meta={"mode": ONLINE_STRATEGY_MODE, "council": False},
                response_format=resp_fmt,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=request.max_total_tokens,
                max_cost_usd=request.max_cost_usd,
                max_llm_calls=request.max_llm_calls,
                cache_policy=request.cache_policy,
                anonymization_mode=eff_anon,
                trial_index=trial_index,
            )
        except Exception as exc:
            _logger.warning("Replay AI decision call failed: %s", exc)
            decisions["model_failures"] += 1
            if "last_call" not in usage_tracker:
                usage_tracker["last_call"] = {
                    "source": "budget_halted" if usage_tracker.get("budget_halted") else "fail_closed_error",
                    "cache_hit": False,
                    "latency_ms": 0,
                    "truncated": False,
                }
            return {}

    def step(adapter: Any, timestamp: int) -> list[dict[str, Any]]:
        nonlocal step_count
        step_count += 1
        if step_count % 24 == 0:
            progress(step_count)
        as_of = timestamp + BAR_MS
        if as_of % cadence_ms:
            return []

        live = {p["base"]: p for p in adapter.positions()}
        packages = _build_bar_packages(adapter, timestamp, as_of)
        trace_row: dict[str, Any] = {
            "ts_ms": timestamp,
            "as_of": as_of,
            "equity": round(adapter.equity, 2),
            "positions_count": len(live),
            "open_orders_count": len(_list_open_orders(adapter)),
            "management_actions": {},
            "actions": {},
        }
        ai_counts["regular_windows"] += 1
        ai_counts["eligible_windows"] += 1

        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg.get("state") == "live" and leg.get("sl_trigger_px")
        }
        pkg_by_inst = {p["instId"]: p for p in packages}
        enriched_positions = replay_attr("_enrich_positions_for_v2", _enrich_positions_for_v2)(
            live, owned, pkg_by_inst, stops,
        )
        events = news_store.current(
            as_of_ms=as_of, assets=assets_for_instruments(packages), venue=news_event_venue,
        ) if news_store is not None else []
        if events:
            decisions["news_context_windows"] += 1
            trace_row["news_event_refs"] = [event["evidence_ref"] for event in events]
        snap = build_canonical_market_snapshot(
            venue="sandbox",
            environment="replay",
            as_of_ms=as_of,
            packages=packages,
            active_positions=enriched_positions,
            pending_orders=_list_open_orders(adapter),
            usdt_available=adapter.equity,
            strategy_version_id=version.get("id"),
            trigger_type="replay_cadence",
            news_events=events,
        )
        payload_obj = {"canonical_snapshot": snap, "risk_budget": risk}
        if anonymizer is not None:
            user_str, inst_ids = anonymizer.anonymize_v2_payload(payload_obj, as_of_ms=as_of)
        else:
            user_str = json.dumps(payload_obj, ensure_ascii=False)
            inst_ids = [str(p["instId"]) for p in packages if p.get("instId")]
        raw_resp = decide(prompt, user_str, schema_ver=PORTFOLIO_V2_SCHEMA_VERSION, inst_ids=inst_ids)
        if anonymizer is not None and raw_resp:
            raw_resp = anonymizer.de_anonymize_v2_response(raw_resp)
        last_meta = usage_tracker.get("last_call") or {}
        trace_row["decision_source"] = str(last_meta.get("source") or ("llm_live" if raw_resp else "fail_closed_error"))
        trace_row["cache_hit"] = bool(last_meta.get("cache_hit"))
        trace_row["latency_ms"] = int(last_meta.get("latency_ms") or 0)
        if not raw_resp:
            trace_row["model_failed"] = True
            decision_trace.append(trace_row)
            return []
        active_insts = {str(pos.get("instId") or "") for pos in live.values() if pos.get("instId")}
        min_lev = max(1, int(risk.get("min_leverage") or 1))
        max_lev = max(min_lev, int(risk["leverage"]))
        norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
            raw_resp,
            packages=packages,
            active_inst_ids=active_insts,
            usdt_available=adapter.equity,
            min_leverage=min_lev,
            max_leverage=max_lev,
            strict_v2=False,
            risk_values=effective_risk_values,
        )
        orders = replay_attr("build_orders_from_v2_plan", build_orders_from_v2_plan)(
            plan=norm_plan,
            packages=packages,
            adapter=adapter,
            live=live,
            owned=owned,
            risk=risk,
            risk_ratio=eff_risk_ratio,
            cadence_ms=cadence_ms,
            timestamp_ms=timestamp,
            instrument_specs=specs,
            decisions_counter=decisions,
            trace_entry=trace_row,
            allow_management=True,
        )
        decision_trace.append(trace_row)
        return orders

    def post_close_reeval(adapter: Any, timestamp: int, closed_watches: list[dict]) -> list[dict[str, Any]]:
        return evaluate_post_close_reeval(
            adapter=adapter, timestamp=timestamp, closed_watches=closed_watches,
            is_v2=True, version=version, mode=ONLINE_STRATEGY_MODE,
            prompt=prompt, risk=risk, eff_risk_ratio=eff_risk_ratio,
            effective_risk_values=effective_risk_values, specs=specs,
            owned=owned, cadence_ms=cadence_ms, decisions=decisions,
            build_packages_fn=_build_bar_packages, decide=decide,
            anonymizer=anonymizer,
        )

    report = engine.run_replay(
        minutes,
        step,
        mark_candles=marks,
        funding_by_symbol=funding,
        sub_bars_1m=sub_bars_1m or None,
        post_close_reeval_fn=post_close_reeval,
    ).to_dict()
    if decisions["model_batches"] and decisions["model_batches"] == decisions["model_failures"] and not usage_tracker.get("budget_halted"):
        raise ValueError("Every model decision window failed. Check model availability before rerunning.")

    full_trades = list(report["trades"])
    full_curve = list(report["equity_curve"])
    robust_pack = compute_arm_robustness(
        trades=full_trades,
        equity_curve=full_curve,
        initial_equity=float(request.initial_equity),
        max_drawdown_pct=float(report.get("max_drawdown_pct") or 0.0),
        n_trials=max(1, len(request.version_ids)),
        periods_per_year=365.0 * 24.0 * 4.0,
    )
    curve = report["equity_curve"]
    report["equity_curve"] = curve[:-1:max(1, len(curve) // 250)] + curve[-1:]
    report["fees_usdt"] = round(sum(float(row["fee"]) + float(row["entry_fee"]) for row in full_trades), 6)
    playbook_breakdown = build_playbook_breakdown(full_trades)
    by_symbol_breakdown, by_exit_reason_breakdown = build_trade_breakdowns(full_trades)
    report["payoff_ratio"] = payoff_ratio(full_trades)
    report["trades"] = full_trades[-100:]
    usage_tracker.pop("last_call", None)
    usage_tracker.pop("_job_budget", None)

    arm_rob = robust_pack["robustness"] if isinstance(robust_pack.get("robustness"), dict) else {}
    by_pb_rob = build_playbook_robustness(full_trades, arm_rob)
    inference_health = {
        **inference_counts(decisions, ai_counts, usage_tracker, len(decision_trace)),
        "anonymization_mode": eff_anon,
        "ai_scope": ai_scope,
        "trial_index": int(trial_index),
        "council_replayed": bool(council_cfg is not None),
        "council_windows": int(ai_counts.get("council_windows") or 0),
        "council_avg_seat_agreement_pct": (
            round(sum(council_agreements) / len(council_agreements), 2) if council_agreements else None
        ),
        "council_requested_but_single_model": bool(council_requested and council_cfg is None and not dry_run_count_only),
    }

    arm_out: dict[str, Any] = {
        "version_id": version["id"],
        "name": version["name"],
        "mode": mode,
        "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
        "metrics": report,
        "rolling_validation": rolling_validation(full_curve),
        "robustness": robust_pack["robustness"],
        "breakdown": robust_pack["breakdown"],
        "playbook_breakdown": playbook_breakdown,
        "by_symbol_breakdown": by_symbol_breakdown,
        "by_exit_reason_breakdown": by_exit_reason_breakdown,
        "model": (runtime or {}).get("model"),
        "cutoff_exposure": classify_cutoff_exposure(
            request.start,
            request.end,
            model_name=str((runtime or {}).get("model") or ""),
            explicit_cutoff=getattr(request, "model_cutoff_date", None),
        ),
        "news_events_enabled": bool(news_store is not None),
        "decisions": dict(decisions),
        "decision_trace": decision_trace[-200:],
        "decision_trace_total": len(decision_trace),
        "total_trace_points": len(decision_trace),
        "trace_truncated": len(decision_trace) > 200,
        "trades_total": len(full_trades),
        "total_trades_recorded": len(full_trades),
        "trades_truncated": len(full_trades) > 100,
        "token_usage": usage_tracker,
        "inference_health": inference_health,
        "by_playbook_robustness": by_pb_rob,
    }
    if keep_full_records:
        arm_out["_full_decision_trace"] = decision_trace
        arm_out["_full_trades"] = full_trades
    return arm_out
