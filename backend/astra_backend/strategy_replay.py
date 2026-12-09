"""Portfolio replay for saved strategies using point-in-time public market data."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, time, timezone
import hashlib
import json
from time import time as unix_time
from typing import Any, Callable, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astra_backend.exchanges.base import canonical_base
from astra_backend.sandbox.cost_model import ExecutionCostModel, calibrate_cost_model_from_trace
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.sandbox.replay import PointInTimeReplayEngine
from astra_backend.trading_settings import config_path
from astra_backend.strategy_workbench import ROOT, get_version, resolve_strategy_model
from scripts.backtest.robustness import compute_arm_robustness
from scripts.factors.dual_engine import TREND_GUARD_V1, compute_4h_features
from scripts.factors.range_repricing import (
    CONFIRMATION_WINDOW,
    RANGE_PLAYBOOK,
    RANGE_WINDOW,
    build_range_setup,
    closed_range_bars,
    range_pending_reason,
    range_price_valid,
)
from scripts.factors.strategy_rules import evaluate_rule_pool
from scripts.order_risk import validate_quote_geometry_and_rr
from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk

BAR_MS = 15 * 60_000
FOUR_HOURS_MS = 16 * BAR_MS
CACHE_KEY_VERSION = 2

_SPEC_OVERRIDE_KEYS = (
    "ctVal", "ct_val", "lotSz", "stepSz", "step_size",
    "minSz", "min_size", "tickSz", "tick_size", "maxLever", "max_leverage",
)


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version_ids: list[str] = Field(min_length=1, max_length=2)
    symbols: list[str] = Field(default_factory=list, max_length=8)
    start: date
    end: date
    initial_equity: float = Field(default=10_000, gt=0, le=100_000_000)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.1)
    max_total_tokens: int = Field(default=500_000, ge=1_000, le=50_000_000)
    max_cost_usd: float = Field(default=5.0, gt=0.0, le=500.0)
    news_events: Literal["off", "context", "compare"] = "off"
    use_calibrated_costs: bool = True
    require_mark: bool = False

    @model_validator(mode="after")
    def validate_window(self):
        if not 1 <= (self.end - self.start).days <= 366:
            raise ValueError("Replay interval must be from 1 to 366 days (exclusive end date)")
        if len(set(self.version_ids)) != len(self.version_ids):
            raise ValueError("Choose distinct strategy versions")
        if self.news_events == "compare" and len(self.version_ids) != 1:
            raise ValueError("News comparison uses one strategy version for both arms")
        return self


def _ms(day: date) -> int:
    return int(datetime.combine(day, time(), tzinfo=timezone.utc).timestamp() * 1000)


def _sf(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return num if num == num and num not in (float("inf"), float("-inf")) else default
    except (TypeError, ValueError):
        return default


def _estimate_messages_tokens(messages: list) -> int:
    raw = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return max(1, len(raw) // 4)


def _estimate_cost_usd(prompt_tokens: int, completion_tokens: int) -> float:
    return round((max(0, prompt_tokens) * 1.5 + max(0, completion_tokens) * 6.0) / 1_000_000.0, 6)


def _model_decisions(
    messages: list,
    runtime: dict,
    warehouse: MarketReplayWarehouse,
    *,
    schema_version: str = "legacy",
    cache_meta: Optional[dict] = None,
    response_format: Optional[dict] = None,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    usage_tracker: Optional[dict] = None,
    max_total_tokens: int = 500_000,
    max_cost_usd: float = 5.0,
) -> dict:
    from astra_backend.llm_manager import execute_llm_request
    from scripts.evolution.review_context import repair_json_object

    context = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    config_identity = {
        **{key: runtime.get(key) for key in ("model", "base_url", "api_format", "reasoning_effort")},
        "cache_key_version": CACHE_KEY_VERSION,
        "schema_version": schema_version,
        "strategy_meta": cache_meta or {},
    }
    digest = hashlib.sha256((context + json.dumps(config_identity, sort_keys=True)).encode()).hexdigest()
    model = str(runtime.get("model") or "custom-replay-model")
    cached = warehouse.get_cached_llm_response(digest, model, schema_version=schema_version)
    if cached:
        if isinstance(usage_tracker, dict):
            usage_tracker["cache_hits"] = int(usage_tracker.get("cache_hits", 0)) + 1
            usage_tracker["cached_tokens_saved"] = int(usage_tracker.get("cached_tokens_saved", 0)) + int(cached.get("total_tokens", 0))
        return cached["response"]

    if isinstance(usage_tracker, dict):
        used_tok = int(usage_tracker.get("total_tokens", 0))
        used_cost = float(usage_tracker.get("estimated_cost_usd", 0.0))
        if used_tok >= int(max_total_tokens) or used_cost >= float(max_cost_usd):
            usage_tracker["budget_halted"] = True
            raise RuntimeError(
                f"Replay LLM budget guardrail exceeded (tokens={used_tok}/{max_total_tokens}, cost=${used_cost:.4f}/${max_cost_usd:.2f})"
            )

    req_fmt = response_format or {"type": "json_object"}
    t0 = unix_time()
    usage_info: dict = {}
    if callable(llm_call_fn):
        raw = llm_call_fn(
            messages=messages,
            runtime=runtime,
            schema_version=schema_version,
            response_format=req_fmt,
        )
        if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
            raw_obj, usage_info = raw
        else:
            raw_obj = raw
        if isinstance(raw_obj, dict):
            response = raw_obj
            content_str = json.dumps(raw_obj, ensure_ascii=False)
        else:
            content_str = str(raw_obj or "")
            try:
                response = json.loads(content_str)
            except ValueError:
                response, _ = repair_json_object(content=content_str)
        latency = int((unix_time() - t0) * 1000)
    else:
        content_str, _, _, latency = execute_llm_request(
            messages, model=model, base_url=runtime["base_url"], api_key=runtime["api_key"],
            api_format=runtime.get("api_format"), reasoning_effort=runtime.get("reasoning_effort"),
            temperature=0, response_format=req_fmt, timeout=60, allow_fallback=False,
        )
        try:
            response = json.loads(content_str)
        except ValueError:
            response, _ = repair_json_object(content=content_str)

    if not isinstance(response, dict):
        raise ValueError("Model response is not a JSON object")

    p_tok = int(usage_info.get("prompt_tokens") or _estimate_messages_tokens(messages))
    c_tok = int(usage_info.get("completion_tokens") or max(1, len(content_str) // 4))
    t_tok = int(usage_info.get("total_tokens") or (p_tok + c_tok))
    cost_usd = float(usage_info.get("cost_usd") if usage_info.get("cost_usd") is not None else _estimate_cost_usd(p_tok, c_tok))

    if isinstance(usage_tracker, dict):
        usage_tracker["cache_misses"] = int(usage_tracker.get("cache_misses", 0)) + 1
        usage_tracker["prompt_tokens"] = int(usage_tracker.get("prompt_tokens", 0)) + p_tok
        usage_tracker["completion_tokens"] = int(usage_tracker.get("completion_tokens", 0)) + c_tok
        usage_tracker["total_tokens"] = int(usage_tracker.get("total_tokens", 0)) + t_tok
        usage_tracker["estimated_cost_usd"] = round(float(usage_tracker.get("estimated_cost_usd", 0.0)) + cost_usd, 6)

    warehouse.put_cached_llm_response(
        digest,
        model,
        response,
        created_ts_ms=int(unix_time() * 1000),
        latency_ms=int(latency or 0),
        schema_version=schema_version,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=t_tok,
        cost_usd=cost_usd,
        cache_key_version=CACHE_KEY_VERSION,
    )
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


def _load_replay_instrument_specs(symbols: list[str] | Any) -> dict[str, dict[str, Any]]:
    """Load explicit exchange specs (ctVal/lotSz/minSz/tickSz) when available; empty for bare stubs."""
    try:
        from scripts.instrument_pool import load_instruments

        rows = load_instruments() or []
    except Exception:
        return {}
    wanted = {canonical_base(sym) for sym in symbols}
    specs: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("instId"):
            continue
        base = canonical_base(row["instId"])
        if wanted and base not in wanted:
            continue
        if any(row.get(k) not in (None, "", 0) for k in _SPEC_OVERRIDE_KEYS):
            specs[base] = {k: row[k] for k in _SPEC_OVERRIDE_KEYS if k in row and row[k] is not None}
    return specs


def _load_replay_oi(warehouse: MarketReplayWarehouse, venue: str, symbols: list[str] | Any, start: int, end: int) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for sym in symbols:
        try:
            rows = warehouse.query_oi_history(venue, sym, "1h", start - 7 * 86_400_000, end, limit=2400)
            if not rows:
                rows = warehouse.query_oi_history(venue, sym, "1H", start - 7 * 86_400_000, end, limit=2400)
            if rows:
                out[sym] = rows
        except Exception:
            continue
    return out


def _load_replay_sub_bars_1m(
    warehouse: MarketReplayWarehouse,
    venue: str,
    symbols: list[str] | Any,
    start: int,
    end: int,
    *,
    prefer_mark: bool = False,
) -> dict[str, list[list[Any]]]:
    """Load chronological 1m sub-bars from warehouse when available (used for intrabar SL/TP disambiguation)."""
    out: dict[str, list[list[Any]]] = {}
    max_rows = max(1000, min(600_000, int((end - start) // 60_000) + 16))
    for sym in symbols:
        rows: list[list[Any]] = []
        if prefer_mark:
            try:
                rows = warehouse.query_candles(f"{venue}-mark", sym, "1m", start, end - 60_000, limit=max_rows)
            except Exception:
                rows = []
        if not rows:
            try:
                rows = warehouse.query_candles(venue, sym, "1m", start, end - 60_000, limit=max_rows)
            except Exception:
                rows = []
        if rows:
            out[sym] = rows
    return out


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


def _derive_short_term_regime(features_4h: dict, recent_15m: list, price: float) -> tuple[str, str, str]:
    ema21 = _sf(features_4h.get("ema21_4h"))
    ema55 = _sf(features_4h.get("ema55_4h"))
    macro_4h = "RANGE"
    if ema21 > 0 and ema55 > 0:
        if ema21 > ema55 and price >= ema21 * 0.995:
            macro_4h = "BULL_TREND"
        elif ema21 < ema55 and price <= ema21 * 1.005:
            macro_4h = "BEAR_TREND"

    structure_1h = "RANGE"
    if len(recent_15m) >= 4 and price > 0:
        prev_c = _sf(recent_15m[-4][4], price)
        chg_1h = (price - prev_c) / prev_c if prev_c > 0 else 0.0
        if chg_1h >= 0.008:
            structure_1h = "BULL"
        elif chg_1h <= -0.008:
            structure_1h = "BEAR"

    market_regime = macro_4h
    if macro_4h == "BULL_TREND" and structure_1h == "BEAR":
        market_regime = "PULLBACK_IN_BULL"
    elif macro_4h == "BEAR_TREND" and structure_1h == "BULL":
        market_regime = "RELIEF_IN_BEAR"
    return macro_4h, structure_1h, market_regime


def _enrich_positions_for_v2(
    live: dict[str, dict],
    owned: dict[str, dict],
    packages_by_inst: dict[str, dict],
    stops: dict[tuple[str, str], float],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for base, pos in live.items():
        pkg = packages_by_inst.get(pos.get("instId") or f"{base}-USDT-SWAP", {})
        cur_px = float(pos.get("mark_price") or pos.get("entry_price") or 0.0)
        plan = owned.setdefault(base, {
            "watermark": cur_px,
            "hwm": cur_px,
            "lwm": cur_px,
            "entry_regime": pkg.get("market_regime"),
        })
        plan["hwm"] = max(float(plan.get("hwm") or cur_px), cur_px) if cur_px > 0 else float(plan.get("hwm") or 0.0)
        plan["lwm"] = min(float(plan.get("lwm") or cur_px), cur_px) if cur_px > 0 else float(plan.get("lwm") or 0.0)
        side = str(pos.get("side") or "long").lower()
        sl_active = stops.get((base, side), pos.get("initial_sl_px"))
        item = dict(pos)
        item.update({
            "pos": pos.get("amount"),
            "avgPx": pos.get("entry_price"),
            "markPx": cur_px,
            "ctVal": pos.get("ct_val"),
            "margin": pos.get("margin_locked"),
            "lever": pos.get("leverage"),
            "initialStopPx": pos.get("initial_sl_px"),
            "trailingStopPx": sl_active,
            "highWaterMark": plan["hwm"],
            "lowWaterMark": plan["lwm"],
            "entryTs": pos.get("opened_ts_ms"),
            "entry_regime": plan.get("entry_regime"),
            "current_regime": pkg.get("market_regime"),
        })
        enriched.append(item)
    return enriched


def _spec_values(spec: Optional[dict]) -> tuple[float, float, float]:
    if not isinstance(spec, dict):
        return 1.0, 0.000001, 0.000001
    ct_val = float(spec.get("ctVal") or spec.get("ct_val") or 1.0)
    step_sz = float(spec.get("lotSz") or spec.get("stepSz") or spec.get("step_size") or 0.000001)
    min_sz = float(spec.get("minSz") or spec.get("min_size") or 0.000001)
    return max(1e-12, ct_val), max(1e-12, step_sz), max(1e-12, min_sz)


def _list_open_orders(adapter: Any) -> list[dict[str, Any]]:
    fn = getattr(adapter, "open_orders", None)
    return list(fn() or []) if callable(fn) else []


def build_orders_from_v2_plan(
    *,
    plan: dict[str, Any],
    packages: list[dict[str, Any]],
    adapter: Any,
    live: dict[str, dict],
    owned: dict[str, dict],
    risk: dict[str, Any],
    risk_ratio: float,
    cadence_ms: int,
    timestamp_ms: int,
    instrument_specs: Optional[dict[str, dict]] = None,
    decisions_counter: Optional[Counter] = None,
    trace_entry: Optional[dict[str, Any]] = None,
    only_symbols: Optional[set[str]] = None,
    allow_management: bool = True,
) -> list[dict[str, Any]]:
    """Convert normalized PortfolioPlanV2 into replay/shadow adapter signals with risk & correlation checks."""
    counts = decisions_counter if decisions_counter is not None else Counter()
    list_prot = getattr(adapter, "list_protective_orders", None)
    prot_legs = list_prot() if callable(list_prot) else []
    stops = {
        (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
        for leg in prot_legs
        if leg.get("state") == "live" and leg.get("sl_trigger_px")
    }
    signals: list[dict[str, Any]] = []
    mgmt_actions: dict[str, str] = {}
    entry_actions: dict[str, str] = {}
    cancelled_order_ids: set[str] = set()
    closing_bases: set[str] = set()

    if allow_management:
        for pend_item in plan.get("pending_orders_management") or []:
            if not isinstance(pend_item, dict):
                continue
            if str(pend_item.get("action") or "").upper() != "CANCEL":
                continue
            ord_id = str(pend_item.get("ordId") or pend_item.get("order_id") or "")
            inst_id = str(pend_item.get("instId") or "")
            if ord_id and inst_id:
                cancelled_order_ids.add(ord_id)
                counts["CANCEL_ORDER"] += 1
                signals.append({"action": "CANCEL_ORDER", "symbol": inst_id, "order_id": ord_id})

        for pm_item in plan.get("position_management") or []:
            if not isinstance(pm_item, dict):
                continue
            inst_id = str(pm_item.get("instId") or "")
            base = canonical_base(inst_id)
            pos = live.get(base)
            if not pos:
                continue
            pm_act = str(pm_item.get("action") or "HOLD").upper()
            mgmt_actions[inst_id] = pm_act
            if pm_act == "HOLD":
                continue
            counts[pm_act] += 1
            pos_side = str(pos.get("side") or pos.get("posSide") or "long").lower()
            if pm_act == "CLOSE_MARKET":
                closing_bases.add(base)
                signals.append({
                    "action": "CLOSE_MARKET",
                    "symbol": inst_id,
                    "pos_side": pos_side,
                    "reversal_watch": bool(pm_item.get("reversal_watch")),
                    "invalidation_triggered": bool(pm_item.get("invalidation_triggered")),
                    "reason": str(pm_item.get("reason") or ""),
                    "exit_reason": "AI_CLOSE_MARKET",
                })
            elif pm_act == "REDUCE_PARTIAL":
                signals.append({
                    "action": "REDUCE_PARTIAL",
                    "symbol": inst_id,
                    "pos_side": pos_side,
                    "reduce_pct": float(pm_item.get("reduce_pct") or 0.50),
                    "exit_reason": "AI_REDUCE_PARTIAL",
                })
            elif pm_act in {"UPDATE_SL", "UPDATE_TP", "UPDATE_SL_TP"}:
                signals.append({
                    "action": pm_act,
                    "symbol": inst_id,
                    "pos_side": pos_side,
                    "stop_loss_price": pm_item.get("suggested_sl_price"),
                    "take_profit_price": pm_item.get("suggested_tp2_price"),
                    "tp1_px": pm_item.get("suggested_tp1_price"),
                    "tighten_only": pm_act in {"UPDATE_SL", "UPDATE_SL_TP"},
                })

    active_open_orders = [
        o for o in _list_open_orders(adapter)
        if str(o.get("order_id") or "") not in cancelled_order_ids
    ]
    pending_order_bases = {canonical_base(o.get("base") or o.get("symbol") or "") for o in active_open_orders}
    open_risk = estimate_portfolio_open_risk_r(
        all_factors=[
            {"instId": pos["instId"], "ctVal": pos["ct_val"],
             "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                          "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
            for base, pos in live.items() if base not in closing_bases
        ],
        trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=risk_ratio,
        max_risk_per_trade_usdt=risk["risk_usdt"],
    )
    one_r = adapter.equity * risk_ratio
    if risk["risk_usdt"] > 0:
        one_r = min(one_r, risk["risk_usdt"])

    pkg_by_inst = {p["instId"]: p for p in packages}
    corr_cap_r = float(risk.get("max_correlated_r") or 2.0)
    correlated_r_by_side = {"long": 0.0, "short": 0.0}
    for base, pos in live.items():
        if base in closing_bases:
            continue
        p_side = str(pos.get("side") or "long").lower()
        entry_px = float(pos.get("entry_price") or 0.0)
        sl_px = float(stops.get((base, p_side), pos.get("initial_sl_px")) or 0.0)
        downside = max(0.0, entry_px - sl_px) if p_side == "long" else max(0.0, sl_px - entry_px)
        pos_r = (downside * float(pos.get("amount") or 0.0) * float(pos.get("ct_val") or 1.0) / one_r) if one_r > 0 else 0.0
        pkg = pkg_by_inst.get(pos.get("instId") or "", {})
        beta = abs(_sf((pkg.get("relative_strength") or {}).get("btc_beta"), 1.0))
        correlated_r_by_side[p_side] += pos_r * max(0.5, min(1.5, beta))

    raw_decisions = plan.get("decisions") if isinstance(plan.get("decisions"), dict) else {}
    ranked_packages = sorted(
        packages,
        key=lambda p: (
            int((raw_decisions.get(p["instId"]) or {}).get("portfolio_rank") or 99),
            -_sf((raw_decisions.get(p["instId"]) or {}).get("calibrated_confidence")
                 or (raw_decisions.get(p["instId"]) or {}).get("confidence"), 0.0),
        ),
    )
    new_orders: list[dict[str, Any]] = []
    for p in ranked_packages:
        symbol = str(p.get("instId") or p.get("symbol") or "")
        base = str(p.get("name") or canonical_base(symbol))
        if not symbol or (only_symbols is not None and symbol not in only_symbols):
            continue
        d = raw_decisions.get(symbol) or {}
        action = d.get("action") if isinstance(d, dict) else None
        action_norm = action if action in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
        entry_actions[symbol] = action_norm
        counts[action_norm] += 1
        if action_norm not in {"BUY_LONG", "SELL_SHORT"}:
            continue
        if (base in live and base not in closing_bases) or base in pending_order_bases:
            continue
        try:
            entry, stop, target = (float(d[key]) for key in ("entry_price", "stop_loss_price", "take_profit_price"))
            confidence = float(d.get("confidence", 0))
            cal_conf = float(d.get("calibrated_confidence", confidence))
        except (KeyError, ValueError, TypeError):
            counts["invalid_outputs"] += 1
            continue

        style = str(d.get("execution_style") or "market_ioc").strip().lower()
        order_type = "post_only" if style == "post_only_maker" else ("limit" if style == "pullback_limit" else "market")
        price = p["price"]
        range_setup = p.get("range_setup_15m") if d.get("playbook") == RANGE_PLAYBOOK else None
        if range_setup and (base in live or not range_price_valid(range_setup, price, target=target)):
            counts["range_entry_no_longer_valid"] += 1
            continue
        if order_type == "market":
            exec_px = price
            if entry > 0:
                ratio = price / entry
                stop, target = stop * ratio, target * ratio
        else:
            exec_px = entry
            if exec_px <= 0:
                counts["invalid_outputs"] += 1
                continue

        ok, _, rr = validate_quote_geometry_and_rr(
            action_norm, exec_px, target, stop,
            confidence=confidence, calibrated_confidence=cal_conf, min_rr_floor=risk["min_rr"],
        )
        if not ok or rr < risk["min_rr"] or (risk["max_rr"] > 0 and rr > risk["max_rr"]):
            counts["risk_rejected"] += 1
            continue

        side = "long" if action_norm == "BUY_LONG" else "short"
        same_side_live = sum(pos["side"] == side for b, pos in live.items() if b not in closing_bases)
        same_side_new = sum(o["pos_side"] == side for o in new_orders)
        live_after_close = len([b for b in live if b not in closing_bases])
        remaining_r = risk["max_portfolio_open_r"] - open_risk
        if (live_after_close + len(new_orders) >= risk["max_positions"]
                or (same_side_live + same_side_new) >= risk["max_direction"]
                or remaining_r <= 0.15):
            counts["risk_rejected"] += 1
            continue

        risk_floor = 0.15 if d.get("confidence_tier") else 0.25
        risk_weight_r = max(risk_floor, min(1.0, _sf(d.get("risk_weight_r"), 1.0)))
        beta = abs(_sf((p.get("relative_strength") or {}).get("btc_beta"), 1.0))
        candidate_r = min(risk_weight_r * risk["max_initial_entry_r"], remaining_r)
        if correlated_r_by_side[side] + candidate_r * max(0.5, min(1.5, beta)) > corr_cap_r + 1e-6:
            counts["risk_rejected"] += 1
            counts["correlated_r_rejected"] += 1
            continue

        free_margin = adapter.equity - sum(
            pos["margin_locked"] for b, pos in live.items() if b not in closing_bases
        )
        free_margin -= sum(
            o["contracts"] * o.get("ct_val", 1.0) * o["price"] / max(1.0, float(o.get("leverage") or risk["leverage"]))
            for o in new_orders
        )
        spec_dict = (instrument_specs or {}).get(base)
        ct_val, step_sz, min_sz = _spec_values(spec_dict)
        order_lev = max(1.0, min(float(risk["leverage"]), _sf(d.get("leverage"), float(risk["leverage"]))))
        sizing, risk_usdt, _ = size_for_stop_risk(
            equity_usdt=adapter.equity, entry_px=exec_px, stop_px=stop, ct_val=ct_val,
            leverage=order_lev, step_sz=step_sz, min_sz=min_sz,
            max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
            risk_per_trade_ratio=risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
            risk_scale=candidate_r,
        ) if free_margin > 0 else (0, 0, 0)
        if sizing <= 0 or one_r <= 0:
            counts["risk_rejected"] += 1
            continue

        open_risk += risk_usdt / one_r
        correlated_r_by_side[side] += (risk_usdt / one_r) * max(0.5, min(1.5, beta))
        atr = float(d.get("atr_4h") or (p.get("features_4h") or {}).get("atr_4h") or p.get("atr") or p.get("atr_1h") or 0)
        trail_mult = float(d.get("trail_atr_mult") or 3)
        distance = atr * trail_mult
        owned[base] = {
            "watermark": exec_px,
            "hwm": exec_px,
            "lwm": exec_px,
            "distance": distance,
            "entry_regime": p.get("market_regime"),
            **({"range_setup_15m": range_setup, "range_target": target} if range_setup else {}),
        }
        order_sig: dict[str, Any] = {
            "symbol": symbol,
            "action": action_norm,
            "contracts": sizing,
            "price": exec_px,
            "ct_val": ct_val,
            "order_type": order_type,
            "pos_side": side,
            "leverage": order_lev,
            "margin_mode": "cross",
            "atr": atr,
            "stop_loss_price": stop,
            "take_profit_price": target,
            "tp1_px": float(d.get("tp1_px") or 0.0),
            "entry_regime": str(p.get("market_regime") or "UNKNOWN"),
        }
        if order_type in ("limit", "post_only"):
            order_sig["expires_at_ms"] = timestamp_ms + cadence_ms * 2
        if range_setup:
            order_sig["expires_at_ms"] = range_setup["confirmed_ms"] + CONFIRMATION_WINDOW * BAR_MS
        new_orders.append(order_sig)

    if trace_entry is not None:
        trace_entry["management_actions"] = mgmt_actions
        trace_entry["actions"] = entry_actions

    return signals + new_orders


def _run_version(
    version: dict,
    request: ReplayRequest,
    *,
    data,
    warehouse,
    runtime,
    risk: dict,
    progress,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    instrument_specs: Optional[dict[str, dict]] = None,
    oi_history: Optional[dict[str, list[dict]]] = None,
    news_event_venue: str = "",
    cost_model: Optional[ExecutionCostModel] = None,
    sub_bars_1m: Optional[dict[str, list[list[Any]]]] = None,
) -> dict:
    from scripts.brain.portfolio_v2 import (
        PORTFOLIO_PLAN_V2_JSON_SCHEMA,
        PORTFOLIO_V2_SCHEMA_VERSION,
        build_v2_system_addendum,
        validate_and_normalize_portfolio_plan_v2,
    )
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot
    from scripts.brain.veto import build_veto_prompts, merge_veto_results

    mode = version["mode"]
    is_v3 = mode in {"candidate_portfolio_v3", "quant_pure"}
    is_v2 = mode == "llm_portfolio_v2" or version.get("schema_version") == PORTFOLIO_V2_SCHEMA_VERSION
    funnel_totals: Counter[str] = Counter()
    playbook_stats: Counter[str] = Counter()
    latest_funnel: list[dict[str, Any]] = []
    eff_risk_ratio = float(risk.get("risk_ratio") or request.risk_ratio)
    effective_risk_values = {
        "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0,
        **(version.get("risk_snapshot") or {}),
        **(version.get("risk_overrides") or {}),
    }
    from scripts.news.events import NewsEventStore, assets_for_instruments

    news_store = NewsEventStore() if is_v2 and news_event_venue else None
    minutes, four_hours, marks, funding = data
    specs = instrument_specs if instrument_specs is not None else _load_replay_instrument_specs(list(minutes))
    oi_data = oi_history or {}
    engine = PointInTimeReplayEngine(
        initial_balance=request.initial_equity,
        instrument_specs=specs or None,
        margin_mode="cross",
        cost_model=cost_model,
    )
    cadence_ms = version["cadence_minutes"] * 60_000
    decisions = Counter()
    entry_policy = version.get("entry_policy", "original")
    if entry_policy == TREND_GUARD_V1:
        decisions["entry_guard_blocked"] = 0
    owned: dict[str, dict] = {}
    decision_trace: list[dict[str, Any]] = []
    usage_tracker: dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cache_hits": 0,
        "cache_misses": 0,
        "cached_tokens_saved": 0,
        "budget_halted": False,
    }
    step_count = 0
    prompt = ""
    if mode in ("llm", "llm_portfolio_v2") or is_v2:
        from scripts.ai_brain_trader import get_effective_system_prompt

        prompt = get_effective_system_prompt(
            profile=version.get("prompt_snapshot"),
            override_text=version.get("prompt_override") or "",
        )
        if is_v2:
            prompt = f"{prompt}{build_v2_system_addendum()}"

    def _build_bar_packages(adapter, timestamp: int, as_of: int) -> list[dict[str, Any]]:
        row_idx = (timestamp - _ms(request.start)) // BAR_MS
        pkgs = []
        for symbol, (times, history) in four_hours.items():
            close_idx = bisect_right(times, as_of)
            features = compute_4h_features(history[max(0, close_idx - 100):close_idx], exclude_live_bar=False)
            price = float(minutes[symbol][row_idx][4])
            recent_15m = minutes[symbol][max(0, row_idx - 11):row_idx + 1]
            range_fields = {}
            if is_v2 or is_v3:
                start_idx = max(0, row_idx + 1 - RANGE_WINDOW - CONFIRMATION_WINDOW)
                range_bars = closed_range_bars(minutes[symbol][start_idx:row_idx + 1], as_of_ms=as_of)
                range_fields["range_setup_15m"] = build_range_setup(range_bars, as_of_ms=as_of)
                if is_v3:
                    from scripts.factors.opportunity_bundle import aggregate_15m_to_1h

                    bars_15m_ext = minutes[symbol][max(0, row_idx + 1 - 128):row_idx + 1]
                    range_fields["range_bars_15m"] = range_bars
                    range_fields["bars_1h"] = aggregate_15m_to_1h(bars_15m_ext, as_of_ms=as_of)
            macro_4h, structure_1h, market_regime = _derive_short_term_regime(features, recent_15m, price)
            oi_rows = [r for r in oi_data.get(symbol, ()) if int(r.get("ts_ms") or 0) <= as_of]
            oi_usd = float(oi_rows[-1]["oi_usd"]) if oi_rows else None
            fr = adapter.fetch_funding_rate(symbol) if symbol in minutes else 0.0
            pkgs.append({
                "instId": symbol,
                "price": price,
                "bidPx": round(price * 0.9998, 6),
                "askPx": round(price * 1.0002, 6),
                "features_4h": features,
                "recent_15m": recent_15m,
                **range_fields,
                "precision": 8,
                "name": canonical_base(symbol),
                "atr_4h": features.get("atr_4h"),
                "atr_1h": round(float(features["atr_4h"]) * 0.5, 8) if features.get("atr_4h") is not None else None,
                "macro_4h": macro_4h,
                "structure_1h": structure_1h,
                "market_regime": market_regime,
                "fundingRate": fr,
                "funding_rate_available": True,
                "smart_money": {"oi_usd": oi_usd} if oi_usd is not None else None,
                "data_quality": "valid",
            })
        return pkgs

    def decide(system: str, user: str, *, schema_ver: str = "legacy") -> dict:
        decisions["model_batches"] += 1
        resp_fmt = (
            {
                "type": "json_schema",
                "json_schema": {"name": "portfolio_plan_v2", "strict": False, "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA},
            }
            if schema_ver == PORTFOLIO_V2_SCHEMA_VERSION
            else {"type": "json_object"}
        )
        cache_meta = {
            "mode": mode,
            "entry_policy": entry_policy,
            "exit_policy": version.get("exit_policy"),
            "counter_4h_policy": version.get("counter_4h_policy"),
            "version_id": version.get("id"),
        }
        try:
            return _model_decisions(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                runtime or {"model": f"replay-{mode}"},
                warehouse,
                schema_version=schema_ver,
                cache_meta=cache_meta,
                response_format=resp_fmt,
                llm_call_fn=llm_call_fn,
                usage_tracker=usage_tracker,
                max_total_tokens=request.max_total_tokens,
                max_cost_usd=request.max_cost_usd,
            )
        except Exception:
            decisions["model_failures"] += 1
            return {}

    def step(adapter, timestamp):
        nonlocal step_count
        step_count += 1
        if step_count % 24 == 0:
            progress(step_count)
        as_of = timestamp + BAR_MS
        live = {p["base"]: p for p in adapter.positions()}
        if is_v2 or is_v3:
            row_idx = (timestamp - _ms(request.start)) // BAR_MS
            for order in _list_open_orders(adapter):
                base, symbol = order.get("base"), order.get("instId")
                entry_plan = owned.get(base, {})
                setup = entry_plan.get("range_setup_15m")
                if setup and range_pending_reason(
                    setup, minutes.get(symbol, ())[row_idx:row_idx + 1],
                    target=entry_plan["range_target"], as_of_ms=as_of,
                ):
                    adapter.cancel_order(symbol, order_id=order["order_id"])
                    decisions["range_pending_cancelled"] += 1
        if version.get("exit_policy") == "chandelier":
            for base, position in live.items():
                if base not in owned or "distance" not in owned[base] or owned[base]["distance"] <= 0:
                    continue
                plan = owned[base]
                price = position["mark_price"]
                long = position["side"] == "long"
                plan["watermark"] = max(plan["watermark"], price) if long else min(plan["watermark"], price)
                stop = (plan["watermark"] - plan["distance"]) if long else (plan["watermark"] + plan["distance"])
                adapter.tighten_stop(base, position["side"], stop)
        if as_of % cadence_ms:
            return []

        packages = _build_bar_packages(adapter, timestamp, as_of)
        row_idx = (timestamp - _ms(request.start)) // BAR_MS
        trace_row: dict[str, Any] = {
            "ts_ms": timestamp,
            "as_of": as_of,
            "equity": round(adapter.equity, 2),
            "positions_count": len(live),
            "open_orders_count": len(_list_open_orders(adapter)),
            "management_actions": {},
            "actions": {},
        }

        if is_v3:
            from astra_backend.playbook_registry import effective_playbook_policy
            from scripts.brain.portfolio_allocator import allocate_portfolio_v3
            from scripts.brain.veto import build_v3_veto_prompts, parse_v3_veto_response
            from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

            list_prot = getattr(adapter, "list_protective_orders", None)
            prot_legs = list_prot() if callable(list_prot) else []
            stops = {
                (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
                for leg in prot_legs
                if leg.get("state") == "live" and leg.get("sl_trigger_px")
            }
            pkg_by_inst = {p["instId"]: p for p in packages}
            enriched_positions = _enrich_positions_for_v2(live, owned, pkg_by_inst, stops)
            cost_bps_by_symbol = (
                {
                    sym: (prof.taker_fee_bps + prof.slippage_bps) * 2.0
                    for sym, prof in (cost_model.by_symbol or {}).items()
                }
                if cost_model is not None and getattr(cost_model, "by_symbol", None)
                else None
            )
            playbook_policy = effective_playbook_policy(version)
            bundle = evaluate_rule_pool_bundle(
                packages,
                rules=version.get("rules"),
                min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
                max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
                entry_policy=entry_policy,
                as_of_ms=as_of,
                include_range_repricing=bool(version.get("include_range_repricing")),
                allow_experimental=bool(version.get("allow_experimental_playbooks")),
                open_positions=enriched_positions,
                playbook_policy=playbook_policy,
                cost_bps_by_symbol=cost_bps_by_symbol,
            )
            events = news_store.current(
                as_of_ms=as_of, assets=assets_for_instruments(packages), venue=news_event_venue,
            ) if news_store is not None else []
            if events:
                decisions["news_context_windows"] += 1
                trace_row["news_event_refs"] = [event["evidence_ref"] for event in events]

            btc_pkg = pkg_by_inst.get(next((k for k in pkg_by_inst if k.startswith("BTC")), ""), {})
            btc_ret_14d = float((btc_pkg.get("features_4h") or {}).get("ret_14d_pct") or 0.0)
            veto_mode = str(version.get("veto_mode") or "llm").strip().lower()
            has_thesis_close = any(
                r.recommended_action in ("CLOSE_THESIS_INVALIDATED", "REVERSE_AFTER_CLOSE")
                for r in (bundle.reevals or ())
            )
            need_llm = (
                mode == "candidate_portfolio_v3"
                and veto_mode != "deterministic"
                and (len(bundle.candidates) > 0 or has_thesis_close)
            )
            veto_reviews: dict[str, dict[str, Any]] | None = None
            position_reviews: dict[str, dict[str, Any]] | None = None
            macro_assessment = ""
            if need_llm:
                sides = {p["instId"]: live[p["name"]]["side"] for p in packages if p["name"] in live}
                v_sys, v_usr = build_v3_veto_prompts(
                    bundle.candidates, bundle.reevals, packages, sides, btc_ret_14d, str(as_of),
                )
                if events:
                    v_usr = f"{v_usr}\n\n[Breaking News Context]: {json.dumps(events, ensure_ascii=False)[:1200]}"
                raw_v = decide(v_sys, v_usr, schema_ver=mode)
                sanitized = parse_v3_veto_response(
                    raw_v if isinstance(raw_v, dict) else {},
                    bundle.candidates,
                    fail_closed=not bool(raw_v),
                )
                veto_reviews = dict(sanitized.get("veto_reviews") or {})
                position_reviews = dict(sanitized.get("position_reviews") or {})
                macro_assessment = str(sanitized.get("macro_assessment") or "")
            elif mode == "candidate_portfolio_v3":
                decisions["zero_token_idle_windows"] += 1

            allocated = allocate_portfolio_v3(
                bundle=bundle,
                packages=packages,
                live_positions=enriched_positions,
                pending_orders=_list_open_orders(adapter),
                equity_usdt=adapter.equity,
                free_margin_usdt=getattr(adapter, "free_margin", None),
                risk=risk,
                playbook_policy=playbook_policy,
                veto_reviews=veto_reviews,
                position_reviews=position_reviews,
                strategy_mode=mode,
                instrument_specs=specs,
                stops_by_key=stops,
                cadence_ms=cadence_ms,
                timestamp_ms=timestamp,
                macro_assessment=macro_assessment,
            )
            m_v3 = allocated.get("metrics") or {}
            funnel_totals["generated"] += int(m_v3.get("generated_count") or 0)
            funnel_totals["active_candidates"] += int(m_v3.get("active_candidate_count") or 0)
            funnel_totals["shadow_candidates"] += int(m_v3.get("shadow_candidate_count") or 0)
            funnel_totals["selected"] += int(m_v3.get("selected_count") or 0)
            funnel_totals["rejected"] += int(m_v3.get("rejected_count") or 0)
            for f_row in allocated.get("funnel") or []:
                if f_row.get("selected"):
                    playbook_stats[f"selected:{f_row.get('playbook')}"] += 1
                else:
                    playbook_stats[f"rejected:{f_row.get('reject_code') or 'blocked'}"] += 1
            latest_funnel[:] = list((allocated.get("funnel") or [])[:30])

            orders: list[dict[str, Any]] = []
            for pm in allocated.get("position_management") or []:
                if str(pm.get("action") or "").upper() != "CLOSE_MARKET":
                    continue
                iid = str(pm.get("instId") or "")
                base = canonical_base(iid)
                live_pos = live.get(base) or {}
                if live_pos:
                    decisions["CLOSE_MARKET"] += 1
                    trace_row["management_actions"][iid] = "CLOSE_MARKET"
                    orders.append({
                        "symbol": iid,
                        "action": "CLOSE_MARKET",
                        "pos_side": live_pos.get("side"),
                        "reversal_watch": bool(pm.get("reversal_watch")),
                        "exit_reason": str(pm.get("reason") or "THESIS_INVALIDATED")[:80],
                    })
            for ord_sig in allocated.get("orders") or []:
                iid = str(ord_sig.get("symbol") or "")
                base = canonical_base(iid)
                act = str(ord_sig.get("action") or "BUY_LONG")
                decisions[act] += 1
                trace_row["actions"][iid] = act
                atr_val = float(ord_sig.get("atr") or 0.0)
                dist = atr_val * float(ord_sig.get("trail_atr_mult") or 3.0)
                if dist > 0:
                    owned[base] = {"watermark": float(ord_sig.get("price") or 0.0), "distance": dist}
                pkg_s = pkg_by_inst.get(iid) or {}
                if ord_sig.get("playbook") == "wide_range_repricing" and pkg_s.get("range_setup_15m"):
                    owned.setdefault(base, {})
                    owned[base]["range_setup_15m"] = pkg_s.get("range_setup_15m")
                    owned[base]["range_target"] = float(ord_sig.get("take_profit_price") or 0.0)
                orders.append(ord_sig)
            for iid, d_row in (allocated.get("decisions") or {}).items():
                if iid not in trace_row["actions"]:
                    trace_row["actions"][iid] = str((d_row or {}).get("action") or "WAIT")
            decision_trace.append(trace_row)
            return orders

        if is_v2:
            list_prot = getattr(adapter, "list_protective_orders", None)
            prot_legs = list_prot() if callable(list_prot) else []
            stops = {
                (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
                for leg in prot_legs
                if leg.get("state") == "live" and leg.get("sl_trigger_px")
            }
            pkg_by_inst = {p["instId"]: p for p in packages}
            enriched_positions = _enrich_positions_for_v2(live, owned, pkg_by_inst, stops)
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
            raw_resp = decide(prompt, json.dumps({"canonical_snapshot": snap, "risk_budget": risk}, ensure_ascii=False),
                              schema_ver=PORTFOLIO_V2_SCHEMA_VERSION)
            if not raw_resp:
                decision_trace.append(trace_row)
                return []
            active_insts = {str(pos.get("instId") or "") for pos in live.values() if pos.get("instId")}
            norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
                raw_resp,
                packages=packages,
                active_inst_ids=active_insts,
                usdt_available=adapter.equity,
                min_leverage=2,
                max_leverage=max(2, int(risk["leverage"])),
                min_net_rr=risk["min_rr"],
                strict_v2=False,
                risk_values=effective_risk_values,
            )
            orders = build_orders_from_v2_plan(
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

        candidates = {}
        if mode != "llm":
            signals, triggered, btc = evaluate_rule_pool(
                packages, version.get("rules"),
                min_net_rr=risk["min_rr"], max_gross_rr=risk["max_rr"],
                entry_policy=entry_policy,
            )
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
                decision_trace.append(trace_row)
                return []

        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg["state"] == "live" and leg.get("sl_trigger_px")
        }
        open_risk = estimate_portfolio_open_risk_r(
            all_factors=[
                {"instId": pos["instId"], "ctVal": pos["ct_val"],
                 "position": {"side": pos["side"], "pos": pos["amount"], "avgPx": pos["entry_price"],
                              "trailingStopPx": stops.get((base, pos["side"]), pos["initial_sl_px"])}}
                for base, pos in live.items()
            ],
            trackers=None, equity_usdt=adapter.equity, risk_per_trade_ratio=eff_risk_ratio,
            max_risk_per_trade_usdt=risk["risk_usdt"],
        )
        one_r = adapter.equity * eff_risk_ratio
        if risk["risk_usdt"] > 0:
            one_r = min(one_r, risk["risk_usdt"])
        orders = []
        for p in packages:
            base, symbol = p["name"], p["instId"]
            d = candidates.get(symbol) or {}
            action = d.get("action") if isinstance(d, dict) else None
            act_norm = action if action in {"BUY_LONG", "SELL_SHORT"} else "WAIT"
            trace_row["actions"][symbol] = act_norm
            decisions[act_norm] += 1
            if action not in {"BUY_LONG", "SELL_SHORT"} or base in live:
                continue
            try:
                entry, stop, target = (float(d[key]) for key in ("entry_price", "stop_loss_price", "take_profit_price"))
                confidence = float(d.get("confidence", 0))
            except (KeyError, ValueError, TypeError):
                decisions["invalid_outputs"] += 1
                continue
            # Match production market-entry re-anchoring via proportional price scaling so % risk and R:R stay invariant.
            price = p["price"]
            if entry > 0:
                ratio = price / entry
                stop, target = stop * ratio, target * ratio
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
            ct_val, step_sz, min_sz = _spec_values(specs.get(base))
            free_margin = adapter.equity - sum(pos["margin_locked"] for pos in live.values())
            free_margin -= sum(o["contracts"] * o.get("ct_val", 1.0) * o["price"] / risk["leverage"] for o in orders)
            sizing, risk_usdt, _ = size_for_stop_risk(
                equity_usdt=adapter.equity, entry_px=price, stop_px=stop, ct_val=ct_val, leverage=risk["leverage"],
                step_sz=step_sz, min_sz=min_sz, max_margin_usdt=min(adapter.equity * risk["margin_ratio"], free_margin),
                risk_per_trade_ratio=eff_risk_ratio, max_risk_per_trade_usdt=risk["risk_usdt"],
                risk_scale=min(scale * risk["max_initial_entry_r"], remaining_r),
            ) if free_margin > 0 else (0, 0, 0)
            if sizing <= 0:
                decisions["risk_rejected"] += 1
                continue
            open_risk += risk_usdt / one_r
            atr = float(d.get("atr_4h") or (p.get("features_4h") or {}).get("atr_4h") or p.get("atr") or p.get("atr_1h") or 0)
            distance = atr * float(d.get("trail_atr_mult") or 3)
            if distance > 0:
                owned[base] = {"watermark": price, "distance": distance}
            orders.append({"symbol": symbol, "action": action, "contracts": sizing, "price": price,
                           "ct_val": ct_val, "order_type": "market", "pos_side": side,
                           "leverage": risk["leverage"], "margin_mode": "cross",
                           "stop_loss_price": stop, "take_profit_price": target,
                           "entry_regime": str(p.get("market_regime") or "UNKNOWN")})
        decision_trace.append(trace_row)
        return orders

    def post_close_reeval(adapter, timestamp: int, closed_watches: list[dict]) -> list[dict[str, Any]]:
        if (not is_v2 and not is_v3) or not closed_watches:
            return []
        as_of = timestamp + BAR_MS
        watched_ids = {str(w.get("instId") or w.get("symbol") or "") for w in closed_watches}
        watched_ids.discard("")
        if not watched_ids:
            return []
        all_pkgs = _build_bar_packages(adapter, timestamp, as_of)
        sub_pkgs = [p for p in all_pkgs if p["instId"] in watched_ids]
        if not sub_pkgs:
            return []
        live_now = {p["base"]: p for p in adapter.positions()}
        list_prot = getattr(adapter, "list_protective_orders", None)
        prot_legs = list_prot() if callable(list_prot) else []
        stops = {
            (leg["base"], leg["pos_side"]): leg["sl_trigger_px"]
            for leg in prot_legs
            if leg.get("state") == "live" and leg.get("sl_trigger_px")
        }
        enriched = _enrich_positions_for_v2(live_now, owned, {p["instId"]: p for p in all_pkgs}, stops)
        if is_v3:
            from astra_backend.playbook_registry import effective_playbook_policy
            from scripts.brain.portfolio_allocator import allocate_portfolio_v3
            from scripts.brain.veto import build_v3_veto_prompts, parse_v3_veto_response
            from scripts.factors.strategy_rules import evaluate_rule_pool_bundle

            pb_pol = effective_playbook_policy(version)
            sub_bundle = evaluate_rule_pool_bundle(
                sub_pkgs,
                rules=version.get("rules"),
                min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
                max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
                entry_policy=entry_policy,
                as_of_ms=as_of,
                include_range_repricing=bool(version.get("include_range_repricing")),
                allow_experimental=bool(version.get("allow_experimental_playbooks")),
                open_positions=enriched,
                playbook_policy=pb_pol,
            )
            veto_revs: dict[str, dict[str, Any]] = {}
            if (
                mode == "candidate_portfolio_v3"
                and str(version.get("veto_mode") or "llm").lower() != "deterministic"
                and sub_bundle.candidates
            ):
                v_sys, v_usr = build_v3_veto_prompts(
                    sub_bundle.candidates, sub_bundle.reevals, sub_pkgs, {}, 0.0, str(as_of),
                )
                raw_v = decide(v_sys, v_usr, schema_ver=mode)
                veto_revs = dict(
                    parse_v3_veto_response(
                        raw_v if isinstance(raw_v, dict) else {},
                        sub_bundle.candidates,
                        fail_closed=not bool(raw_v),
                    ).get("veto_reviews") or {}
                )
            sub_alloc = allocate_portfolio_v3(
                bundle=sub_bundle,
                packages=sub_pkgs,
                live_positions=enriched,
                pending_orders=_list_open_orders(adapter),
                equity_usdt=adapter.equity,
                free_margin_usdt=getattr(adapter, "free_margin", None),
                risk=risk,
                playbook_policy=pb_pol,
                veto_reviews=veto_revs,
                strategy_mode=mode,
                instrument_specs=specs,
                stops_by_key=stops,
                cadence_ms=cadence_ms,
                timestamp_ms=timestamp,
            )
            decisions["stage5_reeval_runs"] += 1
            return list(sub_alloc.get("orders") or [])
        snap = build_canonical_market_snapshot(
            venue="sandbox",
            environment="replay",
            as_of_ms=as_of,
            packages=sub_pkgs,
            active_positions=enriched,
            pending_orders=_list_open_orders(adapter),
            usdt_available=adapter.equity,
            strategy_version_id=version.get("id"),
            trigger_type="stage5_post_close_reeval",
        )
        user_payload = json.dumps({
            "stage": "stage5_post_close_reeval",
            "watched_closes": closed_watches,
            "canonical_snapshot": snap,
            "risk_budget": risk,
        }, ensure_ascii=False)
        raw_resp = decide(prompt, user_payload, schema_ver=PORTFOLIO_V2_SCHEMA_VERSION)
        if not raw_resp:
            return []
        norm_plan, _ = validate_and_normalize_portfolio_plan_v2(
            raw_resp,
            packages=sub_pkgs,
            active_inst_ids={str(p.get("instId") or "") for p in live_now.values()},
            usdt_available=adapter.equity,
            min_leverage=2,
            max_leverage=max(2, int(risk["leverage"])),
            min_net_rr=risk["min_rr"],
            strict_v2=False,
            risk_values=effective_risk_values,
        )
        decisions["stage5_reeval_runs"] += 1
        return build_orders_from_v2_plan(
            plan=norm_plan,
            packages=sub_pkgs,
            adapter=adapter,
            live=live_now,
            owned=owned,
            risk=risk,
            risk_ratio=eff_risk_ratio,
            cadence_ms=cadence_ms,
            timestamp_ms=timestamp,
            instrument_specs=specs,
            decisions_counter=decisions,
            only_symbols=watched_ids,
            allow_management=False,
        )

    report = engine.run_replay(
        minutes,
        step,
        mark_candles=marks,
        funding_by_symbol=funding,
        sub_bars_1m=sub_bars_1m or None,
        post_close_reeval_fn=post_close_reeval if (is_v2 or is_v3) else None,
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
    playbook_breakdown: dict[str, dict[str, Any]] = {}
    for tr in full_trades:
        if not isinstance(tr, dict):
            continue
        pb_name = str(tr.get("playbook") or "unspecified")
        row_pb = playbook_breakdown.setdefault(
            pb_name, {"playbook": pb_name, "trades": 0, "wins": 0, "net_pnl_usdt": 0.0, "fees_usdt": 0.0}
        )
        row_pb["trades"] += 1
        net = float(tr.get("net_pnl") if tr.get("net_pnl") is not None else (tr.get("pnl") or 0.0))
        if net > 0:
            row_pb["wins"] += 1
        row_pb["net_pnl_usdt"] = round(row_pb["net_pnl_usdt"] + net, 4)
        row_pb["fees_usdt"] = round(
            row_pb["fees_usdt"] + float(tr.get("fee") or 0.0) + float(tr.get("entry_fee") or 0.0), 4,
        )
    for row_pb in playbook_breakdown.values():
        row_pb["win_rate_pct"] = round(row_pb["wins"] / row_pb["trades"] * 100.0, 2) if row_pb["trades"] else 0.0

    report["trades"] = full_trades[-100:]
    return {
        "version_id": version["id"],
        "name": version["name"],
        "mode": mode,
        "schema_version": mode if is_v3 else (PORTFOLIO_V2_SCHEMA_VERSION if is_v2 else "legacy"),
        "metrics": report,
        "robustness": robust_pack["robustness"],
        "breakdown": robust_pack["breakdown"],
        "funnel_summary": {
            "totals": dict(funnel_totals),
            "playbook_counts": dict(playbook_stats),
            "latest_funnel": latest_funnel,
        },
        "playbook_breakdown": playbook_breakdown,
        "model": (runtime or {}).get("model"),
        "decisions": dict(decisions),
        "token_usage": usage_tracker,
        "news_events_enabled": news_store is not None,
        "decision_trace": decision_trace[-200:],
    }


def _trace_action_map(row: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for sym, act in (row.get("management_actions") or {}).items():
        if act and str(act).upper() != "HOLD":
            out[f"manage:{sym}"] = str(act)
    for sym, act in (row.get("actions") or {}).items():
        out[sym] = str(act)
    return out


def compute_arm_comparison(arm0: dict[str, Any], arm1: dict[str, Any]) -> dict[str, Any]:
    """Compare two replay arms (return, drawdown, fees, trade count, and per-bar action divergences)."""
    m0 = arm0.get("metrics") or {}
    m1 = arm1.get("metrics") or {}
    trace0 = {row["as_of"]: row for row in (arm0.get("decision_trace") or []) if "as_of" in row}
    trace1 = {row["as_of"]: row for row in (arm1.get("decision_trace") or []) if "as_of" in row}
    divergences = []
    for as_of in sorted(set(trace0) & set(trace1)):
        a0_map = _trace_action_map(trace0[as_of])
        a1_map = _trace_action_map(trace1[as_of])
        if a0_map != a1_map:
            divergences.append({
                "as_of": as_of,
                "arm0_actions": a0_map,
                "arm1_actions": a1_map,
                "arm0_equity": trace0[as_of].get("equity"),
                "arm1_equity": trace1[as_of].get("equity"),
            })
    return {
        "return_diff_pct": round(float(m1.get("total_return_pct") or 0.0) - float(m0.get("total_return_pct") or 0.0), 2),
        "max_dd_diff_pct": round(float(m1.get("max_drawdown_pct") or 0.0) - float(m0.get("max_drawdown_pct") or 0.0), 2),
        "fees_diff_usdt": round(float(m1.get("fees_usdt") or 0.0) - float(m0.get("fees_usdt") or 0.0), 4),
        "trade_count_diff": int(m1.get("total_trades") or 0) - int(m0.get("total_trades") or 0),
        "divergence_count": len(divergences),
        "divergence_points": divergences[:100],
    }


def run_strategy_replay(
    request: ReplayRequest,
    *,
    venue: str,
    risk: dict,
    progress,
    llm_call_fn: Optional[Callable[..., Any]] = None,
    warehouse: Optional[MarketReplayWarehouse] = None,
    cost_model: Optional[ExecutionCostModel] = None,
) -> dict[str, Any]:
    versions = [get_version(key) for key in request.version_ids]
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
    path = config_path(ROOT).with_name(DEFAULT_DB_PATH.name)
    wh = warehouse or MarketReplayWarehouse(path)
    data = _series(wh, venue, request.symbols, start, end)
    if request.require_mark and data[2] is None:
        raise ValueError(f"Incomplete aligned {venue} 15m mark candles. Import mark history first.")
    symbols_list = list(data[0])
    instrument_specs = _load_replay_instrument_specs(symbols_list)
    oi_history = _load_replay_oi(wh, venue, symbols_list, start, end)
    sub_bars_1m = _load_replay_sub_bars_1m(wh, venue, symbols_list, start, end, prefer_mark=data[2] is not None)
    ct_map = {
        canonical_base(sym): _spec_values(instrument_specs.get(canonical_base(sym)))[0]
        for sym in symbols_list
    }
    eff_cost_model = cost_model
    if eff_cost_model is None and request.use_calibrated_costs:
        eff_cost_model = calibrate_cost_model_from_trace(venue=venue, ct_val_by_base=ct_map)
    from scripts.risk_constants import DEFAULTS, effective_max_positions

    total, same = effective_max_positions(
        len(data[0]), cap=risk["max_positions"], same_direction_cap=risk["max_direction"],
    )
    risk = {
        "max_portfolio_open_r": DEFAULTS["ASTRA_MAX_PORTFOLIO_OPEN_RISK_R"],
        "max_initial_entry_r": DEFAULTS["ASTRA_MAX_INITIAL_ENTRY_RISK_R"],
        **risk, "max_positions": total, "max_direction": same, "risk_ratio": request.risk_ratio,
    }
    from astra_backend.strategy_workbench import resolve_version_risk_dict

    arms = []
    for index, version in enumerate(versions):
        arm_risk, arm_risk_ratio = resolve_version_risk_dict(risk, version, universe_size=len(data[0]))
        if arm_risk_ratio is not None:
            arm_risk["risk_ratio"] = arm_risk_ratio
        runtime = (
            resolve_strategy_model(version)
            if (_needs_replay_llm(version) and llm_call_fn is None)
            else ({} if not _needs_replay_llm(version) else {"model": f"injected-{version['mode']}"})
        )
        with_news = request.news_events == "context" or (request.news_events == "compare" and index == 1)
        arms.append(_run_version(
            version,
            request,
            data=data,
            warehouse=wh,
            runtime=runtime,
            risk=arm_risk,
            progress=lambda step: progress(index * ((end - start) // BAR_MS) + step),
            llm_call_fn=llm_call_fn,
            instrument_specs=instrument_specs,
            oi_history=oi_history,
            news_event_venue=venue if with_news else "",
            cost_model=eff_cost_model,
            sub_bars_1m=sub_bars_1m,
        ))
    has_v2 = any(
        a.get("schema_version") in {"llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"}
        for a in arms
    )
    limitations = [
        "15m bar execution with simulated fees, funding and slippage",
        "Historical LLM context excludes full L2 order books",
    ]
    if data[2] is None:
        limitations.append("Aligned mark-price candles unavailable; protective stops triggered on last-trade OHLC")
    if not sub_bars_1m:
        limitations.append("1m sub-bars unavailable; same-bar SL/TP conflicts resolve conservatively to SL first")
    if eff_cost_model is None or eff_cost_model.source != "calibrated":
        limitations.append("Execution costs use conservative defaults (insufficient live fill samples for calibration)")
    if request.news_events == "off":
        limitations.append("Breaking-news evidence is disabled")
    else:
        limitations.append("News uses recorded availability timestamps and scheduled replay windows")
        if not any(a["decisions"].get("news_context_windows") for a in arms):
            limitations.append("No archived news events matched the requested decision windows")
    if not has_v2:
        limitations.insert(1, "Legacy arms use market entries only and static initial TP/SL")
    out: dict[str, Any] = {
        "venue": venue, "symbols": symbols_list, "arms": arms,
        "risk": {**risk, "risk_ratio": request.risk_ratio}, "data_from": request.start.isoformat(),
        "data_until_exclusive": request.end.isoformat(),
        "limitations": limitations,
        "funding_symbols": [symbol for symbol, rows in data[3].items() if rows],
        "cost_model": eff_cost_model.to_dict() if eff_cost_model is not None else ExecutionCostModel().to_dict(),
        "sub_bars_1m_symbols": sorted(sub_bars_1m.keys()),
    }
    if len(arms) == 2:
        out["comparison"] = compute_arm_comparison(arms[0], arms[1])
    return out
