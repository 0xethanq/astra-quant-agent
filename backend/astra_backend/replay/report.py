"""Multi-arm strategy replay orchestrator (`run_strategy_replay`)."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Optional

from astra_backend.exchanges.base import canonical_base
from astra_backend.replay._shared import replay_attr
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

    versions = [fn_get_version(key) for key in request.version_ids]
    if request.news_events != "off" and any(
        v["mode"] not in {"llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"} for v in versions
    ):
        raise ValueError("News replay requires PortfolioPlanV2 or V3")
    if request.news_events == "compare":
        versions = versions * 2
    start, end = _ms(request.start), _ms(request.end)

    def _needs_replay_llm(ver: dict) -> bool:
        m = str(ver.get("mode") or "")
        if m in {"quant", "quant_pure"}:
            return False
        if m == "candidate_portfolio_v3" and str(ver.get("veto_mode") or "").strip().lower() == "deterministic":
            return False
        return True

    model_batches = sum((end - start) // (v["cadence_minutes"] * 60_000) for v in versions if _needs_replay_llm(v))
    if model_batches > 200:
        raise ValueError("This job allows at most 200 model decision windows. Shorten the date range.")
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

    arms = []
    for index, version in enumerate(versions):
        arm_risk, arm_risk_ratio = resolve_version_risk_dict(risk, version, universe_size=len(data[0]))
        if arm_risk_ratio is not None:
            arm_risk["risk_ratio"] = arm_risk_ratio
        runtime = (
            fn_res_model(version)
            if (_needs_replay_llm(version) and llm_call_fn is None)
            else ({} if not _needs_replay_llm(version) else {"model": f"injected-{version['mode']}"})
        )
        with_news = request.news_events == "context" or (request.news_events == "compare" and index == 1)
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
        )
        if isinstance(arm_res, dict):
            arm_rob = arm_res.get("robustness") if isinstance(arm_res.get("robustness"), dict) else {}
            pb_trades: dict[str, list[dict[str, Any]]] = {}
            for tr in arm_res.get("trades") or []:
                if not isinstance(tr, dict) or "net_pnl" not in tr:
                    continue
                pb_key = str(tr.get("playbook") or "unspecified").strip()
                if pb_key:
                    pb_trades.setdefault(pb_key, []).append(tr)
            by_pb_rob: dict[str, dict[str, Any]] = {}
            for pb_key, rows in pb_trades.items():
                wins = sum(1 for r in rows if float(r.get("net_pnl") or 0.0) > 0)
                net_sum = round(sum(float(r.get("net_pnl") or 0.0) for r in rows), 4)
                by_pb_rob[pb_key] = {
                    "trades": len(rows),
                    "win_rate_pct": round((wins / len(rows)) * 100.0, 2) if rows else 0.0,
                    "net_pnl_usdt": net_sum,
                    "dsr": float(arm_rob["dsr"]) if arm_rob.get("dsr") is not None else None,
                    "pbo": float(arm_rob["pbo"]) if arm_rob.get("pbo") is not None else None,
                }
            if by_pb_rob:
                arm_res["by_playbook_robustness"] = by_pb_rob
        arms.append(arm_res)

    limitations = build_replay_limitations(
        has_marks=data[2] is not None,
        has_sub_bars=bool(sub_bars_1m),
        eff_cost_model=eff_cost_model,
        news_events=request.news_events,
        arms=arms,
    )
    out: dict[str, Any] = {
        "venue": venue,
        "symbols": symbols_list,
        "arms": arms,
        "risk": {**risk, "risk_ratio": request.risk_ratio},
        "market_manifest": market_manifest,
        "market_study": {symbol: market_study(data[1][symbol][1], start) for symbol in symbols_list},
        "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "limitations": limitations,
        "funding_symbols": [symbol for symbol, rows in data[3].items() if rows],
        "cost_model": eff_cost_model.to_dict() if eff_cost_model is not None else ExecutionCostModel().to_dict(),
        "sub_bars_1m_symbols": sorted(sub_bars_1m.keys()),
    }
    if len(arms) == 2:
        out["comparison"] = fn_cmp(arms[0], arms[1])
    return out
