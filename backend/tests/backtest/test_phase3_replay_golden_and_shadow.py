"""Phase 3 Offline Tests: High-Fidelity Replay, Multi-Venue Ingest, Golden Scenarios & Shadow Runner."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
import sqlite3
import pytest

from astra_backend.sandbox import (
    GOLDEN_SCENARIO_IDS,
    MarketReplayWarehouse,
    PointInTimeReplayEngine,
    SandboxExchangeAdapter,
    list_golden_scenarios,
    run_golden_scenario_comparison,
)
from astra_backend.shadow_runner import (
    get_shadow_report,
    start_shadow_session,
    step_shadow_for_account,
    stop_shadow_session,
)
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, ReplayRequest, run_strategy_replay
from astra_backend.strategy_workbench import StrategyDraft, freeze_draft, save_version
from scripts.backtest.ingest_history import (
    fetch_binance_funding_history,
    fetch_binance_oi_history,
    fetch_gate_funding_history,
    fetch_gate_oi_history,
    fetch_okx_oi_history,
    fetch_paginated_binance_candles,
    fetch_paginated_gate_candles,
    ingest_universe_history,
)


def _day_ms(d: date) -> int:
    return int(datetime.combine(d, time(), tzinfo=timezone.utc).timestamp() * 1000)


def _save_offline_version(monkeypatch, draft: StrategyDraft) -> dict:
    from astra_backend import llm_manager
    from scripts import ai_brain_trader, prompt_library

    monkeypatch.setattr(prompt_library, "active_profile", lambda: {"id": "test", "trading_system": "offline test"})
    monkeypatch.setattr(ai_brain_trader, "read_prompt_override", lambda: "")
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: {
        "model": f"offline-{draft.mode}",
        "api_key": "offline-secret",
        "provider_id": "offline",
        "base_url": "https://offline.invalid",
        "reasoning_effort": "low",
        "api_format": "openai_chat",
    })
    return save_version(freeze_draft(draft))


# =============================================================================
# 1. Sandbox Fidelity & PortfolioPlanV2 Primitives
# =============================================================================


def test_stop_slippage_continuity_with_and_without_mark():
    ad_no_mark = SandboxExchangeAdapter(initial_balance=10_000, slippage=0.0002)
    ad_with_mark = SandboxExchangeAdapter(initial_balance=10_000, slippage=0.0002)
    for ad in (ad_no_mark, ad_with_mark):
        ad.step({"BTC": {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "ts_ms": 1000}})
        ad.place_order("BTC", "buy", contracts=1.0, price=100.0, order_type="market")
        ad.attach_protective_orders("BTC", "long", sl_px=95.0)

    ad_no_mark.step({"BTC": {"open": 98.0, "high": 98.5, "low": 94.0, "close": 94.5, "ts_ms": 2000}})
    ad_with_mark.step(
        {"BTC": {"open": 98.0, "high": 98.5, "low": 94.0, "close": 94.5, "ts_ms": 2000}},
        mark_snapshot={"BTC": {"open": 98.0, "high": 98.5, "low": 94.0, "close": 94.5}},
    )
    exit_no_mark = ad_no_mark._trades[-1]["exit_price"]
    exit_with_mark = ad_with_mark._trades[-1]["exit_price"]
    assert abs(exit_no_mark - exit_with_mark) / exit_no_mark < 0.01
    assert exit_with_mark == pytest.approx(94.5 * (1.0 - 0.0002), rel=1e-4)

    # Explicit stop_slippage continues to override cleanly
    ad_exp = SandboxExchangeAdapter(initial_balance=10_000, slippage=0.0002, stop_slippage=0.01)
    ad_exp.step({"BTC": {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "ts_ms": 1000}})
    ad_exp.place_order("BTC", "buy", contracts=1.0, price=100.0, order_type="market")
    ad_exp.attach_protective_orders("BTC", "long", sl_px=95.0)
    ad_exp.step(
        {"BTC": {"open": 98.0, "high": 98.5, "low": 94.0, "close": 94.5, "ts_ms": 2000}},
        mark_snapshot={"BTC": {"open": 98.0, "high": 98.5, "low": 94.0, "close": 94.5}},
    )
    assert ad_exp._trades[-1]["exit_price"] == pytest.approx(94.5 * 0.99, rel=1e-4)


def test_cross_vs_isolated_liquidation():
    specs = {"BTC": {"ctVal": 0.01}}
    iso = SandboxExchangeAdapter(initial_balance=1000.0, instrument_specs=specs, margin_mode="isolated", slippage=0.0, taker_fee=0.0)
    cross = SandboxExchangeAdapter(initial_balance=1000.0, instrument_specs=specs, margin_mode="cross", slippage=0.0, taker_fee=0.0)
    for ad in (iso, cross):
        ad.step({"BTC": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "ts_ms": 1000}})
        ad.place_order("BTC", "buy", contracts=1000.0, price=100.0, order_type="market", leverage=10.0)
        # Bar drops to 84 (-16% on $1000 notional = -$160 loss -> breaches 10x isolated margin $100, NOT cross equity $1000)
        ad.step({"BTC": {"open": 95.0, "high": 96.0, "low": 84.0, "close": 86.0, "ts_ms": 2000}})

    assert len(iso.positions()) == 0
    assert iso._trades[-1]["exit_reason"] == "LIQUIDATION"
    assert len(cross.positions()) == 1

    # Severe crash wiping out cross equity ($1000 cash -> worst_upl <= -995) DOES liquidate cross
    cross.step({"BTC": {"open": 50.0, "high": 50.0, "low": 0.1, "close": 1.0, "ts_ms": 3000}})
    assert len(cross.positions()) == 0
    assert cross._trades[-1]["exit_reason"] == "LIQUIDATION"


def test_fast_close_position_slippage_and_pos_side():
    ad = SandboxExchangeAdapter(initial_balance=10_000, slippage=0.001, taker_fee=0.0005)
    ad.step({"BTC": {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "ts_ms": 1000}})
    ad.place_order("BTC", "buy", contracts=1.0, order_type="market", pos_side="long")
    ad.place_order("BTC", "sell", contracts=1.0, order_type="market", pos_side="short")
    ad.step({"BTC": {"open": 110.0, "high": 112.0, "low": 109.0, "close": 110.0, "ts_ms": 2000}})
    res_short = ad.fast_close_position("BTC", pos_side="short", exit_reason="CLOSE_SHORT")
    assert len(res_short["result"]) == 1
    assert res_short["result"][0]["exit_price"] == pytest.approx(110.0 * 1.001)
    assert len(ad.positions()) == 1
    assert ad.positions()[0]["side"] == "long"

    res_long = ad.fast_close_position("BTC", pos_side="long")
    assert res_long["result"][0]["exit_price"] == pytest.approx(110.0 * 0.999)
    assert len(ad.positions()) == 0


def test_specs_quantization_post_only_reduce_amend_and_state_roundtrip():
    specs = {"BTC": {"ctVal": 0.1, "lotSz": 0.5, "minSz": 1.0, "tickSz": 0.5, "maxLever": 25.0}}
    ad = SandboxExchangeAdapter(initial_balance=20_000, instrument_specs=specs, margin_mode="cross", slippage=0.0005)
    spec_obj = ad._load_spec("BTC-USDT-SWAP")
    assert spec_obj.ct_val == pytest.approx(0.1)
    assert spec_obj.step_size == pytest.approx(0.5)
    assert spec_obj.min_size == pytest.approx(1.0)
    assert ad.quantize_contracts("BTC", 2.8) == pytest.approx(2.5)
    assert ad.quantize_contracts("BTC", 0.5) == 0.0

    ad.step({"BTC": {"open": 50_000.0, "high": 50_100.0, "low": 49_900.0, "close": 50_000.0, "ts_ms": 1000}})
    # Crossing post_only rejects immediately
    rej = ad.place_order("BTC", "buy", contracts=2.0, price=50_050.0, order_type="post_only")
    assert rej.get("rejected") is True
    assert rej["result"]["reject_reason"] == "post_only_would_cross"
    assert len(ad.open_orders()) == 0

    # Passive post_only rests then fills at exact limit with maker fee
    ok = ad.place_order(
        "BTC", "buy", contracts=4.2, price=49_500.0, order_type="post_only",
        attached_sl_px=48_000.0, attached_tp_px=52_000.0,
    )
    assert ok.get("rejected") is not True
    assert ok["result"]["contracts"] == pytest.approx(4.0)  # quantized to step 0.5
    ad.step({"BTC": {"open": 49_800.0, "high": 49_900.0, "low": 49_400.0, "close": 49_700.0, "ts_ms": 2000}})
    assert len(ad.positions()) == 1
    assert ad.positions()[0]["entry_price"] == pytest.approx(49_500.0)

    # amend_protection honors tighten_only and updates TP
    assert ad.amend_protection("BTC", "long", sl_px=47_500.0, tighten_only=True) is False
    assert ad.amend_protection("BTC", "long", sl_px=48_800.0, tp_px=53_000.0, tighten_only=True) is True
    algo = ad.list_protective_orders("BTC")[0]
    assert algo["sl_trigger_px"] == pytest.approx(48_800.0)
    assert algo["tp_trigger_px"] == pytest.approx(53_000.0)

    # reduce_position scales down contracts and updates live algo contracts
    ad.step({"BTC": {"open": 50_500.0, "high": 50_600.0, "low": 50_400.0, "close": 50_500.0, "ts_ms": 3000}})
    red = ad.reduce_position("BTC", "long", reduce_pct=0.50)
    assert red["reduced"] is True
    assert red["closed_contracts"] == pytest.approx(2.0)
    assert red["remaining_contracts"] == pytest.approx(2.0)
    assert ad.list_protective_orders("BTC")[0]["contracts"] == pytest.approx(2.0)

    # export_state / load_state roundtrip
    exported = ad.export_state()
    ad2 = SandboxExchangeAdapter(instrument_specs=specs)
    ad2.load_state(exported)
    assert ad2.equity == pytest.approx(ad.equity)
    assert len(ad2.positions()) == 1
    assert ad2.list_protective_orders("BTC")[0]["sl_trigger_px"] == pytest.approx(48_800.0)


# =============================================================================
# 2. LLM Replay Cache Migration, Proportional Re-Anchoring & Replay v2
# =============================================================================


def test_llm_replay_cache_migration_and_usage_stats(tmp_path):
    db_path = tmp_path / "legacy_wh.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE llm_replay_cache (
                prompt_hash TEXT NOT NULL,
                model TEXT NOT NULL,
                created_ts_ms INTEGER NOT NULL,
                response_json TEXT NOT NULL,
                latency_ms INTEGER DEFAULT 0,
                PRIMARY KEY(prompt_hash, model)
            )
            """
        )
        conn.execute(
            "INSERT INTO llm_replay_cache VALUES ('h0', 'm0', 1000, '{\"decisions\": {}}', 50)"
        )
        conn.commit()

    wh = MarketReplayWarehouse(db_path)
    old = wh.get_cached_llm_response("h0", "m0")
    assert old is not None and old["schema_version"] == "legacy"

    wh.put_cached_llm_response(
        "h1", "m1", {"schema_version": "llm_portfolio_v2", "decisions": {}},
        created_ts_ms=2000, latency_ms=120, schema_version="llm_portfolio_v2",
        prompt_tokens=300, completion_tokens=100, cost_usd=0.0012,
    )
    hit = wh.get_cached_llm_response("h1", "m1", schema_version="llm_portfolio_v2")
    assert hit is not None
    assert hit["total_tokens"] == 400
    assert hit["cost_usd"] == pytest.approx(0.0012)
    assert wh.get_cached_llm_response("h1", "m1", schema_version="legacy") is None

    stats = wh.get_llm_cache_usage_stats(model="m1")
    assert stats["entries"] == 1
    assert stats["total_tokens"] == 400
    assert stats["cost_usd"] == pytest.approx(0.0012)


def test_replay_v2_actions_stage5_cache_and_budget_guardrail(monkeypatch, tmp_path):
    from scripts import instrument_pool

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [
        {"instId": "BTC-USDT-SWAP", "ctVal": 1.0, "lotSz": 0.001, "minSz": 0.001, "tickSz": 0.01},
        {"instId": "ETH-USDT-SWAP", "ctVal": 1.0, "lotSz": 0.001, "minSz": 0.001, "tickSz": 0.01},
    ])
    start, end = _day_ms(date(2026, 6, 1)), _day_ms(date(2026, 6, 2))
    wh = MarketReplayWarehouse(tmp_path / "candle_warehouse.db")

    for sym, base_px in (("BTC-USDT-SWAP", 100.0), ("ETH-USDT-SWAP", 50.0)):
        h4 = [[ts, base_px, base_px * 1.01, base_px * 0.99, base_px, 100.0]
              for ts in range(start - 100 * FOUR_HOURS_MS, end, FOUR_HOURS_MS)]
        wh.ingest_candles("okx", sym, "4h", h4)
        fast = []
        for idx, ts in enumerate(range(start, end, BAR_MS)):
            # Bar 3 (~1h): enter BTC market (price 200 vs model quote 100 -> tests multiplicative re-anchoring!),
            # ETH passive bid at 48.0 fills on bar 5 dip, then bar 11 triggers reversal breakdown
            if idx < 11:
                px = base_px * (2.0 if sym == "BTC-USDT-SWAP" else 1.0)
                lo = px * (0.94 if idx == 5 and sym == "ETH-USDT-SWAP" else 0.995)
                hi = px * 1.005
            else:
                px = base_px * (1.78 if sym == "BTC-USDT-SWAP" else 0.85)
                lo, hi = px * 0.995, px * 1.005
            fast.append([ts, px, hi, lo, px, 10.0])
        wh.ingest_candles("okx", sym, "15m", fast)

    ver_legacy = _save_offline_version(monkeypatch, StrategyDraft(
        name="Legacy Arm", mode="llm", cadence_minutes=120, exit_policy="managed",
        prompt_profile_id=None, prompt_instruction="test legacy",
    ))
    ver_v2 = _save_offline_version(monkeypatch, StrategyDraft(
        name="V2 Arm", mode="llm_portfolio_v2", cadence_minutes=120, exit_policy="managed",
        prompt_profile_id=None, prompt_instruction="test v2",
    ))

    call_log = {"n": 0}

    def llm_fn(*, messages, schema_version, **_kwargs):
        call_log["n"] += 1
        user_obj = {}
        for m in reversed(messages):
            if m.get("role") == "user":
                import json
                user_obj = json.loads(m["content"])
                break

        if schema_version != "llm_portfolio_v2":
            mkts = {r["symbol"]: r for r in (user_obj.get("market") or [])}
            pos_s = {p.get("instId") for p in (user_obj.get("positions") or [])}
            decs = {}
            if "BTC-USDT-SWAP" not in pos_s and len(pos_s) == 0 and mkts.get("BTC-USDT-SWAP", {}).get("price", 0) > 190:
                # Quote entry at 100 while bar close is 200 -> tests proportional 2x re-anchoring!
                decs["BTC-USDT-SWAP"] = {
                    "action": "BUY_LONG", "confidence": 85,
                    "entry_price": 100.0, "stop_loss_price": 90.0, "take_profit_price": 120.0,
                }
            return {"decisions": decs}, {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "cost_usd": 0.001}

        stage = user_obj.get("stage")
        snap = user_obj.get("canonical_snapshot") or {}
        insts = {r["instId"]: r for r in (snap.get("instruments") or [])}
        pos_map = {r["instId"]: r for r in (snap.get("positions") or [])}
        pm = []
        decs = {}
        if stage == "stage5_post_close_reeval":
            btc = insts["BTC-USDT-SWAP"]
            px = btc["price"]
            decs["BTC-USDT-SWAP"] = {
                "action": "SELL_SHORT", "playbook": "shock_continuation",
                "portfolio_rank": 1, "risk_weight_r": 0.8, "execution_style": "market_ioc",
                "confidence": 88, "entry_price": px,
                "stop_loss_price": round(px * 1.05, 2), "take_profit_price": round(px * 0.88, 2),
            }
        else:
            btc_px = insts["BTC-USDT-SWAP"]["price"]
            if "BTC-USDT-SWAP" in pos_map and btc_px < 180.0:
                pm.append({"instId": "BTC-USDT-SWAP", "action": "CLOSE_MARKET", "confidence": 94, "reversal_watch": True, "invalidation_triggered": True, "reason": "flip"})
            elif "BTC-USDT-SWAP" not in pos_map and btc_px > 190.0:
                decs["BTC-USDT-SWAP"] = {
                    "action": "BUY_LONG", "playbook": "trend_continuation",
                    "portfolio_rank": 1, "risk_weight_r": 0.75, "execution_style": "market_ioc",
                    "confidence": 85, "entry_price": 100.0, "stop_loss_price": 82.0, "take_profit_price": 140.0,
                }
                decs["ETH-USDT-SWAP"] = {
                    "action": "BUY_LONG", "playbook": "trend_continuation",
                    "portfolio_rank": 2, "risk_weight_r": 0.5, "execution_style": "post_only_maker",
                    "confidence": 85, "entry_price": 47.5, "stop_loss_price": 45.0, "take_profit_price": 54.0,
                }
        return {
            "schema_version": "llm_portfolio_v2",
            "macro_assessment": "test",
            "regime_conflicts": [],
            "position_management": pm,
            "pending_orders_management": [],
            "decisions": decs,
        }, {"prompt_tokens": 120, "completion_tokens": 60, "total_tokens": 180, "cost_usd": 0.0015}

    risk = {"min_rr": 1.5, "max_rr": 10.0, "max_positions": 3, "max_direction": 3,
            "margin_ratio": 0.25, "leverage": 3.0, "risk_usdt": 0.0, "max_correlated_r": 1.0}
    req = ReplayRequest(version_ids=[ver_legacy["id"], ver_v2["id"]], symbols=["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
                        start="2026-06-01", end="2026-06-02")
    report = run_strategy_replay(req, venue="okx", risk=risk, progress=lambda _: None, llm_call_fn=llm_fn, warehouse=wh)
    assert len(report["arms"]) == 2
    arm_legacy, arm_v2 = report["arms"]
    # Multiplicative re-anchoring scaled SL=90*(200/100)=180 -> stop triggered at bar 11 (170), positive risk survived!
    assert arm_legacy["metrics"]["trades"][0]["exit_price"] > 150.0
    # V2 triggered CLOSE_MARKET + Stage 5 reversal short + ETH correlated_r rejection!
    assert arm_v2["metrics"]["action_counts"].get("CLOSE_MARKET", 0) >= 1
    assert arm_v2["metrics"]["action_counts"].get("STAGE5_REEVAL_ENTRY", 0) >= 1
    assert arm_v2["decisions"].get("correlated_r_rejected", 0) >= 1
    assert report["comparison"]["divergence_count"] >= 1

    # Re-run exact same request: hits SQLite llm_replay_cache with zero extra LLM invocations!
    prev_calls = call_log["n"]
    report2 = run_strategy_replay(req, venue="okx", risk=risk, progress=lambda _: None, llm_call_fn=llm_fn, warehouse=wh)
    assert call_log["n"] == prev_calls
    assert report2["arms"][1]["token_usage"]["cache_hits"] > 0

    # Budget guardrail check after clearing cache with tight token/cost budget
    with wh._get_conn() as conn:
        conn.execute("DELETE FROM llm_replay_cache")
    req_budget = ReplayRequest(
        version_ids=[ver_v2["id"]], symbols=["BTC-USDT-SWAP"],
        start="2026-06-01", end="2026-06-02", max_total_tokens=1_000, max_cost_usd=0.002,
    )
    res_budget = run_strategy_replay(req_budget, venue="okx", risk=risk, progress=lambda _: None, llm_call_fn=llm_fn, warehouse=wh)
    assert res_budget["arms"][0]["token_usage"]["budget_halted"] is True

    from scripts.news.events import NewsEventStore, normalize_report

    monkeypatch.setenv("ASTRA_NEWS_EVENT_DIR", str(tmp_path))
    first_available = start + 3 * 3_600_000
    event = normalize_report(
        source_id="rss:late", source="test", text="RSA-2048 rumor spreads", url="https://example.org/rsa",
        published_ms=start + 60_000, seen_ms=first_available,
    )
    assert event is not None
    NewsEventStore().ingest([event])
    comparison_req = ReplayRequest(version_ids=[ver_v2["id"]], symbols=req.symbols,
                                   start=req.start, end=req.end, news_events="compare")
    result = run_strategy_replay(comparison_req, venue="okx", risk=risk, progress=lambda _: None,
                                 llm_call_fn=llm_fn, warehouse=wh)
    control, candidate = result["arms"]
    assert control["version_id"] == candidate["version_id"] == ver_v2["id"]
    assert not control["news_events_enabled"] and candidate["news_events_enabled"]
    assert not any(row.get("news_event_refs") for row in control["decision_trace"])
    observed = [row for row in candidate["decision_trace"] if row.get("news_event_refs")]
    assert observed and min(row["as_of"] for row in observed) >= first_available


# =============================================================================
# 3. Multi-Venue History & OI Ingest
# =============================================================================


def test_ingest_okx_oi_binance_and_gate_history_offline(tmp_path):
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    t1 = now_ms - 7_200_000
    t2 = now_ms - 3_600_000
    t3 = now_ms - 1_800_000

    # OKX paginated OI history
    def okx_req(path, params):
        if "open-interest-history" in path:
            if "end" not in params:
                return [[str(t3), "100", "10", "5000000"], [str(t2), "98", "9.8", "4900000"]]
            return [[str(t1), "95", "9.5", "4700000"]]
        if "funding-rate-history" in path:
            return [{"fundingTime": str(t2), "fundingRate": "0.0001", "realizedRate": "0.0001"}]
        return [[str(t2), "100", "102", "99", "101", "50", "0", "0", "1"]]

    oi_okx = fetch_okx_oi_history("BTC-USDT-SWAP", days=1, request_fn=okx_req)
    assert [row["ts_ms"] for row in oi_okx] == [t1, t2, t3]
    assert oi_okx[-1]["oi_usd"] == pytest.approx(5_000_000.0)

    # Binance paginated klines, markPriceKlines, funding, OI
    def bn_req(path, params):
        if path == "/fapi/v1/klines":
            if "endTime" not in params:
                return [[t2, "100", "105", "99", "103", "250", t2 + 1000]]
            return [[t1, "98", "101", "97", "100", "200", t1 + 1000]]
        if path == "/fapi/v1/markPriceKlines":
            return [[t1, "98", "101", "97", "100", "0", t1 + 1000], [t2, "100", "105", "99", "103", "0", t2 + 1000]]
        if path == "/fapi/v1/fundingRate":
            return [{"fundingTime": t2, "fundingRate": "0.00015"}]
        if path == "/futures/data/openInterestHist":
            return [{"timestamp": t2, "sumOpenInterestValue": "8800000"}]
        return []

    bn_c = fetch_paginated_binance_candles("BTC-USDT-SWAP", days=1, request_fn=bn_req)
    assert len(bn_c) == 2 and bn_c[0][0] == t1 and bn_c[1][5] == 250.0
    assert fetch_paginated_binance_candles("BTC-USDT-SWAP", days=1, mark=True, request_fn=bn_req)[0][5] == 0.0
    assert fetch_binance_funding_history("BTC-USDT-SWAP", days=1, request_fn=bn_req)[0]["funding_rate"] == pytest.approx(0.00015)
    assert fetch_binance_oi_history("BTC-USDT-SWAP", days=1, request_fn=bn_req)[0]["oi_usd"] == pytest.approx(8_800_000.0)

    # Gate klines, mark_ prefix candles, funding, OI
    seen_gate_contracts = []

    def gate_req(path, params):
        if path == "/futures/usdt/candlesticks":
            seen_gate_contracts.append(params.get("contract"))
            if params.get("contract", "").startswith("mark_"):
                return [{"t": t2 // 1000, "o": "100", "h": "102", "l": "99", "c": "101", "v": "999"}]
            return [{"t": t2 // 1000, "o": "100", "h": "103", "l": "99", "c": "102", "v": "333"}]
        if path == "/futures/usdt/funding_rate":
            return [{"t": t2 // 1000, "r": "0.00012"}]
        if path == "/futures/usdt/contract_stats":
            return [{"time": t2 // 1000, "open_interest_usd": "6600000"}]
        return []

    assert fetch_paginated_gate_candles("BTC-USDT-SWAP", days=1, request_fn=gate_req)[0][5] == pytest.approx(333.0)
    assert fetch_paginated_gate_candles("BTC-USDT-SWAP", days=1, mark=True, request_fn=gate_req)[0][5] == 0.0
    assert "mark_BTC_USDT" in seen_gate_contracts
    assert fetch_gate_funding_history("BTC-USDT-SWAP", days=1, request_fn=gate_req)[0]["funding_rate"] == pytest.approx(0.00012)
    assert fetch_gate_oi_history("BTC-USDT-SWAP", days=1, request_fn=gate_req)[0]["oi_usd"] == pytest.approx(6_600_000.0)

    wh = MarketReplayWarehouse(tmp_path / "multi_venue.db")
    res_bn = ingest_universe_history(
        wh, symbols=("BTC-USDT-SWAP",), bars=("1H",), days=1,
        include_funding=True, include_mark=True, include_oi=True, venue="binance", request_fn=bn_req,
    )
    assert res_bn["venue"] == "binance"
    assert res_bn["symbols"]["BTC-USDT-SWAP"]["oi_1h"] == 1
    assert len(wh.query_candles("binance-mark", "BTC-USDT-SWAP", "1H")) == 2
    assert len(wh.query_oi_history("binance", "BTC-USDT-SWAP", "1H")) == 1


# =============================================================================
# 4. Built-in 3 Golden Scenarios
# =============================================================================


def test_golden_scenarios_catalog_and_all_three_comparisons():
    catalog = list_golden_scenarios()
    assert tuple(row["id"] for row in catalog) == GOLDEN_SCENARIO_IDS

    r_rev = run_golden_scenario_comparison("trend_breakdown_reversal")
    assert r_rev["v2"]["metrics"]["total_return_pct"] > r_rev["legacy"]["metrics"]["total_return_pct"]
    assert r_rev["v2"]["metrics"]["action_counts"].get("CLOSE_MARKET", 0) >= 1
    assert r_rev["v2"]["metrics"]["action_counts"].get("STAGE5_REEVAL_ENTRY", 0) >= 1
    assert r_rev["comparison"]["divergence_count"] >= 1

    r_chop = run_golden_scenario_comparison("chop_false_breakout_whipsaw")
    assert r_chop["v2"]["metrics"]["fees_usdt"] < r_chop["legacy"]["metrics"]["fees_usdt"]
    assert r_chop["v2"]["metrics"]["total_return_pct"] > r_chop["legacy"]["metrics"]["total_return_pct"]
    assert r_chop["v2"]["metrics"]["max_drawdown_pct"] < r_chop["legacy"]["metrics"]["max_drawdown_pct"]
    assert r_chop["v2"]["decisions"].get("range_pending_cancelled", 0) >= 1
    assert r_chop["v2"]["decisions"].get("BUY_LONG", 0) >= 1
    assert r_chop["v2"]["decisions"].get("SELL_SHORT", 0) >= 1

    r_crash = run_golden_scenario_comparison("btc_crash_correlated_stress")
    assert r_crash["v2"]["metrics"]["max_drawdown_pct"] < r_crash["legacy"]["metrics"]["max_drawdown_pct"]
    assert r_crash["v2"]["metrics"]["total_return_pct"] > r_crash["legacy"]["metrics"]["total_return_pct"]
    assert r_crash["v2"]["decisions"].get("correlated_r_rejected", 0) >= 1
    assert r_crash["v2"]["metrics"]["action_counts"].get("CLOSE_MARKET", 0) >= 1
    assert r_crash["v2"]["metrics"]["action_counts"].get("REDUCE_PARTIAL", 0) >= 1


# =============================================================================
# 5. Real-Time Parallel Shadow Runner & Trader Fail-Soft Hook
# =============================================================================


def test_shadow_runner_single_session_persistence_and_v2_report(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    wh = MarketReplayWarehouse(tmp_path / "shadow_wh.db")
    state_dir = tmp_path / "shadow_runs"
    acct = "okx_live_acct"
    ver = _save_offline_version(monkeypatch, StrategyDraft(
        name="Shadow V2", mode="llm_portfolio_v2", cadence_minutes=15,
        prompt_profile_id=None, prompt_instruction="shadow test",
    ))

    sess = start_shadow_session(acct, ver["id"], initial_equity=10_000.0, state_dir=state_dir)
    assert sess["status"] == "active"

    # Enforces max 1 active shadow version per account unless replace=True
    with pytest.raises(ValueError, match="already has active shadow session"):
        start_shadow_session(acct, ver["id"], replace=False, state_dir=state_dir)

    cycle_idx = {"n": 0}

    def shadow_llm(*, messages, **_kwargs):
        import json
        cycle_idx["n"] += 1
        user_obj = json.loads(messages[-1]["content"])
        stage = user_obj.get("stage")
        snap = user_obj.get("canonical_snapshot") or {}
        inst = {r["instId"]: r for r in (snap.get("instruments") or [])}
        px = float(inst["BTC-USDT-SWAP"]["price"])
        if stage == "stage5_post_close_reeval":
            return {
                "schema_version": "llm_portfolio_v2", "macro_assessment": "reeval",
                "regime_conflicts": [], "position_management": [], "pending_orders_management": [],
                "decisions": {"BTC-USDT-SWAP": {
                    "action": "SELL_SHORT", "playbook": "shock_continuation",
                    "portfolio_rank": 1, "risk_weight_r": 0.8, "execution_style": "market_ioc",
                    "confidence": 88, "entry_price": px,
                    "stop_loss_price": round(px * 1.03, 2), "take_profit_price": round(px * 0.92, 2),
                }},
            }
        if cycle_idx["n"] == 1:
            return {
                "schema_version": "llm_portfolio_v2", "macro_assessment": "c1",
                "regime_conflicts": [], "position_management": [], "pending_orders_management": [],
                "decisions": {"BTC-USDT-SWAP": {
                    "action": "BUY_LONG", "playbook": "trend_continuation",
                    "portfolio_rank": 1, "risk_weight_r": 0.8, "execution_style": "market_ioc",
                    "confidence": 86, "entry_price": px,
                    "stop_loss_price": round(px * 0.96, 2), "take_profit_price": round(px * 1.09, 2),
                }},
            }
        return {
            "schema_version": "llm_portfolio_v2", "macro_assessment": "c2",
            "regime_conflicts": [], "pending_orders_management": [],
            "position_management": [{"instId": "BTC-USDT-SWAP", "action": "CLOSE_MARKET", "reversal_watch": True, "reason": "flip"}],
            "decisions": {"BTC-USDT-SWAP": {"action": "WAIT", "confidence": 50}},
        }

    # Cycle 1: Open virtual BTC long (live brain decides WAIT -> logs divergence!)
    s1 = step_shadow_for_account(
        acct,
        all_factors=[{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60_000.0, "atr": 600.0, "fundingRate": 0.0001}],
        live_brain_cache={"BTC-USDT-SWAP": {"decision": {"action": "WAIT"}}},
        live_equity_usdt=10_000.0,
        as_of_ms=1_780_000_000_000,
        state_dir=state_dir,
        llm_call_fn=shadow_llm,
        warehouse=wh,
    )
    assert s1 is not None and s1["cycles_evaluated"] == 1
    assert "BTC-USDT-SWAP" in s1["diverged_symbols"]

    # Cycle 2: Close virtual BTC long + Stage 5 flip short cleanly across persisted boundary
    s2 = step_shadow_for_account(
        acct,
        all_factors=[{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60_600.0, "atr": 600.0, "fundingRate": 0.0001}],
        live_brain_cache={"BTC-USDT-SWAP": {"decision": {"action": "BUY_LONG"}}},
        live_equity_usdt=10_050.0,
        as_of_ms=1_780_000_900_000,
        state_dir=state_dir,
        llm_call_fn=shadow_llm,
        warehouse=wh,
    )
    assert s2 is not None and s2["cycles_evaluated"] == 2
    assert s2["actions_executed"].get("CLOSE_MARKET") == 1
    assert s2["actions_executed"].get("STAGE5_REEVAL_ENTRY") == 1

    # Cycle 3: Price moves down in favor of short -> virtual profit increases!
    final_rep = stop_shadow_session(acct, state_dir=state_dir)
    assert final_rep is not None and final_rep["status"] == "stopped"
    assert final_rep["divergence_count"] >= 2
    assert final_rep["live_return_pct"] == pytest.approx(0.5)
    assert final_rep["alpha_vs_live_pct"] is not None
    assert len(final_rep["open_positions"]) == 1
    assert final_rep["open_positions"][0]["side"] == "short"

    # Stopped session ignores subsequent live cycles
    assert step_shadow_for_account(
        acct, all_factors=[{"instId": "BTC-USDT-SWAP", "price": 59_000.0}], state_dir=state_dir,
    ) is None
    assert get_shadow_report(acct, state_dir=state_dir)["status"] == "stopped"


def test_ai_factor_trader_shadow_hook_fail_soft(monkeypatch, tmp_path):
    from scripts import ai_factor_trader
    import astra_backend.shadow_runner as sr

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ai_factor_trader, "DATA_DIR", str(tmp_path))
    calls = {"n": 0}

    def boom(*_args, **_kwargs):
        calls["n"] += 1
        raise RuntimeError("simulated shadow crash")

    monkeypatch.setattr(sr, "step_shadow_for_account", boom)
    res = ai_factor_trader._archive_snapshot_and_shadow_eval(
        [{"instId": "BTC-USDT-SWAP", "price": 60_000.0, "atr": 500.0}],
        {"BTC-USDT-SWAP": {"decision": {"action": "WAIT", "confidence": 50}}},
        timestamp_full="2026-06-01T00:00:00Z",
        db_path=str(tmp_path / "arch.db"),
        shadow_log_path=str(tmp_path / "shadow_eval.jsonl"),
    )
    assert calls["n"] == 1
    assert res["archived"] == 1
