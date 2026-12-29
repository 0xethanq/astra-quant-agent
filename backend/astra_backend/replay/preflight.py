"""Two-phase zero-token replay preflight scanner and budget estimator."""
from __future__ import annotations

from decimal import Decimal
import math
from typing import Any, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.llm.capabilities import estimate_spend_usd_decimal
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.council_replay import resolve_replay_council_config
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

_V3_PROMPT_TOKENS_BASE = 900
_V3_PROMPT_TOKENS_PER_CAND = 260
_V3_COMPLETION_TOKENS = 220
_V2_PROMPT_TOKENS_PER_SYMBOL = 650
_V2_COMPLETION_TOKENS = 420
_PATH_DIVERGENCE_MARGIN = 1.20


def needs_replay_llm(version: dict[str, Any]) -> bool:
    mode = str(version.get("mode") or "")
    if mode in {"quant", "quant_pure"}:
        return False
    if mode == "candidate_portfolio_v3" and str(version.get("veto_mode") or "").strip().lower() == "deterministic":
        return False
    return True


def count_v3_eligible_windows(
    version: dict[str, Any],
    request: ReplayRequest,
    *,
    data: Any,
    risk: dict[str, Any],
    instrument_specs: dict[str, dict[str, Any]],
    oi_history: dict[str, list[dict[str, Any]]],
    cost_model: Optional[ExecutionCostModel],
    sub_bars_1m: dict[str, list[list[Any]]],
) -> dict[str, int]:
    """Run a zero-token deterministic dry pass to measure exact V3 LLM-eligible windows."""
    dry_version = {
        **version,
        "veto_mode": "deterministic",
        "dynamic_weight_enabled": False,
    }
    arm = _run_version(
        dry_version,
        request,
        data=data,
        warehouse=None,
        runtime={},
        risk=risk,
        progress=lambda _step: None,
        instrument_specs=instrument_specs,
        oi_history=oi_history,
        cost_model=cost_model,
        sub_bars_1m=sub_bars_1m,
        dry_run_count_only=True,
    )
    health = arm.get("inference_health") or {}
    regular = int(health.get("regular_windows") or 0)
    eligible = int(health.get("eligible_windows") or 0)
    candidates_total = int(health.get("eligible_candidates_total") or 0)
    return {
        "regular_windows": regular,
        "eligible_windows": eligible,
        "idle_windows": max(0, regular - eligible),
        "candidates_total": candidates_total,
    }


def run_replay_preflight(
    request: ReplayRequest,
    *,
    venue: str,
    risk: dict[str, Any],
    warehouse: Optional[MarketReplayWarehouse] = None,
    cost_model: Optional[ExecutionCostModel] = None,
    account_scope: Optional[str] = None,
    lab_modes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Zero-token preflight: count exact eligible LLM windows and estimate upper-bound budget."""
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
    versions = [fn_get_version(key) for key in request.version_ids]
    if lab_modes is not None:
        base = versions[0]
        if base.get("mode") != "candidate_portfolio_v3":
            raise ValueError("AI attribution requires a V3 strategy")
        versions = [
            {**base, "lab_mode": mode,
             "veto_mode": "council_veto" if mode == "council_veto" else "llm_veto",
             "council_enabled": mode == "council_veto"}
            for mode in lab_modes if mode != "quant_baseline"
        ]
    request.validate_news_versions(versions)
    if request.news_events == "compare":
        versions = versions * 2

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
        len(data[0]), cap=risk["max_positions"], same_direction_cap=risk["max_direction"],
    )
    base_risk = {
        "max_portfolio_open_r": DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"],
        "max_initial_entry_r": DEFAULTS["ASTRA_MAX_INITIAL_ENTRY_RISK_R"],
        **risk,
        "max_positions": total,
        "max_direction": same,
        "risk_ratio": request.risk_ratio,
    }

    arms_out: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_calls = 0
    total_tokens = 0
    total_cost = Decimal("0.000000")

    models_ready = True
    for raw_ver in versions:
        ver = resolved_suite_version(raw_ver, resolved_account) if raw_ver.get("suite") else dict(raw_ver)
        arm_risk, arm_risk_ratio = resolve_version_risk_dict(base_risk, ver, universe_size=len(symbols_list))
        if arm_risk_ratio is not None:
            arm_risk["risk_ratio"] = arm_risk_ratio
        cadence_ms = int(ver["cadence_minutes"]) * 60_000
        theoretical = max(0, (end - start) // cadence_ms)
        uses_llm = needs_replay_llm(ver)
        model_name = ""
        if uses_llm:
            try:
                rt = fn_res_model(ver)
                model_name = str(rt.get("model") or "")
            except ValueError as exc:
                models_ready = False
                warnings.append(f"{ver.get('name') or ver.get('id')}: {exc}")
                model_name = str((ver.get("model_binding") or {}).get("model") or "")

        council_seats_count = 0
        if not uses_llm:
            eligible = 0
            idle = theoretical
            est_calls = 0
            est_in = 0
            est_out = 0
            cost_dec = Decimal("0.000000")
            pricing_known = True
        elif ver.get("mode") == "candidate_portfolio_v3":
            counts = count_v3_eligible_windows(
                ver, request, data=data, risk=arm_risk,
                instrument_specs=instrument_specs, oi_history=oi_history,
                cost_model=eff_cost_model, sub_bars_1m=sub_bars_1m,
            )
            eligible = counts["eligible_windows"]
            idle = counts["idle_windows"]
            cands_total = counts["candidates_total"]
            base_window_calls = (math.ceil(eligible * _PATH_DIVERGENCE_MARGIN) + 2) if eligible > 0 else 0
            avg_cands = (cands_total / eligible) if eligible > 0 else 1.0
            per_call_in = int(_V3_PROMPT_TOKENS_BASE + avg_cands * _V3_PROMPT_TOKENS_PER_CAND)
            council_cfg = resolve_replay_council_config(ver)
            council_requested = (
                str(ver.get("veto_mode") or "").strip().lower() == "council_veto" or bool(ver.get("council_enabled"))
            )
            if council_cfg is not None:
                roles = council_cfg.get("roles") or {}
                enabled_seats = [
                    seat for rid, seat in roles.items()
                    if rid != "cio" and isinstance(seat, dict) and seat.get("enabled")
                ]
                cio_seat = roles.get("cio") if isinstance(roles.get("cio"), dict) and roles["cio"].get("enabled") else None
                all_seats = list(enabled_seats) + ([cio_seat] if cio_seat else [])
                council_seats_count = max(1, len(all_seats))
                est_calls = base_window_calls * council_seats_count
                est_in = est_calls * per_call_in
                est_out = est_calls * _V3_COMPLETION_TOKENS
                cost_dec = Decimal("0.000000")
                pricing_known = True
                for seat in all_seats:
                    s_model = str((seat or {}).get("model_id") or model_name or "")
                    s_cost, s_known = estimate_spend_usd_decimal(
                        s_model,
                        base_window_calls * per_call_in,
                        base_window_calls * _V3_COMPLETION_TOKENS,
                        0,
                    )
                    cost_dec = (cost_dec + s_cost).quantize(Decimal("0.000001"))
                    pricing_known = pricing_known and s_known
            else:
                est_calls = base_window_calls
                est_in = est_calls * per_call_in
                est_out = est_calls * _V3_COMPLETION_TOKENS
                cost_dec, pricing_known = estimate_spend_usd_decimal(model_name, est_in, est_out, 0)
                if council_requested:
                    warnings.append(
                        f"{ver.get('name') or ver.get('id')}: council_veto requested but no enabled council roles found; falling back to single-model"
                    )
        else:
            eligible = theoretical
            idle = 0
            est_calls = theoretical
            est_in = int(est_calls * max(1, len(symbols_list)) * _V2_PROMPT_TOKENS_PER_SYMBOL)
            est_out = int(est_calls * _V2_COMPLETION_TOKENS)
            cost_dec, pricing_known = estimate_spend_usd_decimal(model_name, est_in, est_out, 0)

        idle_pct = round((idle / theoretical) * 100.0, 2) if theoretical > 0 else 0.0
        copies = request.repeat_trials + int(request.anonymization_mode == "paired_audit")
        est_calls *= copies
        est_tok = (est_in + est_out) * copies
        cost_dec *= copies
        within_calls = est_calls <= request.max_llm_calls
        within_tokens = est_tok <= request.max_total_tokens
        within_cost = cost_dec <= Decimal(str(request.max_cost_usd))
        if uses_llm and not pricing_known:
            warnings.append(f"{ver.get('name') or ver.get('id')}: model price unavailable. Cannot confirm budget.")

        total_calls += est_calls
        total_tokens += est_tok
        total_cost = (total_cost + cost_dec).quantize(Decimal("0.000001"))

        arms_out.append({
            "version_id": ver["id"],
            "name": ver.get("lab_mode") or ver.get("name") or ver["id"],
            "mode": ver.get("mode"),
            "veto_mode": ver.get("veto_mode"),
            "uses_llm": uses_llm,
            "model": model_name or None,
            "council_seats_count": council_seats_count,
            "theoretical_windows": theoretical,
            "eligible_windows": eligible,
            "idle_windows": idle,
            "zero_token_idle_pct": idle_pct,
            "estimated_calls_upper": est_calls,
            "estimated_tokens_upper": est_tok,
            "estimated_cost_usd": format(cost_dec, "f"),
            "pricing_known": pricing_known,
            "within_budget": bool(within_calls and within_tokens and within_cost),
        })

    ready = (
        models_ready and total_calls <= request.max_llm_calls
        and total_tokens <= request.max_total_tokens
        and total_cost <= Decimal(str(request.max_cost_usd))
        and all(a["within_budget"] and (a["pricing_known"] or not a["uses_llm"]) for a in arms_out)
    )
    if total_calls > request.max_llm_calls:
        warnings.append(
            f"Estimated LLM calls ({total_calls}) exceed max_llm_calls ({request.max_llm_calls})."
        )
    return {
        "account_scope": resolved_account,
        "venue": venue,
        "symbols": symbols_list,
        "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "arms": arms_out,
        "total_estimated_calls": total_calls,
        "total_estimated_tokens": total_tokens,
        "total_estimated_cost_usd": format(total_cost, "f"),
        "budget_limits": {
            "max_llm_calls": request.max_llm_calls,
            "max_total_tokens": request.max_total_tokens,
            "max_cost_usd": format(Decimal(str(request.max_cost_usd)).quantize(Decimal("0.000001")), "f"),
        },
        "ready": ready,
        "warnings": warnings,
    }
