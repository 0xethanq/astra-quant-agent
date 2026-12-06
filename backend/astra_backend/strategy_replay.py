"""Portfolio replay for saved strategies using point-in-time public market data."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, time, timezone
import hashlib
import json
from time import time as unix_time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.sandbox.replay import PointInTimeReplayEngine
from astra_backend.trading_settings import config_path
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model
from scripts.factors.dual_engine import TREND_GUARD_V1, compute_4h_features
from scripts.factors.strategy_rules import evaluate_rule_pool
from scripts.order_risk import validate_quote_geometry_and_rr
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk

BAR_MS = 15 * 60_000
FOUR_HOURS_MS = 16 * BAR_MS


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version_ids: list[str] = Field(min_length=1, max_length=2)
    symbols: list[str] = Field(default_factory=list, max_length=8)
    start: date
    end: date
    initial_equity: float = Field(default=10_000, gt=0, le=100_000_000)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.1)

    @model_validator(mode="after")
    def validate_window(self):
        if not 1 <= (self.end - self.start).days <= 366:
            raise ValueError("Replay interval must be from 1 to 366 days (exclusive end date)")
        if len(set(self.version_ids)) != len(self.version_ids):
            raise ValueError("Choose distinct strategy versions")
        return self


def _ms(day: date) -> int:
    return int(datetime.combine(day, time(), tzinfo=timezone.utc).timestamp() * 1000)


def _model_decisions(messages: list, runtime: dict, warehouse: MarketReplayWarehouse) -> dict:
    from astra_backend.llm_manager import execute_llm_request
    from scripts.evolution.review_context import repair_json_object

    context = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    config_identity = {key: runtime.get(key) for key in ("model", "base_url", "api_format", "reasoning_effort")}
    digest = hashlib.sha256((context + json.dumps(config_identity, sort_keys=True)).encode()).hexdigest()
    model = runtime["model"]
    cached = warehouse.get_cached_llm_response(digest, model)
    if cached:
        return cached["response"]
    content, _, _, latency = execute_llm_request(
        messages, model=model, base_url=runtime["base_url"], api_key=runtime["api_key"],
        api_format=runtime.get("api_format"), reasoning_effort=runtime.get("reasoning_effort"),
        temperature=0, response_format={"type": "json_object"}, timeout=60, allow_fallback=False,
    )
    try:
        response = json.loads(content)
    except ValueError:
        response, _ = repair_json_object(content=content)
    if not isinstance(response, dict):
        raise ValueError("Model response is not a JSON object")
    warehouse.put_cached_llm_response(digest, model, response, latency_ms=latency)
    return response


def _backfill_recent(warehouse, venue, symbol, bar, start, bar_ms):
    from astra_backend.editions import get_edition
    from astra_backend.exchanges.registry import get_adapter
    from scripts.market_data_service import fetch_candles

    if venue != get_edition().venue:
        return
    limit = (int(unix_time() * 1000) - start) // bar_ms + 2
    if not 0 < limit <= get_adapter(venue).capabilities.max_candle_limit:
        return
    rows = [[int(row[0]), *(float(value) for value in row[1:6])]
            for row in fetch_candles(symbol, bar=bar, limit=limit, timeout=8) if len(row) >= 9 and row[8] == "1"]
    if rows:
        warehouse.ingest_candles(venue, symbol, bar, rows)


def _series(warehouse, venue, symbols, start, end):
    from scripts.instrument_pool import load_instruments

    native = {canonical_base(row["instId"]): row["instId"] for row in load_instruments()}
    if not symbols:
        symbols = list(native)[:3]
    if not symbols:
        raise ValueError("The instrument pool is empty")
    unknown = [name for name in symbols if canonical_base(name) not in native]
    if unknown:
        raise ValueError(f"Symbols outside the configured instrument pool: {', '.join(unknown)}")
    symbols = list(dict.fromkeys(native[canonical_base(name)] for name in symbols))
    minutes, four_hours, marks, funding = {}, {}, {}, {}
    for symbol in symbols:
        # Warehouse timestamps are candle opens; the end of a replay is exclusive.
        ticks = list(range(start, end, BAR_MS))
        rows = warehouse.query_candles(venue, symbol, "15m", start, end - BAR_MS, limit=36_000)
        if [row[0] for row in rows] != ticks:
            _backfill_recent(warehouse, venue, symbol, "15m", start, BAR_MS)
            rows = warehouse.query_candles(venue, symbol, "15m", start, end - BAR_MS, limit=36_000)
        if [row[0] for row in rows] != ticks:
            raise ValueError(f"Incomplete {venue} 15m history for {symbol}. Import the requested date range first.")
        warmup = start - 100 * FOUR_HOURS_MS
        expected_4h = list(range(warmup, end, FOUR_HOURS_MS))
        history = warehouse.query_candles(venue, symbol, "4h", warmup, end - FOUR_HOURS_MS, limit=2400)
        if [row[0] for row in history] != expected_4h:
            _backfill_recent(warehouse, venue, symbol, "4H", warmup, FOUR_HOURS_MS)
            history = warehouse.query_candles(venue, symbol, "4h", warmup, end - FOUR_HOURS_MS, limit=2400)
        if [row[0] for row in history] != expected_4h:
            raise ValueError(f"Missing 4H warm-up history for {symbol}. Import at least 17 prior days.")
        minutes[symbol] = rows
        four_hours[symbol] = ([row[0] + FOUR_HOURS_MS for row in history], history)
        mark = warehouse.query_candles(f"{venue}-mark", symbol, "15m", start, end - BAR_MS, limit=36_000)
        if [row[0] for row in mark] == [row[0] for row in rows]:
            marks[symbol] = mark
        funding[symbol] = warehouse.query_funding_history(venue, symbol, start, end, limit=10_000)
    return minutes, four_hours, marks if len(marks) == len(symbols) else None, funding


def _run_version(version: dict, request: ReplayRequest, *, data, warehouse, runtime, risk: dict, progress) -> dict:
    from scripts.brain.veto import build_veto_prompts, merge_veto_results

    mode = version["mode"]
    minutes, four_hours, marks, funding = data
    engine = PointInTimeReplayEngine(initial_balance=request.initial_equity)
    cadence_ms = version["cadence_minutes"] * 60_000
    decisions = Counter()
    entry_policy = version.get("entry_policy", "original")
    if entry_policy == TREND_GUARD_V1:
        decisions["entry_guard_blocked"] = 0
    owned: dict[str, dict] = {}
    step_count = 0
    if mode == "llm":
        from scripts.ai_brain_trader import get_effective_system_prompt

        prompt = get_effective_system_prompt(profile=version["prompt_snapshot"], override_text=version["prompt_override"])

    def step(adapter, timestamp):
        nonlocal step_count
        step_count += 1
        if step_count % 24 == 0:
            progress(step_count)
        as_of = timestamp + BAR_MS
        live = {p["base"]: p for p in adapter.positions()}
        if version["exit_policy"] == "chandelier":
            for base, position in live.items():
                if base not in owned:
                    continue
                plan = owned[base]
                price = position["mark_price"]
                long = position["side"] == "long"
                plan["watermark"] = max(plan["watermark"], price) if long else min(plan["watermark"], price)
                stop = (plan["watermark"] - plan["distance"]) if long else (plan["watermark"] + plan["distance"])
                adapter.tighten_stop(base, position["side"], stop)
        if as_of % cadence_ms:
            return []

        packages = []
        row_idx = (timestamp - _ms(request.start)) // BAR_MS
        for symbol, (times, history) in four_hours.items():
            close_idx = bisect_right(times, as_of)
            features = compute_4h_features(history[max(0, close_idx - 100):close_idx], exclude_live_bar=False)
            price = minutes[symbol][row_idx][4]
            packages.append({"instId": symbol, "price": price, "features_4h": features, "precision": 8,
                             "name": canonical_base(symbol)})
        candidates = {}
        if mode != "llm":
            signals, triggered, btc = evaluate_rule_pool(packages, version.get("rules"),
                                                        min_net_rr=risk["min_rr"], max_gross_rr=risk["max_rr"],
                                                        entry_policy=entry_policy)
            for signal in signals.values():
                if reason := signal.get("entry_guard_block"):
                    decisions["entry_guard_blocked"] += 1
                    decisions[f"entry_guard_{reason}"] += 1
            candidates = {row["instId"]: row for row in triggered}
            if mode == "hybrid" and triggered:
                sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p["name"] in live}
                system, user = build_veto_prompts(triggered, signals, packages, set(sides), sides, btc, str(as_of))
                response = decide(system, user)
                candidates = merge_veto_results(signals, response, packages)["decisions"]
        else:
            context = [{"symbol": p["instId"], "price": p["price"],
                        "4h": {key: value for key, value in p["features_4h"].items() if key != "trend_guard_4h"},
                        "15m": minutes[p["instId"]][max(0, row_idx - 11):row_idx + 1]} for p in packages]
            user = json.dumps({"as_of": as_of, "equity": adapter.equity, "positions": list(live.values()),
                               "risk_budget": risk,
                               "market": context}, ensure_ascii=False)
            response = decide(prompt, user)
            candidates = response.get("decisions") or {}
            if not isinstance(candidates, dict):
                decisions["invalid_outputs"] += 1
                return []

        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in adapter.list_protective_orders()
            if leg["state"] == "live" and leg.get("sl_trigger_px")
        }
        open_risk = estimate_portfolio_open_risk_r(
            all_factors=[
                {"instId": pos["instId"], "ctVal": pos["ct_val"],
                 "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                              "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
                for base, pos in live.items()
            ],
            trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=request.risk_ratio,
            max_risk_per_trade_usdt=risk["risk_usdt"],
        )
        one_r = adapter.equity * request.risk_ratio
        if risk["risk_usdt"] > 0:
            one_r = min(one_r, risk["risk_usdt"])
        orders = []
        for p in packages:
            base, symbol = p["name"], p["instId"]
            d = candidates.get(symbol) or {}
            action = d.get("action") if isinstance(d, dict) else None
            decisions[action if action in {"BUY_LONG", "SELL_SHORT"} else "WAIT"] += 1
            if action not in {"BUY_LONG", "SELL_SHORT"} or base in live:
                continue
            try:
                entry, stop, target = (float(d[key]) for key in ("entry_price", "stop_loss_price", "take_profit_price"))
                confidence = float(d.get("confidence", 0))
            except (KeyError, ValueError, TypeError):
                decisions["invalid_outputs"] += 1
                continue
            # Match production market-entry re-anchoring at the replay execution quote.
            price = p["price"]
            stop, target = stop + price - entry, target + price - entry
            ok, _, rr = validate_quote_geometry_and_rr(action, price, target, stop, confidence=confidence,
                                                       min_rr_floor=risk["min_rr"])
            if not ok or rr < risk["min_rr"] or (risk["max_rr"] > 0 and rr > risk["max_rr"]):
                decisions["risk_rejected"] += 1
                continue
            scale = float(d.get("veto_risk_scale") or 1) if mode == "hybrid" else 1.0
            side = "long" if action == "BUY_LONG" else "short"
            same_side = sum(pos["side"] == side for pos in live.values()) + sum(o["pos_side"] == side for o in orders)
            remaining_r = risk["max_portfolio_open_r"] - open_risk
            if (len(live) + len(orders) >= risk["max_positions"] or same_side >= risk["max_direction"]
                    or remaining_r <= 0.15):
                decisions["risk_rejected"] += 1
                continue
            free_margin = adapter.equity - sum(pos["margin_locked"] for pos in live.values())
            free_margin -= sum(o["contracts"] * o["price"] / risk["leverage"] for o in orders)
            sizing, risk_usdt, _ = size_for_stop_risk(
                equity_usdt=adapter.equity, entry_px=price, stop_px=stop, ct_val=1, leverage=risk["leverage"],
                step_sz=0.000001, min_sz=0.000001, max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
                risk_per_trade_ratio=request.risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
                risk_scale=min(scale * risk["max_initial_entry_r"], remaining_r),
            ) if free_margin > 0 else (0, 0, 0)
            if sizing <= 0:
                decisions["risk_rejected"] += 1
                continue
            open_risk += risk_usdt / one_r
            atr = float(d.get("atr_4h") or p["features_4h"].get("atr_4h") or 0)
            distance = atr * float(d.get("trail_atr_mult") or 3)
            if distance > 0:
                owned[base] = {"watermark": price, "distance": distance}
            orders.append({"symbol": symbol, "action": action, "contracts": sizing, "price": price,
                           "order_type": "market", "pos_side": side, "leverage": risk["leverage"],
                           "stop_loss_price": stop, "take_profit_price": target})
        return orders

    def decide(system, user):
        decisions["model_batches"] += 1
        try:
            return _model_decisions([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                    runtime, warehouse)
        except Exception:
            decisions["model_failures"] += 1
            return {}

    report = engine.run_replay(minutes, step, mark_candles=marks, funding_by_symbol=funding).to_dict()
    if decisions["model_batches"] and decisions["model_batches"] == decisions["model_failures"]:
        raise ValueError("Every model decision window failed. Check model availability before rerunning.")
    curve = report["equity_curve"]
    report["equity_curve"] = curve[:-1:max(1, len(curve) // 250)] + curve[-1:]
    report["fees_usdt"] = round(sum(float(row["fee"]) + float(row["entry_fee"]) for row in report["trades"]), 6)
    report["trades"] = report["trades"][-100:]
    return {"version_id": version["id"], "name": version["name"], "mode": mode, "metrics": report,
            "model": runtime.get("model"), "decisions": dict(decisions)}


def run_strategy_replay(request: ReplayRequest, *, venue: str, risk: dict, progress) -> dict[str, Any]:
    versions = [get_version(key) for key in request.version_ids]
    start, end = _ms(request.start), _ms(request.end)
    model_batches = sum((end - start) // (v["cadence_minutes"] * 60_000) for v in versions if v["mode"] != "quant")
    if model_batches > 200:
        raise ValueError("This job allows at most 200 model decision windows. Shorten the date range.")
    path = config_path(ROOT).with_name(DEFAULT_DB_PATH.name)
    warehouse = MarketReplayWarehouse(path)
    data = _series(warehouse, venue, request.symbols, start, end)
    from scripts.risk_constants import DEFAULTS, effective_max_positions

    total, same = effective_max_positions(
        len(data[0]), cap=risk["max_positions"], same_direction_cap=risk["max_direction"],
    )
    risk = {
        "max_portfolio_open_r": DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"],
        "max_initial_entry_r": DEFAULTS["ASTRA_MAX_INITIAL_ENTRY_RISK_R"],
        **risk, "max_positions": total, "max_direction": same, "risk_ratio": request.risk_ratio,
    }
    arms = []
    for index, version in enumerate(versions):
        runtime = resolve_strategy_model(version) if version["mode"] != "quant" else {}
        arms.append(_run_version(version, request, data=data, warehouse=warehouse, runtime=runtime, risk=risk,
                                 progress=lambda step: progress(index * ((end - start) // BAR_MS) + step)))
    return {
        "venue": venue, "symbols": list(data[0]), "arms": arms,
        "risk": {**risk, "risk_ratio": request.risk_ratio}, "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "limitations": ["15m bar execution with simulated fees and slippage", "Market entries only",
                        "Historical LLM context excludes news and order books",
                        "Managed exits replay initial TP/SL; live discretionary amendments are excluded"],
        "funding_symbols": [symbol for symbol, rows in data[3].items() if rows],
    }
