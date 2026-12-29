"""Multi-arm strategy replay orchestrator (`run_strategy_replay`)."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Callable, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.anonymizer import compute_blind_audit, compute_repeat_stability
from astra_backend.replay.loader import (
    BAR_MS,
    ReplayRequest,
    _load_replay_instrument_specs,
    _load_replay_oi,
    _load_replay_sub_bars_1m,
    _ms,
    _series,
    _spec_values,
)
from astra_backend.replay.metrics import build_replay_limitations, compute_arm_comparison, market_study
from astra_backend.replay.preflight import count_v3_eligible_windows, needs_replay_llm
from astra_backend.replay.simulator import _run_version
from astra_backend.sandbox.cost_model import ExecutionCostModel, calibrate_cost_model_from_trace
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model, resolve_version_risk_dict
from astra_backend.trading_settings import config_path


def _market_manifest(data: tuple, oi: dict, sub_bars: dict) -> dict:
    """Fingerprint replay market inputs in bounded batches, including warm-up candles."""
    minutes, higher, marks, funding = data
    result = {}
    for symbol, bars in minutes.items():
        sources = {
            "15m": bars, "4h": higher[symbol][1], "mark": (marks or {}).get(symbol, []),
            "funding": funding.get(symbol, []), "oi": oi.get(symbol, []), "1m": sub_bars.get(symbol, []),
        }
        digest = hashlib.sha256()
        for name, rows in sources.items():
            digest.update(name.encode("ascii"))
            for offset in range(0, len(rows), 1024):
                batch = json.dumps(rows[offset:offset + 1024], sort_keys=True, separators=(",", ":"))
                digest.update(batch.encode("utf-8"))
        result[symbol] = {"sha256": digest.hexdigest(), "counts": {k: len(v) for k, v in sources.items()}}
    return result


def run_strategy_replay(
    request: ReplayRequest,
    *,
    venue: str,
    risk: dict,
    progress: Any,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    warehouse: Optional[MarketReplayWarehouse] = None,
    cost_model: Optional[ExecutionCostModel] = None,
    account_scope: Optional[str] = None,
    pinned_versions: Optional[dict[str, dict[str, Any]]] = None,
) -> dict[str, Any]:
    fn_get_version = replay_attr("get_version", get_version)
    fn_series = replay_attr("_series", _series)
    fn_specs = replay_attr("_load_replay_instrument_specs", _load_replay_instrument_specs)
    fn_oi = replay_attr("_load_replay_oi", _load_replay_oi)
    fn_sub_bars = replay_attr("_load_replay_sub_bars_1m", _load_replay_sub_bars_1m)
    fn_spec_vals = replay_attr("_spec_values", _spec_values)
    fn_cost_cal = replay_attr("calibrate_cost_model_from_trace", calibrate_cost_model_from_trace)
    fn_res_model = replay_attr("resolve_strategy_model", resolve_strategy_model)
    fn_run_ver = replay_attr("_run_version", _run_version)
    fn_cmp = replay_attr("compute_arm_comparison", compute_arm_comparison)
    wh_cls = replay_attr("MarketReplayWarehouse", MarketReplayWarehouse)
    cfg_path_fn = replay_attr("config_path", config_path)
    root_dir = replay_attr("ROOT", ROOT)

    pinned_map = pinned_versions if isinstance(pinned_versions, dict) else {}
    versions = [
        copy.deepcopy(pinned_map[key]) if key in pinned_map else fn_get_version(key)
        for key in request.version_ids
    ]
    request.validate_news_versions(versions)
    if request.news_events == "compare":
        versions = [copy.deepcopy(versions[0]), copy.deepcopy(versions[0])]
    start, end = _ms(request.start), _ms(request.end)

    # Pin the account scope once up front so switching accounts between arms cannot leak inputs.
    resolved_account = account_scope
    if resolved_account is None and any(v.get("suite") and v.get("id") not in pinned_map for v in versions):
        from astra_backend.strategy_workbench import account_key

        resolved_account = account_key()

    prepared_versions: list[dict[str, Any]] = []
    for version in versions:
        if version.get("suite") and version.get("id") not in pinned_map:
            from astra_backend.strategy_workbench_risk import resolved_suite_version

            version = resolved_suite_version(version, resolved_account or "")
        prepared_versions.append(version)

    max_calls = int(request.max_llm_calls)
    non_v3_llm_batches = sum(
        (end - start) // (v["cadence_minutes"] * 60_000)
        for v in prepared_versions
        if needs_replay_llm(v) and v.get("mode") != "candidate_portfolio_v3"
    )
    if non_v3_llm_batches > max_calls:
        raise ValueError(f"This job allows at most {max_calls} model decision windows. Shorten the date range.")

    path = cfg_path_fn(root_dir).with_name(DEFAULT_DB_PATH.name)
    wh = warehouse or wh_cls(path)
    data = fn_series(wh, venue, request.symbols, start, end)
    if request.require_mark and data[2] is None:
        raise ValueError(f"Incomplete aligned {venue} 15m mark candles. Import mark history first.")
    symbols_list = list(data[0])
    instrument_specs = fn_specs(symbols_list)
    oi_history = fn_oi(wh, venue, symbols_list, start, end)
    sub_bars_1m = fn_sub_bars(wh, venue, symbols_list, start, end, prefer_mark=data[2] is not None)
    market_manifest = _market_manifest(data, oi_history, sub_bars_1m)
    ct_map = {
        canonical_base(sym): fn_spec_vals(instrument_specs.get(canonical_base(sym)))[0]
        for sym in symbols_list
    }
    eff_cost_model = cost_model
    if eff_cost_model is None and request.use_calibrated_costs:
        eff_cost_model = fn_cost_cal(venue=venue, ct_val_by_base=ct_map)
    from scripts.risk_constants import DEFAULTS, effective_max_positions

    total, same = effective_max_positions(
        len(data[0]), cap=risk["max_positions"], same_direction_cap=risk["max_direction"],
    )
    risk = {
        "max_portfolio_open_r": DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"],
        "max_initial_entry_r": DEFAULTS["ASTRA_MAX_INITIAL_ENTRY_RISK_R"],
        **risk,
        "max_positions": total,
        "max_direction": same,
        "risk_ratio": request.risk_ratio,
    }

    # For V3 LLM arms whose theoretical cadence exceeds max_calls, count exact zero-token eligible windows.
    v3_llm_eligible_total = 0
    for version in prepared_versions:
        if needs_replay_llm(version) and version.get("mode") == "candidate_portfolio_v3":
            theo = (end - start) // (version["cadence_minutes"] * 60_000)
            if theo > max_calls:
                arm_risk_check, arm_rr_check = resolve_version_risk_dict(risk, version, universe_size=len(data[0]))
                if arm_rr_check is not None:
                    arm_risk_check["risk_ratio"] = arm_rr_check
                counts = count_v3_eligible_windows(
                    version, request, data=data, risk=arm_risk_check,
                    instrument_specs=instrument_specs, oi_history=oi_history,
                    cost_model=eff_cost_model, sub_bars_1m=sub_bars_1m,
                )
                v3_llm_eligible_total += counts["eligible_windows"]
            else:
                v3_llm_eligible_total += theo
    if non_v3_llm_batches + v3_llm_eligible_total > max_calls:
        raise ValueError(
            f"This job allows at most {max_calls} model decision windows "
            f"(estimated {non_v3_llm_batches + v3_llm_eligible_total} eligible windows). "
            "Shorten the date range or raise max_llm_calls."
        )

    arms = []
    arm_effective_risks: dict[str, dict[str, Any]] = {}
    blind_audits: dict[str, dict[str, Any]] = {}
    repeat_stabilities: dict[str, dict[str, Any]] = {}
    repeat_n = max(1, int(getattr(request, "repeat_trials", 1) or 1))
    anon_req = str(getattr(request, "anonymization_mode", "off") or "off")
    job_budget: dict[str, Any] = {"attempts": 0, "budget_halted": False}
    for index, version in enumerate(prepared_versions):
        arm_risk, arm_risk_ratio = resolve_version_risk_dict(risk, version, universe_size=len(data[0]))
        if arm_risk_ratio is not None:
            arm_risk["risk_ratio"] = arm_risk_ratio
        vid_key = str(version.get("id") or f"arm_{index}")
        arm_effective_risks[vid_key] = dict(arm_risk)
        uses_llm = needs_replay_llm(version)
        runtime = (
            fn_res_model(version)
            if (uses_llm and llm_call_fn is None)
            else ({} if not uses_llm else {"model": f"injected-{version['mode']}"})
        )
        with_news = request.news_events == "context" or (request.news_events == "compare" and index == 1)
        primary_anon = "masked_price_normalized" if anon_req == "masked_price_normalized" else "off"
        arm_res = fn_run_ver(
            version,
            request,
            data=data,
            warehouse=wh,
            runtime=runtime,
            risk=arm_risk,
            progress=lambda step, _idx=index: progress(_idx * ((end - start) // BAR_MS) + step),
            llm_call_fn=llm_call_fn,
            instrument_specs=instrument_specs,
            oi_history=oi_history,
            news_event_venue=venue if with_news else "",
            cost_model=eff_cost_model,
            sub_bars_1m=sub_bars_1m,
            anonymization_mode=primary_anon,
            job_budget=job_budget,
            trial_index=0,
        )
        if uses_llm and anon_req == "paired_audit":
            blind_arm = fn_run_ver(
                version,
                request,
                data=data,
                warehouse=wh,
                runtime=runtime,
                risk=arm_risk,
                progress=lambda _step: None,
                llm_call_fn=llm_call_fn,
                instrument_specs=instrument_specs,
                oi_history=oi_history,
                news_event_venue="",
                cost_model=eff_cost_model,
                sub_bars_1m=sub_bars_1m,
                anonymization_mode="masked_price_normalized",
                job_budget=job_budget,
                trial_index=0,
            )
            blind_audits[vid_key] = compute_blind_audit(arm_res, blind_arm)
            arm_res["blind_audit"] = blind_audits[vid_key]
        if uses_llm and repeat_n > 1:
            trial_arms = [arm_res]
            for t_idx in range(1, repeat_n):
                trial_arms.append(
                    fn_run_ver(
                        version,
                        request,
                        data=data,
                        warehouse=wh,
                        runtime=runtime,
                        risk=arm_risk,
                        progress=lambda _step: None,
                        llm_call_fn=llm_call_fn,
                        instrument_specs=instrument_specs,
                        oi_history=oi_history,
                        news_event_venue=venue if with_news else "",
                        cost_model=eff_cost_model,
                        sub_bars_1m=sub_bars_1m,
                        anonymization_mode=primary_anon,
                        job_budget=job_budget,
                        trial_index=t_idx,
                    )
                )
            repeat_stabilities[vid_key] = compute_repeat_stability(trial_arms)
            arm_res["repeat_stability"] = repeat_stabilities[vid_key]
        arms.append(arm_res)

    comparison = fn_cmp(arms[0], arms[1]) if len(arms) == 2 else None
    for arm_res in arms:
        if isinstance(arm_res, dict):
            arm_res.pop("_full_decision_trace", None)
            arm_res.pop("_full_trades", None)

    limitations = build_replay_limitations(
        has_marks=data[2] is not None,
        has_sub_bars=bool(sub_bars_1m),
        eff_cost_model=eff_cost_model,
        news_events=request.news_events,
        arms=arms,
    )
    out: dict[str, Any] = {
        "venue": venue,
        "account_scope": resolved_account,
        "budget_usage": job_budget,
        "symbols": symbols_list,
        "arms": arms,
        "risk": {**risk, "risk_ratio": request.risk_ratio},
        "arm_effective_risks": arm_effective_risks,
        "market_manifest": market_manifest,
        "market_study": {symbol: market_study(data[1][symbol][1], start) for symbol in symbols_list},
        "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "limitations": limitations,
        "funding_symbols": [symbol for symbol, rows in data[3].items() if rows],
        "cost_model": eff_cost_model.to_dict() if eff_cost_model is not None else ExecutionCostModel().to_dict(),
        "sub_bars_1m_symbols": sorted(sub_bars_1m.keys()),
    }
    if comparison is not None:
        out["comparison"] = comparison
    return out
