"""Two-phase zero-token replay preflight scanner and budget estimator (Pure AI)."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.llm.capabilities import estimate_spend_usd_decimal
from astra_backend.replay._shared import replay_attr
from astra_backend.replay.council_replay import resolve_replay_council_config
from astra_backend.replay.loader import (
    ReplayRequest,
    _load_replay_instrument_specs,
    _ms,
    _series,
    _spec_values,
)
from astra_backend.sandbox.cost_model import ExecutionCostModel, calibrate_cost_model_from_trace
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_models import ONLINE_STRATEGY_MODE
from astra_backend.strategy_workbench import (
    ROOT,
    account_key,
    get_version,
    resolve_strategy_model,
    resolve_version_risk_dict,
)
from astra_backend.strategy_workbench_risk import resolved_suite_version
from astra_backend.trading_settings import config_path

_AI_PROMPT_TOKENS_PER_SYMBOL = 650
_AI_COMPLETION_TOKENS = 420


def needs_replay_llm(version: dict[str, Any]) -> bool:
    return str(version.get("mode") or "") == ONLINE_STRATEGY_MODE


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
    """Zero-token preflight: count exact scheduled AI windows and estimate upper-bound budget."""
    fn_get_version = replay_attr("get_version", get_version)
    fn_series = replay_attr("_series", _series)
    fn_specs = replay_attr("_load_replay_instrument_specs", _load_replay_instrument_specs)
    fn_spec_vals = replay_attr("_spec_values", _spec_values)
    fn_cost_cal = replay_attr("calibrate_cost_model_from_trace", calibrate_cost_model_from_trace)
    fn_res_model = replay_attr("resolve_strategy_model", resolve_strategy_model)
    wh_cls = replay_attr("MarketReplayWarehouse", MarketReplayWarehouse)
    cfg_path_fn = replay_attr("config_path", config_path)
    root_dir = replay_attr("ROOT", ROOT)

    resolved_account = account_scope if account_scope is not None else account_key()
    versions = [fn_get_version(key) for key in request.version_ids]
    for ver in versions:
        if str(ver.get("mode") or "") != ONLINE_STRATEGY_MODE:
            raise ValueError("Only AI strategy versions can be replayed.")
    if lab_modes is not None:
        base = versions[0]
        expanded: list[dict[str, Any]] = []
        for mode_name in lab_modes:
            if mode_name == "compare_baseline":
                if len(versions) > 1:
                    expanded.append({**versions[1], "lab_mode": mode_name})
            elif mode_name == "council":
                expanded.append({**base, "lab_mode": mode_name, "council_enabled": True})
            else:
                expanded.append({**base, "lab_mode": mode_name})
        versions = expanded or [{**base, "lab_mode": "ai_full"}]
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
    ct_map = {
        canonical_base(sym): fn_spec_vals(instrument_specs.get(canonical_base(sym)))[0]
        for sym in symbols_list
    }
    if cost_model is None and request.use_calibrated_costs:
        fn_cost_cal(venue=venue, ct_val_by_base=ct_map)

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
        resolve_version_risk_dict(base_risk, ver, universe_size=len(symbols_list))
        cadence_ms = int(ver["cadence_minutes"]) * 60_000
        theoretical = max(0, (end - start) // cadence_ms)
        model_name = ""
        try:
            rt = fn_res_model(ver)
            model_name = str(rt.get("model") or "")
        except ValueError as exc:
            models_ready = False
            warnings.append(f"{ver.get('name') or ver.get('id')}: {exc}")
            model_name = str((ver.get("model_binding") or {}).get("model") or "")

        council_cfg = resolve_replay_council_config(ver)
        council_seats_count = 0
        per_call_in = max(1, len(symbols_list)) * _AI_PROMPT_TOKENS_PER_SYMBOL
        if council_cfg is not None:
            roles = council_cfg.get("roles") or {}
            all_seats = [
                seat for seat in roles.values()
                if isinstance(seat, dict) and seat.get("enabled", True)
            ]
            council_seats_count = max(1, len(all_seats))
            est_calls = theoretical * council_seats_count
            est_in = est_calls * per_call_in
            est_out = est_calls * _AI_COMPLETION_TOKENS
            cost_dec = Decimal("0.000000")
            pricing_known = True
            for seat in all_seats:
                s_model = str((seat or {}).get("model_id") or model_name or "")
                s_cost, s_known = estimate_spend_usd_decimal(
                    s_model, theoretical * per_call_in, theoretical * _AI_COMPLETION_TOKENS, 0,
                )
                cost_dec = (cost_dec + s_cost).quantize(Decimal("0.000001"))
                pricing_known = pricing_known and s_known
        else:
            est_calls = theoretical
            est_in = int(est_calls * per_call_in)
            est_out = int(est_calls * _AI_COMPLETION_TOKENS)
            cost_dec, pricing_known = estimate_spend_usd_decimal(model_name, est_in, est_out, 0)
            if bool(ver.get("council_enabled")):
                warnings.append(
                    f"{ver.get('name') or ver.get('id')}: council enabled but no active council roles found; using single-model"
                )

        copies = request.repeat_trials + int(request.anonymization_mode == "paired_audit")
        est_calls *= copies
        est_tok = (est_in + est_out) * copies
        cost_dec = (cost_dec * copies).quantize(Decimal("0.000001"))
        total_calls += est_calls
        total_tokens += est_tok
        total_cost = (total_cost + cost_dec).quantize(Decimal("0.000001"))
        if not pricing_known:
            warnings.append(f"{ver.get('name') or ver.get('id')}: model '{model_name or 'unknown'}' pricing unpriced in rate table")

        arms_out.append({
            "version_id": ver.get("id"),
            "name": ver.get("name"),
            "mode": ver.get("mode"),
            "lab_mode": raw_ver.get("lab_mode"),
            "cadence_minutes": ver.get("cadence_minutes"),
            "uses_llm": True,
            "model": model_name,
            "council_seats_count": council_seats_count,
            "theoretical_windows": theoretical,
            "eligible_windows": theoretical,
            "idle_windows": 0,
            "zero_token_idle_pct": 0.0,
            "estimated_calls_upper": est_calls,
            "estimated_tokens_upper": est_tok,
            "estimated_cost_usd": format(cost_dec, "f"),
            "pricing_known": pricing_known,
        })

    exceeds_calls = total_calls > request.max_llm_calls
    exceeds_tokens = total_tokens > request.max_total_tokens
    exceeds_cost = total_cost > Decimal(str(request.max_cost_usd))
    if exceeds_calls:
        warnings.append(f"Estimated calls ({total_calls}) exceed max_llm_calls ({request.max_llm_calls}). Shorten date range or raise budget.")
    if exceeds_tokens:
        warnings.append(f"Estimated tokens ({total_tokens}) exceed max_total_tokens ({request.max_total_tokens}).")
    if exceeds_cost:
        warnings.append(f"Estimated upper-bound cost (${format(total_cost, 'f')}) exceeds max_cost_usd (${request.max_cost_usd:.2f}).")

    return {
        "venue": venue,
        "account_scope": resolved_account,
        "symbols": symbols_list,
        "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "anonymization_mode": request.anonymization_mode,
        "repeat_trials": request.repeat_trials,
        "cache_policy": request.cache_policy,
        "arms": arms_out,
        "total_estimated_calls": total_calls,
        "total_estimated_tokens": total_tokens,
        "total_estimated_cost_usd": format(total_cost, "f"),
        "budget_limits": {
            "max_llm_calls": request.max_llm_calls,
            "max_total_tokens": request.max_total_tokens,
            "max_cost_usd": format(Decimal(str(request.max_cost_usd)).quantize(Decimal("0.01")), "f"),
        },
        "exceeds_budget": bool(exceeds_calls or exceeds_tokens or exceeds_cost),
        "models_ready": models_ready,
        "ready": bool(models_ready and not (exceeds_calls or exceeds_tokens or exceeds_cost)),
        "warnings": warnings,
    }
