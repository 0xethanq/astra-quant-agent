"""Market data loading, instrument specs, LLM response caching, and request models."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
import hashlib
import json
import logging
from time import time as unix_time
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astra_backend.exchanges.base import canonical_base
from astra_backend.llm.capabilities import _detect_capabilities, estimate_spend_usd_decimal
from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse

_logger = logging.getLogger(__name__)

BAR_MS = 15 * 60_000
FOUR_HOURS_MS = 16 * BAR_MS
CACHE_KEY_VERSION = 4
SHADOW_MAX_REQUEST_SECONDS = 300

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
    max_llm_calls: int = Field(default=200, ge=1, le=2_000)
    cache_policy: Literal["reuse", "bypass_read", "no_write"] = "reuse"
    anonymization_mode: Literal["off", "masked_price_normalized", "paired_audit"] = "off"
    repeat_trials: int = Field(default=1, ge=1, le=5)
    model_cutoff_date: Optional[date] = None
    news_events: Literal["off", "context", "compare"] = "off"
    use_calibrated_costs: bool = True
    require_mark: bool = False

    def validate_news_versions(self, versions: list[dict]) -> None:
        if self.news_events != "off" and any(v.get("mode") != "llm_portfolio_v2" for v in versions):
            raise ValueError("Archived news and news comparison require PortfolioPlanV2")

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


def _estimate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    model: str = "",
    cached_tokens: int = 0,
) -> float:
    if model:
        cost_dec, _ = estimate_spend_usd_decimal(model, prompt_tokens, completion_tokens, cached_tokens)
        return float(cost_dec)
    return round((max(0, prompt_tokens) * 1.5 + max(0, completion_tokens) * 6.0) / 1_000_000.0, 6)


def _extract_provider_usage(raw_usage: Any) -> dict[str, Any]:
    if not isinstance(raw_usage, dict):
        return {}
    prompt = raw_usage.get("prompt_tokens")
    if prompt is None:
        prompt = raw_usage.get("input_tokens")
    completion = raw_usage.get("completion_tokens")
    if completion is None:
        completion = raw_usage.get("output_tokens")
    cached = raw_usage.get("cached_tokens")
    total = raw_usage.get("total_tokens")
    out: dict[str, Any] = {}
    if isinstance(prompt, (int, float)) and int(prompt) > 0:
        out["prompt_tokens"] = int(prompt)
    if isinstance(completion, (int, float)) and int(completion) > 0:
        out["completion_tokens"] = int(completion)
    if isinstance(cached, (int, float)) and int(cached) > 0:
        out["cached_tokens"] = int(cached)
    if isinstance(total, (int, float)) and int(total) > 0:
        out["total_tokens"] = int(total)
    if raw_usage.get("cost_usd") is not None:
        out["cost_usd"] = raw_usage["cost_usd"]
    if raw_usage.get("truncated"):
        out["truncated"] = True
    return out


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
    max_llm_calls: Optional[int] = None,
    cache_policy: Literal["reuse", "bypass_read", "no_write"] = "reuse",
    anonymization_mode: str = "off",
    trial_index: int = 0,
    reserve_cost: Callable | None = None,
) -> dict:
    from astra_backend.llm_manager import execute_llm_request
    from scripts.evolution.review_context import repair_json_object

    context = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    clean_meta = {
        k: v for k, v in (cache_meta or {}).items()
        if k != "version_id"
    }
    config_identity = {
        **{key: runtime.get(key) for key in ("model", "base_url", "api_format", "reasoning_effort")},
        "cache_key_version": CACHE_KEY_VERSION,
        "schema_version": schema_version,
        "anonymization_mode": str(anonymization_mode or "off"),
        "trial_index": int(trial_index or 0),
        "strategy_meta": clean_meta,
    }
    digest = hashlib.sha256((context + json.dumps(config_identity, sort_keys=True)).encode()).hexdigest()
    model = str(runtime.get("model") or "custom-replay-model")
    cached = (
        warehouse.get_cached_llm_response(digest, model, schema_version=schema_version)
        if cache_policy == "reuse"
        else None
    )
    if cached:
        if isinstance(usage_tracker, dict):
            cache_cost = Decimal(str(usage_tracker.get("cached_cost_usd") or 0)) + Decimal(str(cached.get("cost_usd") or 0))
            usage_tracker["cached_cost_usd"] = format(cache_cost, "f")
            usage_tracker["cache_hits"] = int(usage_tracker.get("cache_hits", 0)) + 1
            usage_tracker["cached_tokens_saved"] = int(usage_tracker.get("cached_tokens_saved", 0)) + int(cached.get("total_tokens", 0))
            usage_tracker["last_call"] = {
                "source": "llm_cache",
                "cache_hit": True,
                "latency_ms": int(cached.get("latency_ms") or 0),
                "truncated": False,
            }
        return cached["response"]

    req_fmt = response_format or {"type": "json_object"}
    # Arms and council seats execute serially. Reserve before dispatch so an
    # exception, invalid JSON or unknown provider usage cannot release a call.
    if usage_tracker is None:
        usage_tracker = {}
    budget = usage_tracker.get("_job_budget", usage_tracker)
    used_calls = int(budget.get("attempts", budget.get("cache_misses", 0)))
    used_tok = int(budget.get("committed_tokens", budget.get("total_tokens", 0)))
    used_cost = Decimal(str(budget.get("committed_usd", budget.get("estimated_cost_usd_str") or budget.get("estimated_cost_usd") or 0)))
    cost_limit = Decimal(str(max_cost_usd))
    # Conservative input allowance includes message framing and schema.
    prompt_bound = len(context.encode()) + len(json.dumps(req_fmt).encode()) + 128
    # Shadow reasoning and the final plan share the provider's completion cap.
    # Reserve the full allowance before dispatch, even if the model times out.
    output_cap = 24_576 if reserve_cost and "reasoning" in _detect_capabilities(model) else 8192
    output_limit = min(output_cap, max_total_tokens - used_tok - prompt_bound)
    reserved, known = estimate_spend_usd_decimal(model, prompt_bound, max(0, output_limit), 0)
    if (max_llm_calls is not None and used_calls >= max_llm_calls
            or output_limit <= 0 or used_cost >= cost_limit or used_cost + reserved > cost_limit
            or (not known and llm_call_fn is None and "_job_budget" in usage_tracker)):
        budget["budget_halted"] = usage_tracker["budget_halted"] = True
        usage_tracker["last_call"] = {"source": "budget_halted", "cache_hit": False, "latency_ms": 0, "truncated": False}
        raise RuntimeError("Replay LLM budget guardrail exceeded or model price unavailable")
    settle = None
    if reserve_cost:
        # Unlisted providers have no reliable rate. Reserve a conservative minimum.
        reserved = reserved if known else max(reserved, Decimal("0.10"))
        settle = reserve_cost(reserved) if used_cost + reserved <= cost_limit else None
        if settle is None:
            usage_tracker["budget_halted"] = True
            usage_tracker["last_call"] = {"source": "budget_halted"}
            raise RuntimeError("Insufficient shadow budget")
        usage_tracker["budget_halted"] = False
        usage_tracker["pending_estimate"] = format(reserved, "f")
    budget["attempts"] = used_calls + 1
    budget["committed_tokens"] = used_tok + prompt_bound + output_limit
    budget["committed_usd"] = format(used_cost + reserved, "f")
    if budget is not usage_tracker:
        usage_tracker["attempts"] = int(usage_tracker.get("attempts", 0)) + 1
    t0 = unix_time()
    usage_info: dict[str, Any] = {}
    if callable(llm_call_fn):
        raw = llm_call_fn(
            messages=messages,
            runtime=runtime,
            schema_version=schema_version,
            response_format=req_fmt,
        )
        if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
            raw_obj, raw_u = raw
            usage_info = _extract_provider_usage(raw_u)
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
        timeout = 60
        if reserve_cost:
            configured = _sf(runtime.get("thinking_timeout"), 120)
            timeout = min(SHADOW_MAX_REQUEST_SECONDS, configured if configured > 0 else 120)
        content_str, _, exec_usage, latency = execute_llm_request(
            messages, model=model, base_url=runtime["base_url"], api_key=runtime["api_key"],
            api_format=runtime.get("api_format"), reasoning_effort=runtime.get("reasoning_effort"),
            temperature=0, response_format=req_fmt, timeout=timeout, allow_fallback=False,
            total_timeout=timeout if reserve_cost else None,
            replay_output_limit=output_limit,
        )
        usage_info = _extract_provider_usage(exec_usage)
        if reserve_cost and usage_info.get("truncated"):
            # Settle reported usage without trying to repair a partial trading plan.
            response = {}
        else:
            try:
                response = json.loads(content_str)
            except ValueError:
                response, _ = repair_json_object(content=content_str)

    if not isinstance(response, dict):
        raise ValueError("Model response is not a JSON object")

    usage_reported = bool(usage_info.get("prompt_tokens") and usage_info.get("completion_tokens"))
    p_tok = int(usage_info.get("prompt_tokens") or _estimate_messages_tokens(messages))
    c_tok = int(usage_info.get("completion_tokens") or max(1, len(content_str) // 4))
    cached_in_tok = int(usage_info.get("cached_tokens") or 0)
    t_tok = int(usage_info.get("total_tokens") or (p_tok + c_tok))
    truncated = bool(usage_info.get("truncated"))
    if usage_info.get("cost_usd") is not None:
        cost_dec = Decimal(str(usage_info["cost_usd"])).quantize(Decimal("0.000001"))
        pricing_known = True
    else:
        cost_dec, pricing_known = estimate_spend_usd_decimal(model, p_tok, c_tok, cached_in_tok)
    if not cost_dec.is_finite() or cost_dec < 0:
        raise ValueError("Invalid model cost")
    if settle:
        if (not usage_reported or not pricing_known) and usage_info.get("cost_usd") is None:
            cost_dec = reserved
            usage_tracker["unconfirmed_calls"] = usage_tracker.get("unconfirmed_calls", 0) + 1
        settle(cost_dec)
        usage_tracker.pop("pending_estimate", None)
    budget["committed_tokens"] = used_tok + (max(t_tok, p_tok + c_tok) if usage_reported else prompt_bound + output_limit)
    budget["committed_usd"] = format(used_cost + (cost_dec if usage_reported or "cost_usd" in usage_info else reserved), "f")
    if budget["committed_tokens"] > max_total_tokens or Decimal(budget["committed_usd"]) > cost_limit:
        budget["budget_halted"] = usage_tracker["budget_halted"] = True
    cost_usd = float(cost_dec)

    if isinstance(usage_tracker, dict):
        usage_tracker["cache_misses"] = int(usage_tracker.get("cache_misses", 0)) + 1
        usage_tracker["prompt_tokens"] = int(usage_tracker.get("prompt_tokens", 0)) + p_tok
        usage_tracker["completion_tokens"] = int(usage_tracker.get("completion_tokens", 0)) + c_tok
        usage_tracker["total_tokens"] = int(usage_tracker.get("total_tokens", 0)) + t_tok
        usage_tracker["provider_cached_tokens"] = int(usage_tracker.get("provider_cached_tokens", 0)) + cached_in_tok
        if usage_reported:
            usage_tracker["usage_reported_calls"] = int(usage_tracker.get("usage_reported_calls", 0)) + 1
        else:
            usage_tracker["usage_estimated_calls"] = int(usage_tracker.get("usage_estimated_calls", 0)) + 1
        if truncated:
            usage_tracker["truncated_responses"] = int(usage_tracker.get("truncated_responses", 0)) + 1
        prev_cost = Decimal(str(usage_tracker.get("estimated_cost_usd_str") or usage_tracker.get("estimated_cost_usd") or "0"))
        new_cost = (prev_cost + cost_dec).quantize(Decimal("0.000001"))
        usage_tracker["estimated_cost_usd_str"] = format(new_cost, "f")
        usage_tracker["estimated_cost_usd"] = round(float(new_cost), 6)
        usage_tracker["pricing_known"] = bool(usage_tracker.get("pricing_known", True)) and pricing_known
        usage_tracker["last_call"] = {
            "source": "llm_live",
            "cache_hit": False,
            "latency_ms": int(latency or 0),
            "truncated": truncated,
        }

    if cache_policy != "no_write" and not truncated:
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


def _backfill_recent(warehouse: Any, venue: str, symbol: str, bar: str, start: int, bar_ms: int) -> None:
    from astra_backend.editions import get_edition
    from astra_backend.exchanges.registry import get_adapter
    from scripts.market_data_service import fetch_candles

    if venue != get_edition().venue:
        return
    limit = (int(unix_time() * 1000) - start) // bar_ms + 2
    if not 0 < limit <= get_adapter(venue).capabilities.max_candle_limit:
        return
    rows = [
        [int(row[0]), *(float(value) for value in row[1:6])]
        for row in fetch_candles(symbol, bar=bar, limit=limit, timeout=8)
        if len(row) >= 9 and row[8] == "1"
    ]
    if rows:
        warehouse.ingest_candles(venue, symbol, bar, rows)


def _load_replay_instrument_specs(symbols: list[str] | Any) -> dict[str, dict[str, Any]]:
    """Load explicit exchange specs (ctVal/lotSz/minSz/tickSz) when available; empty for bare stubs."""
    try:
        from scripts.instrument_pool import load_instruments

        rows = load_instruments() or []
    except Exception as exc:
        _logger.debug("Replay instrument specs unavailable: %s", exc)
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


def _load_replay_oi(
    warehouse: MarketReplayWarehouse, venue: str, symbols: list[str] | Any, start: int, end: int,
) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for sym in symbols:
        try:
            rows = warehouse.query_oi_history(venue, sym, "1h", start - 7 * 86_400_000, end, limit=2400)
            if not rows:
                rows = warehouse.query_oi_history(venue, sym, "1H", start - 7 * 86_400_000, end, limit=2400)
            if rows:
                out[sym] = rows
        except Exception as exc:
            _logger.debug("Skipped OI replay history for %s: %s", sym, exc)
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
            except Exception as exc:
                _logger.debug("Mark 1m sub-bars unavailable for %s: %s", sym, exc)
                rows = []
        if not rows:
            try:
                rows = warehouse.query_candles(venue, sym, "1m", start, end - 60_000, limit=max_rows)
            except Exception as exc:
                _logger.debug("Spot/perp 1m sub-bars unavailable for %s: %s", sym, exc)
                rows = []
        if rows:
            out[sym] = rows
    return out


def _series(warehouse: Any, venue: str, symbols: list[str], start: int, end: int):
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
            "entry_regime": pos.get("entry_regime") or plan.get("entry_regime"),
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
