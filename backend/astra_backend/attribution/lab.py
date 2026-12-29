"""Controlled factorial AI Attribution Lab orchestrator."""
from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astra_backend.attribution.placebo import run_random_veto_placebo
from astra_backend.attribution.waterfall import compute_ai_attribution
from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.anonymizer import compute_blind_audit, compute_repeat_stability
from astra_backend.replay.loader import (
    ReplayRequest,
    _load_replay_instrument_specs,
    _load_replay_oi,
    _load_replay_sub_bars_1m,
    _ms,
    _series,
    _spec_values,
)
from astra_backend.replay.simulator import _run_version
from astra_backend.sandbox.cost_model import ExecutionCostModel, calibrate_cost_model_from_trace
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_workbench import (
    ROOT,
    account_key,
    get_version,
    resolve_strategy_model,
    resolve_version_risk_dict,
)
from astra_backend.strategy_workbench_risk import resolved_suite_version
from astra_backend.trading_settings import config_path

FactorialArmMode = Literal[
    "quant_baseline",
    "ai_entry_only",
    "ai_exit_only",
    "ai_full",
    "council_veto",
    "blind_audit",
]


class AIAttributionLabRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version_id: str = Field(min_length=1, max_length=128)
    symbols: list[str] = Field(default_factory=list, max_length=8)
    start: date
    end: date
    initial_equity: float = Field(default=10_000.0, gt=0, le=100_000_000)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.1)
    max_total_tokens: int = Field(default=500_000, ge=1_000, le=50_000_000)
    max_cost_usd: float = Field(default=5.0, gt=0.0, le=500.0)
    max_llm_calls: int = Field(default=200, ge=1, le=2_000)
    cache_policy: Literal["reuse", "bypass_read", "no_write"] = "reuse"
    use_calibrated_costs: bool = True
    require_mark: bool = False
    modes: list[FactorialArmMode] = Field(default_factory=lambda: ["quant_baseline", "ai_full"], min_length=1, max_length=6)
    run_placebo: bool = True
    placebo_trials: int = Field(default=20, ge=5, le=50)
    repeat_trials: int = Field(default=1, ge=1, le=5)
    family_trials: int = Field(default=1, ge=1, le=500)
    model_cutoff_date: Optional[date] = None

    @model_validator(mode="after")
    def _validate_range(self) -> "AIAttributionLabRequest":
        if not 1 <= (self.end - self.start).days <= 366:
            raise ValueError("Attribution interval must be from 1 to 366 days (exclusive end date)")
        if len(set(self.modes)) != len(self.modes):
            raise ValueError("Choose distinct factorial arm modes")
        return self


def _strip_internal(arm: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in arm.items() if not k.startswith("_")}


def run_ai_attribution_lab(
    request: AIAttributionLabRequest,
    *,
    venue: str,
    risk: dict[str, Any],
    llm_call_fn: Optional[Callable[..., Any]] = None,
    warehouse: Optional[MarketReplayWarehouse] = None,
    cost_model: Optional[ExecutionCostModel] = None,
    account_scope: Optional[str] = None,
    pinned_version: Optional[dict[str, Any]] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Run controlled factorial AI attribution on a single frozen market manifest & risk snapshot."""
    fn_get_version = replay_attr("get_version", get_version)
    fn_series = replay_attr("_series", _series)
    fn_specs = replay_attr("_load_replay_instrument_specs", _load_replay_instrument_specs)
    fn_oi = replay_attr("_load_replay_oi", _load_replay_oi)
    fn_sub_bars = replay_attr("_load_replay_sub_bars_1m", _load_replay_sub_bars_1m)
    fn_spec_vals = replay_attr("_spec_values", _spec_values)
    fn_cost_cal = replay_attr("calibrate_cost_model_from_trace", calibrate_cost_model_from_trace)
    fn_res_model = replay_attr("resolve_strategy_model", resolve_strategy_model)
    wh_cls = replay_attr("MarketReplayWarehouse", MarketReplayWarehouse)
    cfg_path_fn = replay_attr("config_path", config_path)
    root_dir = replay_attr("ROOT", ROOT)

    resolved_account = account_scope if account_scope is not None else account_key()
    if isinstance(pinned_version, dict) and pinned_version.get("id") == request.version_id:
        base_ver = copy.deepcopy(pinned_version)
    else:
        raw_ver = fn_get_version(request.version_id)
        if str(raw_ver.get("mode") or "") != "candidate_portfolio_v3":
            raise ValueError("AI Attribution Lab currently requires a V3 (candidate_portfolio_v3) strategy version")
        base_ver = resolved_suite_version(raw_ver, resolved_account) if raw_ver.get("suite") else copy.deepcopy(raw_ver)

    start, end = _ms(request.start), _ms(request.end)
    path = cfg_path_fn(root_dir).with_name(DEFAULT_DB_PATH.name)
    wh = warehouse or wh_cls(path)
    data = fn_series(wh, venue, request.symbols, start, end)
    if request.require_mark and data[2] is None:
        raise ValueError(f"Incomplete aligned {venue} 15m mark candles. Import mark history first.")
    symbols_list = list(data[0])
    instrument_specs = fn_specs(symbols_list)
    oi_history = fn_oi(wh, venue, symbols_list, start, end)
    sub_bars_1m = fn_sub_bars(wh, venue, symbols_list, start, end, prefer_mark=data[2] is not None)
    ct_map = {
        canonical_base(sym): fn_spec_vals(instrument_specs.get(canonical_base(sym)))[0]
        for sym in symbols_list
    }
    eff_cost_model = cost_model
    if eff_cost_model is None and request.use_calibrated_costs:
        eff_cost_model = fn_cost_cal(venue=venue, ct_val_by_base=ct_map)

    from scripts.risk_constants import DEFAULTS, effective_max_positions

    total, same = effective_max_positions(
        len(symbols_list), cap=risk["max_positions"], same_direction_cap=risk["max_direction"],
    )
    merged_risk = {
        "max_portfolio_open_r": DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"],
        "max_initial_entry_r": DEFAULTS["ASTRA_MAX_INITIAL_ENTRY_RISK_R"],
        **risk,
        "max_positions": total,
        "max_direction": same,
        "risk_ratio": request.risk_ratio,
    }
    arm_risk, arm_rr = resolve_version_risk_dict(merged_risk, base_ver, universe_size=len(symbols_list))
    if arm_rr is not None:
        arm_risk["risk_ratio"] = arm_rr

    replay_req = ReplayRequest(
        version_ids=[base_ver["id"]],
        symbols=symbols_list,
        start=request.start,
        end=request.end,
        initial_equity=request.initial_equity,
        risk_ratio=request.risk_ratio,
        max_total_tokens=request.max_total_tokens,
        max_cost_usd=request.max_cost_usd,
        max_llm_calls=request.max_llm_calls,
        cache_policy=request.cache_policy,
        use_calibrated_costs=request.use_calibrated_costs,
        require_mark=request.require_mark,
        model_cutoff_date=request.model_cutoff_date,
    )

    llm_runtime = (
        {"model": f"injected-{base_ver['mode']}"}
        if llm_call_fn is not None
        else fn_res_model({**base_ver, "veto_mode": "llm_veto"})
    )

    # Always run pure quant baseline first so every AI arm has an exact controlled baseline
    ordered_modes = ["quant_baseline"] + [m for m in request.modes if m != "quant_baseline"]
    raw_arms: dict[str, dict[str, Any]] = {}
    repeat_map: dict[str, dict[str, Any]] = {}

    job_budget: dict[str, Any] = {"attempts": 0, "budget_halted": False}
    for arm_idx, arm_mode in enumerate(ordered_modes):
        if callable(progress_cb):
            progress_cb({"stage": f"arm:{arm_mode}", "completed_arms": arm_idx, "total_arms": len(ordered_modes)})
        if arm_mode == "quant_baseline":
            ver = {**base_ver, "veto_mode": "deterministic", "council_enabled": False}
            rt: dict[str, Any] = {}
            ai_scope = "full"
            anon_mode = "off"
        elif arm_mode == "ai_entry_only":
            ver = {**base_ver, "veto_mode": "llm_veto", "council_enabled": False}
            rt = llm_runtime
            ai_scope = "entry_only"
            anon_mode = "off"
        elif arm_mode == "ai_exit_only":
            ver = {**base_ver, "veto_mode": "llm_veto", "council_enabled": False}
            rt = llm_runtime
            ai_scope = "exit_only"
            anon_mode = "off"
        elif arm_mode == "council_veto":
            ver = {**base_ver, "veto_mode": "council_veto", "council_enabled": True}
            rt = llm_runtime
            ai_scope = "full"
            anon_mode = "off"
        elif arm_mode == "blind_audit":
            ver = {**base_ver, "veto_mode": "llm_veto", "council_enabled": False}
            rt = llm_runtime
            ai_scope = "full"
            anon_mode = "masked_price_normalized"
        else:  # ai_full
            ver = {**base_ver, "veto_mode": "llm_veto", "council_enabled": False}
            rt = llm_runtime
            ai_scope = "full"
            anon_mode = "off"

        arm_res = _run_version(
            ver,
            replay_req,
            data=data,
            warehouse=wh,
            runtime=rt,
            risk=arm_risk,
            progress=lambda _step: None,
            llm_call_fn=llm_call_fn,
            instrument_specs=instrument_specs,
            oi_history=oi_history,
            cost_model=eff_cost_model,
            sub_bars_1m=sub_bars_1m,
            anonymization_mode=anon_mode,
            job_budget=job_budget,
            trial_index=0,
            ai_scope=ai_scope,
            keep_full_records=True,
        )
        raw_arms[arm_mode] = arm_res

        if arm_mode != "quant_baseline" and request.repeat_trials > 1:
            trials = [arm_res]
            for t_idx in range(1, request.repeat_trials):
                trials.append(
                    _run_version(
                        ver,
                        replay_req,
                        data=data,
                        warehouse=wh,
                        runtime=rt,
                        risk=arm_risk,
                        progress=lambda _step: None,
                        llm_call_fn=llm_call_fn,
                        instrument_specs=instrument_specs,
                        oi_history=oi_history,
                        cost_model=eff_cost_model,
                        sub_bars_1m=sub_bars_1m,
                        anonymization_mode=anon_mode,
                        job_budget=job_budget,
                        trial_index=t_idx,
                        ai_scope=ai_scope,
                        keep_full_records=True,
                    )
                )
            repeat_map[arm_mode] = compute_repeat_stability(trials)

    if callable(progress_cb):
        progress_cb({"stage": "attribution", "completed_arms": len(ordered_modes), "total_arms": len(ordered_modes)})
    blind_audit_res = (
        compute_blind_audit(raw_arms["ai_full"], raw_arms["blind_audit"])
        if ("ai_full" in raw_arms and "blind_audit" in raw_arms)
        else None
    )

    span_days = max(1, (request.end - request.start).days)
    baseline_arm = raw_arms["quant_baseline"]
    attributions: dict[str, dict[str, Any]] = {}
    frontier: list[dict[str, Any]] = []

    for arm_mode, arm_res in raw_arms.items():
        if arm_mode == "quant_baseline":
            continue
        placebo = (
            run_random_veto_placebo(
                version=base_ver,
                request=replay_req,
                data=data,
                risk=arm_risk,
                instrument_specs=instrument_specs,
                oi_history=oi_history,
                cost_model=eff_cost_model,
                sub_bars_1m=sub_bars_1m,
                ai_arm=arm_res,
                n_trials=request.placebo_trials,
            )
            if request.run_placebo
            else None
        )
        attr = compute_ai_attribution(
            baseline_arm=baseline_arm,
            ai_arm=arm_res,
            initial_equity=Decimal(str(request.initial_equity)),
            span_days=span_days,
            family_trials=request.family_trials,
            placebo_summary=placebo,
            blind_audit=blind_audit_res if arm_mode in {"ai_full", "blind_audit"} else None,
            repeat_stability=repeat_map.get(arm_mode),
        )
        health = arm_res.get("inference_health") or {}
        usable = bool(health.get("attempted_batches") and not job_budget["budget_halted"]
                      and not health.get("budget_halted") and (health.get("inference_coverage_pct") or 0) >= 95)
        attr["usable"] = usable
        attributions[arm_mode] = attr
        frontier.append({
            "arm": arm_mode,
            "usable": usable,
            "replay_equivalent_cost_usd": attr["replay_equivalent_cost_usd"],
            "model": arm_res.get("model"),
            "gross_ai_delta_usdt": attr["gross_ai_delta_usdt"],
            "actual_llm_cost_usd": attr["actual_llm_cost_usd"],
            "net_ai_value_usdt": attr["net_ai_value_usdt"],
            "break_even_equity_usdt": attr["break_even_equity_usdt"],
            "roi_verdict": attr["roi_verdict"],
            "beats_placebo_p90": bool((placebo or {}).get("beats_placebo_p90")),
            "ai_vs_placebo_percentile": (placebo or {}).get("ai_vs_placebo_percentile"),
            "ci95_significant": bool(attr["statistical_rigor"]["paired_weekly_bootstrap_utc_95ci"]["significant"]),
            "inference_coverage_pct": health.get("inference_coverage_pct") if health.get("attempted_batches") else None,
            "verdict_flip_rate_pct": (blind_audit_res or {}).get("verdict_flip_rate_pct") if arm_mode in {"ai_full", "blind_audit"} else None,
        })

    return {
        "attribution_schema": 2,
        "account_scope": resolved_account,
        "budget_usage": job_budget,
        "venue": venue,
        "version_id": base_ver["id"],
        "version_name": base_ver.get("name"),
        "symbols": symbols_list,
        "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "span_days": span_days,
        "effective_risk": dict(arm_risk),
        "arms": {k: _strip_internal(v) for k, v in raw_arms.items()},
        "attributions": attributions,
        "blind_audit": blind_audit_res,
        "cost_efficiency_frontier": frontier,
    }
