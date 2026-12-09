"""Comprehensive v1.0.1 Tests: CandidatePortfolioV3, QuantPure, Live Dispatch, Replay, Shadow, Parity, and Execution Guards."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import time
import urllib
from unittest.mock import MagicMock, patch

import pytest

from astra_backend import playbook_registry as pr
from astra_backend import strategy_workbench as sw
from astra_backend.council.debate import execute_council_debate
from astra_backend.parity_audit import run_parity_audit
from astra_backend.sandbox import MarketReplayWarehouse
from astra_backend.shadow_runner import get_shadow_report, start_shadow_session, step_shadow_for_account
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, ReplayRequest, run_strategy_replay
from astra_backend.trace_store import TraceStore
from scripts.brain import decisions, dispatch, veto
from scripts.brain.portfolio_allocator import allocate_portfolio_v3, build_v3_candidate_decisions, select_execution_style
from scripts.factors.opportunity_bundle import (
    OpportunityBundle,
    OpportunityCandidate,
    aggregate_15m_to_1h,
    build_opportunity_bundle,
)
from scripts.trader import entry_execution, entry_guards


def _make_bars_chron(closes, step_ms, *, spreads=None, ts_start=1_700_000_000_000):
    rows = []
    for i, c in enumerate(closes):
        sp = spreads[i] if spreads else max(0.2, abs(c) * 0.008)
        o = closes[i - 1] if i > 0 else c
        rows.append([str(ts_start + i * step_ms), f"{o:.4f}", f"{c + sp:.4f}", f"{c - sp:.4f}", f"{c:.4f}", "100", "100", "10000", "1"])
    return list(reversed(rows))  # newest-first OKX style


def _sample_v3_packages(monkeypatch=None, tmp_path=None, *, trigger_sol=True, open_btc_pos=None):
    btc_f = {
        "bars_4h": 95, "close_4h": 90_000.0, "atr_4h": 1200.0, "atr_4h_pct": 1.33,
        "rsi_4h": 55.0, "ema21_4h": 89_000.0, "ema55_4h": 87_000.0,
        "ret_3d_pct": 1.0, "ret_14d_pct": 3.0,
        "donchian_high_60_4h": 95_000.0, "donchian_low_60_4h": 82_000.0,
    }
    sol_f = {
        "bars_4h": 95, "close_4h": 156.0 if trigger_sol else 142.0,
        "atr_4h": 3.0, "atr_4h_pct": 1.9,
        "rsi_4h": 62.0, "ema21_4h": 146.0, "ema55_4h": 136.0,
        "ret_3d_pct": 4.0, "ret_14d_pct": 12.0 if trigger_sol else 1.5,
        "donchian_high_60_4h": 150.0, "donchian_low_60_4h": 120.0,
    }
    # 1H bars generating a shock_confirm_fade setup when extended
    h1_bars = _make_bars_chron([150.0] * 25 + [157.5, 156.0], 3_600_000, spreads=[0.8] * 27)
    btc_pkg = {
        "instId": "BTC-USDT-SWAP", "name": "BTC", "price": 90_000.0, "precision": 1,
        "data_quality": "valid", "bidPx": 89_999.0, "askPx": 90_001.0, "spread_bps": 0.22,
        "chg24h": 1.0, "ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01,
        "features_4h": btc_f,
        "relative_strength": {"btc_beta": 1.0},
    }
    if open_btc_pos is not None:
        btc_pkg["position"] = open_btc_pos
    sol_pkg = {
        "instId": "SOL-USDT-SWAP", "name": "SOL",
        "price": 156.0 if trigger_sol else 142.0, "precision": 2,
        "data_quality": "valid",
        "bidPx": 155.9 if trigger_sol else 141.9,
        "askPx": 156.1 if trigger_sol else 142.1,
        "spread_bps": 1.2,
        "chg24h": 3.0, "ctVal": 1.0, "lotSz": 0.1, "minSz": 0.1,
        "features_4h": sol_f,
        "bars_1h": h1_bars,
        "relative_strength": {"btc_beta": 1.6},
    }
    return [btc_pkg, sol_pkg]


def test_opportunity_bundle_net_rr_1h_agg_and_portfolio_allocator(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))

    # 15m -> 1H deterministic closed bar aggregation
    start_15m = 1_700_000_000_000 - (1_700_000_000_000 % 3_600_000)
    m15 = [[start_15m + i * 900_000, 100.0 + i, 102.0 + i, 99.0 + i, 101.0 + i, 50.0] for i in range(8)]
    h1 = aggregate_15m_to_1h(m15, as_of_ms=start_15m + 8 * 900_000)
    assert len(h1) == 2
    assert h1[0][1] == 100.0 and h1[0][4] == 104.0

    # Build bundle with open BTC long that hits thesis invalidation (close < ema55 and opposite regime)
    pkgs = _sample_v3_packages(trigger_sol=True, open_btc_pos={
        "instId": "BTC-USDT-SWAP", "side": "long", "pos": "1.0", "avgPx": "93000.0",
        "markPx": "86000.0", "trailingStopPx": "85000.0", "playbook": "S4_DONCHIAN_BREAKOUT",
        "invalidation_rule": "close < donchian_low",
    })
    pkgs[0]["features_4h"]["close_4h"] = 81_000.0
    pkgs[0]["features_4h"]["ret_14d_pct"] = -9.0
    pkgs[0]["features_4h"]["ema21_4h"] = 84_000.0
    pkgs[0]["features_4h"]["ema55_4h"] = 88_000.0
    pkgs[0]["price"] = 81_000.0

    pol = pr.effective_playbook_policy({"allow_experimental_playbooks": True}, root=tmp_path)
    bundle = build_opportunity_bundle(
        packages=pkgs,
        open_positions=[pkgs[0]["position"]],
        min_net_rr=1.5,
        max_gross_rr=4.0,
        allow_experimental=True,
        playbook_policy=pol,
        cost_bps_by_symbol={"SOL-USDT-SWAP": 16.0},
    )
    assert any(c.playbook == "S4_DONCHIAN_BREAKOUT" and c.inst_id == "SOL-USDT-SWAP" for c in bundle.candidates)
    for c in bundle.candidates:
        assert c.cost_bps >= 14.0
        assert c.net_rr_after_cost > 0

    # Veto REDUCE vs APPROVE halves allocation contracts / R-weight
    cand_id = bundle.candidates[0].candidate_id
    alloc_app = allocate_portfolio_v3(
        bundle=bundle, packages=pkgs, equity_usdt=10_000.0, free_margin_usdt=10_000.0,
        risk={"leverage": 4.0, "min_rr": 1.5, "max_rr": 4.0, "max_positions": 3, "max_direction": 2,
              "risk_ratio": 0.015, "max_portfolio_open_r": 3.0, "max_correlated_r": 2.5,
              "max_initial_entry_r": 1.0, "margin_ratio": 0.8},
        playbook_policy=pol, veto_reviews={cand_id: {"verdict": "APPROVE", "reason": "ok"}},
        strategy_mode="candidate_portfolio_v3",
    )
    alloc_red = allocate_portfolio_v3(
        bundle=bundle, packages=pkgs, equity_usdt=10_000.0, free_margin_usdt=10_000.0,
        risk={"leverage": 4.0, "min_rr": 1.5, "max_rr": 4.0, "max_positions": 3, "max_direction": 2,
              "risk_ratio": 0.015, "max_portfolio_open_r": 3.0, "max_correlated_r": 2.5,
              "max_initial_entry_r": 1.0, "margin_ratio": 0.8},
        playbook_policy=pol, veto_reviews={cand_id: {"verdict": "REDUCE", "reason": "half"}},
        strategy_mode="candidate_portfolio_v3",
    )
    assert len(alloc_app["orders"]) == 1
    assert alloc_red["orders"][0]["contracts"] < alloc_app["orders"][0]["contracts"]
    assert select_execution_style(bundle.candidates[0], pkgs[1]) in {"post_only_maker", "pullback_limit", "market_ioc"}


def test_v3_dispatch_zero_token_idle_and_quant_pure_and_council_veto(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    trace_db = tmp_path / "trace.db"
    monkeypatch.setenv("ASTRA_TRACE_DB", str(trace_db))

    def _run(pkgs, strategy, llm_fn, *, council_cfg=None, council_fn=None):
        cache_p = tmp_path / "cache.json"
        hist_p = tmp_path / "history.json"
        pos_p = tmp_path / "pos.json"
        health = []
        written = {}

        def _write(path, payload):
            written[str(path)] = payload
            Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        def _assemble(**k):
            return decisions.assemble_decision_cache(
                k["packages"], k["decisions_dict"], k["active_inst_ids"], k["active_position_sides"],
                k["time_str"], k["macro_summary"], policy_snapshot=k["policy_snapshot"],
                council_status=k["council_status"], data_dir=str(tmp_path), max_leverage=5.0,
                min_leverage=2.0, safe_float=lambda v, d=0.0: float(v if v not in (None, "") else d),
                get_system_version_tag=lambda: "1.0.1",
                validate=lambda p, d_item, ids, sides: (str(d_item.get("action") or "WAIT"), "", float(d_item.get("net_rr_after_cost") or 2.0)),
            )

        from astra_backend import council_manager, file_locks
        with (
            patch.object(council_manager, "load_council_config", lambda: dict(council_cfg or {"enabled": False})),
            patch.object(council_manager, "execute_council_debate", council_fn or (lambda *a, **k: ({}, {}))),
            patch.object(file_locks, "file_lock", lambda p: __import__("contextlib").nullcontext()),
        ):
            res = dispatch.dispatch_llm_and_persist_decisions(
                AI_DECISION_CACHE_FILE=str(cache_p), AI_DECISION_HISTORY_FILE=str(hist_p),
                AI_POSITION_MANAGEMENT_FILE=str(pos_p), Any=object, Dict=dict,
                _build_effective_prompt_text=lambda **k: "FULL",
                _build_history_record=lambda **k: dict(k),
                _normalize_position_management=lambda lst, *a, **k: list(lst),
                _record_cycle_health=lambda *a: health.append(a),
                active_inst_ids=set(), active_position_sides={}, api_format="openai_chat",
                api_key="", assemble_decision_cache=_assemble, atomic_write_json=_write,
                base_url="", effective_system_prompt="SYS", effort="low",
                execute_brain_pending_cancels=lambda lst: None, execute_llm_request=llm_fn,
                json=json, model_name="v3-test", os=os, packages=pkgs,
                policy_hash="h", policy_snapshot={}, policy_summary="s", policy_version="v1",
                prompt="P", repair_json_object=lambda s: (json.loads(s), {}),
                runtime_context={"account_key": "okx:demo:t1", "venue": "okx", "environment": "demo", "usdt_available": 10_000.0},
                safe_float=lambda v: float(v or 0.0),
                telemetry=SimpleNamespace(finish=lambda *a, **k: None),
                thinking_timeout=20.0, time=time, time_str="2026-12-09 12:00:00",
                urllib=urllib, strategy=strategy,
            )
        return res, written, health

    # 1. Zero-Token Idle when trigger_sol=False in candidate_portfolio_v3
    idle_llm = MagicMock(side_effect=AssertionError("LLM must NOT be called when 0 candidates!"))
    res_idle, written_idle, health_idle = _run(
        _sample_v3_packages(trigger_sol=False),
        {"id": "v3_idle", "mode": "candidate_portfolio_v3", "cadence_minutes": 60, "exit_policy": "managed"},
        idle_llm,
    )
    idle_llm.assert_not_called()
    assert health_idle == [("ok",)]
    assert res_idle["SOL-USDT-SWAP"]["decision"]["action"] == "WAIT"
    funnel_data = json.loads((tmp_path / "opportunity_funnel_latest.json").read_text(encoding="utf-8"))
    assert funnel_data["zero_token_idle"] is True and funnel_data["tokens_saved"] is True

    # 2. quant_pure works with execute_llm_request=None and generates deterministic entry
    res_qp, written_qp, _ = _run(
        _sample_v3_packages(trigger_sol=True),
        {"id": "qp1", "mode": "quant_pure", "cadence_minutes": 60, "exit_policy": "managed"},
        None,
    )
    assert res_qp["SOL-USDT-SWAP"]["decision"]["action"] == "BUY_LONG"
    assert res_qp["SOL-USDT-SWAP"]["decision"]["playbook"] == "S4_DONCHIAN_BREAKOUT"

    # 3. Council V3 Veto Mode (execute_council_debate with v3_veto_mode=True)
    cio_calls = []

    def fake_exec(**kw):
        cio_calls.append(kw)
        return (json.dumps({
            "macro_assessment": "V3 Council Approved with caution",
            "veto_reviews": {"SOL-USDT-SWAP": {"verdict": "REDUCE", "reason": "extended 1h"}},
            "position_reviews": {},
            "regime_conflicts": [],
        }), "", {"prompt_tokens": 50, "completion_tokens": 25}, 110)

    with patch("astra_backend.llm_manager.execute_llm_request", fake_exec):
        with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value={"model": "cio-v3"}):
            out, transcript = execute_council_debate(
                lambda: {"enabled": True, "consensus_mode": "standard", "roles": {"cio": {"is_arbitrator": True, "enabled": True}}},
                lambda s: {"model": "cio-v3", "base_url": "https://x", "api_key": "k", "api_format": "openai_chat", "effort": "low"},
                lambda *a, **k: {}, lambda *a, **k: {},
                "CANDIDATES", "SYS", timeout=60.0, v3_veto_mode=True,
            )
    assert transcript["v3_veto_mode"] is True
    assert out["veto_reviews"]["SOL-USDT-SWAP"]["verdict"] == "REDUCE"


def test_v3_replay_shadow_parity_and_execution_guards(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    from scripts import instrument_pool, prompt_library

    monkeypatch.setattr(prompt_library, "active_profile", lambda: {"id": "p", "trading_system": "sys"})
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [
        {"instId": "BTC-USDT-SWAP", "ctVal": 0.01, "lotSz": 0.01, "minSz": 0.01, "tickSz": 0.1},
        {"instId": "SOL-USDT-SWAP", "ctVal": 1.0, "lotSz": 0.1, "minSz": 0.1, "tickSz": 0.01},
    ])

    # Check Execution Guards enforce V3 range gate AND accept S4 breakout cleanly
    sol_pkg = _sample_v3_packages(trigger_sol=True)[1]
    from scripts.trader.sizing import estimate_portfolio_open_risk_r, size_for_stop_risk
    common_guard_kw = dict(
        is_long=True,
        f={**sol_pkg, "instId": "SOL-USDT-SWAP", "atr_1h": 3.0, "trend_4h_bullish": True},
        ai_conf=82.0,
        limit_px=156.0,
        sl_px=147.0,
        actual_sz=1.0,
        ai_margin=200.0,
        ai_lever=3.0,
        ct_val=1.0,
        step_sz=0.1,
        min_sz=0.1,
        usdt_available=10_000.0,
        asset_margin_cap=3000.0,
        all_factors=[sol_pkg],
        trackers={},
        is_scale_in=False,
        cycle_budget={"open_risk_r": 0.0},
        counter_4h_min_confidence=85.0,
        counter_4h_risk_scale=0.5,
        max_portfolio_open_risk_r=3.0,
        risk_per_trade_equity_ratio=0.015,
        max_risk_per_trade_usdt=150.0,
        corr_cap=2.5,
        min_sl_mult=1.5,
        macro_counter_enabled=False,
        macro_counter_min_conf=80.0,
        max_initial_entry_r=1.0,
        atr_floor_ratio=0.005,
        apply_confidence_tier_fn=lambda *_a, **_k: {},
        resolve_equity_fn=lambda avail, **_a: float(avail),
        estimate_open_risk_fn=estimate_portfolio_open_risk_r,
        size_for_stop_risk_fn=size_for_stop_risk,
        collect_legs_fn=lambda *_a, **_k: ([], [], []),
    )
    ok_range, _, _, range_reason = entry_guards.apply_phase2b_entry_risk_controls_impl(
        ai_decision={"schema_version": "candidate_portfolio_v3", "strategy_mode": "candidate_portfolio_v3", "playbook": "wide_range_repricing", "confidence": 82.0},
        **common_guard_kw,
    )
    assert not ok_range and range_reason == "range_missing_closed_rejection"
    ok_guard, _sz_g, _m_g, reason = entry_guards.apply_phase2b_entry_risk_controls_impl(
        ai_decision={"schema_version": "quant_pure", "strategy_mode": "quant_pure", "playbook": "S4_DONCHIAN_BREAKOUT", "confidence": 82.0},
        **common_guard_kw,
    )
    assert ok_guard, reason

    # Run Strategy Replay for quant_pure & candidate_portfolio_v3
    from datetime import date, datetime, time as dt_time, timezone
    wh = MarketReplayWarehouse(tmp_path / "candle_warehouse.db")
    start = int(datetime.combine(date(2026, 5, 29), dt_time(), tzinfo=timezone.utc).timestamp() * 1000)
    end = int(datetime.combine(date(2026, 5, 30), dt_time(), tzinfo=timezone.utc).timestamp() * 1000)

    # Populate 100 prior 4H bars with flat BTC and breaking-out SOL
    btc_closes = [90_000.0] * 100
    sol_closes = [140.0] * 98 + [156.0, 158.0]
    for sym, closes in (("BTC-USDT-SWAP", btc_closes), ("SOL-USDT-SWAP", sol_closes)):
        h4 = [[start - (100 - idx) * FOUR_HOURS_MS, c, c * 1.01, c * 0.99, c, 100.0] for idx, c in enumerate(closes)]
        cur = start
        while cur <= end:
            c = closes[-1]
            h4.append([cur, c, c * 1.01, c * 0.99, c, 100.0])
            cur += FOUR_HOURS_MS
        wh.ingest_candles("okx", sym, "4h", h4)
        m15 = [[ts, closes[-1], closes[-1] * 1.005, closes[-1] * 0.995, closes[-1], 25.0] for ts in range(start, end, BAR_MS)]
        wh.ingest_candles("okx", sym, "15m", m15)

    ver_qp = sw.save_version(sw.freeze_draft(sw.StrategyDraft(
        name="Quant Pure Arm", mode="quant_pure", cadence_minutes=60, exit_policy="managed", prompt_profile_id=None, prompt_instruction=None,
    )))
    ver_v3 = sw.save_version({
        "name": "V3 Det Arm", "mode": "candidate_portfolio_v3", "schema_version": "candidate_portfolio_v3",
        "veto_mode": "deterministic", "cadence_minutes": 60, "exit_policy": "managed",
        "counter_4h_policy": "strict_4h", "council_enabled": False,
    })

    rep = run_strategy_replay(
        ReplayRequest(
            version_ids=[ver_qp["id"], ver_v3["id"]],
            start="2026-05-29",
            end="2026-05-30",
            symbols=["BTC-USDT-SWAP", "SOL-USDT-SWAP"],
            use_calibrated_costs=False,
        ),
        venue="okx",
        risk={"leverage": 3.0, "min_rr": 1.4, "max_rr": 4.0, "max_positions": 3, "max_direction": 2,
              "risk_usdt": 150.0, "margin_ratio": 0.8},
        progress=lambda _s: None,
        warehouse=wh,
    )
    assert len(rep["arms"]) == 2
    assert rep["arms"][0]["schema_version"] == "quant_pure"
    assert "funnel_summary" in rep["arms"][1]

    # Shadow runner evaluates V3 / Quant Pure cleanly
    sess = start_shadow_session("okx:demo:s1", ver_qp["id"], initial_equity=10_000.0, state_dir=tmp_path / "shadow_runs")
    assert sess["status"] == "active"
    s1 = step_shadow_for_account(
        "okx:demo:s1", all_factors=_sample_v3_packages(trigger_sol=True),
        live_brain_cache={"SOL-USDT-SWAP": {"decision": {"action": "WAIT"}}},
        live_equity_usdt=10_000.0, as_of_ms=start, state_dir=tmp_path / "shadow_runs", warehouse=wh,
    )
    assert s1 is not None and s1["cycles_evaluated"] == 1
    assert "SOL-USDT-SWAP" in s1["diverged_symbols"]
    assert get_shadow_report("okx:demo:s1", state_dir=tmp_path / "shadow_runs")["open_positions"]

    # Parity audit deterministically verifies a QuantPure cycle from TraceStore at 100%
    store = TraceStore(db_path=tmp_path / "parity.db")
    pkgs_p = _sample_v3_packages(trigger_sol=True)
    _, alloc_p = build_v3_candidate_decisions(
        packages=pkgs_p, equity_usdt=10_000.0, free_margin_usdt=10_000.0,
        risk={"leverage": 3.0, "min_rr": 1.4, "max_rr": 4.0, "max_positions": 3, "max_direction": 2,
              "risk_ratio": 0.015, "max_portfolio_open_r": 3.0, "max_correlated_r": 2.5,
              "max_initial_entry_r": 1.0, "margin_ratio": 0.8},
        version={"mode": "quant_pure"}, playbook_policy=pr.effective_playbook_policy(root=tmp_path),
    )
    sol_dec = alloc_p["decisions"]["SOL-USDT-SWAP"]
    now_ms = int(time.time() * 1000)
    cid = store.record_cycle(
        account_key="okx:demo:p1", venue="okx", environment="demo",
        strategy_version_id="qp_parity", strategy_schema="quant_pure",
        trigger_type="scheduled", as_of_ms=now_ms - 10_000,
        snapshot={"packages": pkgs_p, "positions": [], "usdt_available": 10_000.0,
                  "risk": {"leverage": 3.0, "min_rr": 1.4, "max_rr": 4.0, "max_positions": 3, "max_direction": 2,
                           "risk_ratio": 0.015, "max_portfolio_open_r": 3.0, "max_correlated_r": 2.5,
                           "max_initial_entry_r": 1.0, "margin_ratio": 0.8}},
        plan=alloc_p, created_ms=now_ms - 10_000,
    )
    store.upsert_decision_items(cid, [{
        "item_kind": "entry", "inst_id": "SOL-USDT-SWAP", "action": sol_dec["action"],
        "planned_entry_px": sol_dec["entry_price"], "planned_sl_px": sol_dec["stop_loss_price"],
        "planned_tp_px": sol_dec["take_profit_price"], "status": "selected",
    }])
    audit_rep = run_parity_audit(store, lookback_hours=24, now_ms=now_ms)
    assert audit_rep["checked_cycles"] == 1
    assert audit_rep["intent_match_rate_pct"] == 100.0
    assert audit_rep["geometry_drift_bps_median"] == 0.0
