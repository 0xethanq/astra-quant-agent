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
                prompt="P", repair_json_object=lambda content: (json.loads(content), {}),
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

    assert res_qp["SOL-USDT-SWAP"]["decision"]["candidate_id"]
    strategy = {"id": "v3_review", "mode": "candidate_portfolio_v3", "veto_mode": "llm_veto",
                "cadence_minutes": 60, "exit_policy": "managed"}
    for unavailable in (None, MagicMock(side_effect=TimeoutError()), lambda **kw: ("{}", "", {}, 0)):
        pkgs = _sample_v3_packages(open_btc_pos={
            "posSide": "net", "pos": "1", "markPx": "89000", "trailingStopPx": "89500",
        })
        cache, written, health = _run(pkgs, strategy, unavailable)
        assert cache["SOL-USDT-SWAP"]["decision"]["action"] == "WAIT"
        assert health[-1][0] == "failed"
        instructions = written[str(tmp_path / "pos.json")]["instructions"]
        assert instructions[0]["instId"] == "BTC-USDT-SWAP"
        assert instructions[0]["action"] == "CLOSE_MARKET"

    verdict = {"veto_reviews": {"SOL-USDT-SWAP": {"verdict": "APPROVE"}}}
    cache, _, health = _run(_sample_v3_packages(), strategy, lambda **kw: (json.dumps(verdict), "", {}, 0))
    assert cache["SOL-USDT-SWAP"]["decision"]["action"] == "BUY_LONG"
    assert health[-1][0] == "ok"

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


def test_legacy_cio_without_flag_retains_model_and_never_joins_advisors():
    roles = {"cio": {"model_id": "bound-chief", "enabled": True}}
    with patch("astra_backend.llm_manager.execute_llm_request", return_value=("{}", "", {}, 10)) as call:
        _, transcript = execute_council_debate(
            lambda: {"roles": roles}, lambda seat: {"model": seat.get("model_id")},
            MagicMock(side_effect=AssertionError("CIO cannot also advise")), MagicMock(),
            "CANDIDATES", "SYS", timeout=60, v3_veto_mode=True,
        )
    assert call.call_count == 1
    assert call.call_args.kwargs["model"] == "bound-chief"
    assert transcript["advisors"] == {}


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

    for weight in (0, "NaN", "invalid"):
        ok, *_ = entry_guards.apply_phase2b_entry_risk_controls_impl(
            ai_decision={"strategy_mode": "candidate_portfolio_v3", "schema_version": "candidate_portfolio_v3",
                         "risk_weight_r": weight}, **common_guard_kw,
        )
        assert not ok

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


def test_v3_reserved_capacity_and_order_limits():
    pkgs = _sample_v3_packages()
    bundle = build_opportunity_bundle(pkgs)
    sol = pkgs[1]["instId"]
    btc = pkgs[0]["instId"]
    pos = {"instId": btc, "posSide": "net", "pos": 1, "avgPx": 100, "initialStopPx": 95}

    def allocate(*, risk=None, **kw):
        return allocate_portfolio_v3(
            bundle=bundle, packages=pkgs, equity_usdt=10000, risk=risk or {"max_positions": 1},
            instrument_specs={"SOL": {"max_leverage": 2, "ctVal": 1, "lotSz": 0.01, "minSz": 0.01}},
            **kw,
        )

    close = allocate(live_positions=[pos], position_reviews={btc: {"verdict": "CLOSE_THESIS_INVALIDATED"}})
    assert close["position_management"][0]["action"] == "CLOSE_MARKET"
    assert not close["position_management"][0]["invalidation_triggered"]
    assert close["orders"] == []
    assert close["metrics"]["open_risk_r_after"] > 0
    pend = {"instId": btc, "posSide": "net", "side": "buy", "ordId": "test"}
    assert allocate(pending_orders=[pend])["orders"] == []
    assert allocate(risk={"max_direction": 1}, pending_orders=[pend])["orders"] == []
    for flags in ({"reduceOnly": "true"}, {"reduce_only": True}, {"state": "filled"}, {"posSide": "short"}):
        alloc = allocate(pending_orders=[{**pend, **flags}])
        assert alloc["orders"][0]["leverage"] == alloc["decisions"][sol]["leverage"] == 2
    alloc = allocate(playbook_policy={"S4_DONCHIAN_BREAKOUT": {"risk_multiplier": 0.2}},
                     veto_reviews={sol: {"verdict": "REDUCE"}})
    assert alloc["decisions"][sol]["risk_weight_r"] == 0.1
    pkgs[1]["price"] = bundle.candidates[0].invalidation_price
    result = allocate()
    assert result["orders"] == []
    assert any(row["reject_code"] == "invalidation_already_breached" for row in result["funnel"])


@pytest.mark.parametrize("quantity, mark, stop, hit", [
    ("1", "98", "95", False), ("1", "94", "95", True),
    ("-1", "102", "105", False), ("-1", "106", "105", True),
    ("1", None, "102", False), ("-1", None, "98", False),
])
def test_net_positions_use_signed_size_and_live_mark(quantity, mark, stop, hit):
    pos = {"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": quantity,
           "avgPx": "100", "markPx": mark, "trailingStopPx": stop}
    reeval = build_opportunity_bundle([], open_positions=[pos]).reevals[0]
    assert reeval.pos_side == ("short" if quantity.startswith("-") else "long")
    assert reeval.invalidation_triggered is hit


def test_stage5_preserves_btc_guard_and_limits_tradable_universe():
    from astra_backend.brain.portfolio_allocator import build_reversal_bundle

    btc, sol = _sample_v3_packages()
    sol["features_4h"].update(close_4h=145, ret_3d_pct=-3, rsi_4h=39)
    sol["price"] = 145
    btc["features_4h"].update(ret_14d_pct=8, close_4h=96000)
    btc["price"] = 96000
    def scan():
        return build_reversal_bundle([sol], [btc, sol], min_net_rr=1.5, max_gross_rr=4)
    assert [c.inst_id for c in scan().candidates] == [sol["instId"]]
    btc["features_4h"]["ret_14d_pct"] = -8
    assert scan().candidates == []


def test_sandbox_v3_dispatch_reduces_once_cancels_and_reports_rejection():
    from collections import Counter
    from astra_backend.replay.planner import build_management_signals
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter
    from astra_backend.sandbox.replay import dispatch_sandbox_signals

    adapter = SandboxExchangeAdapter()
    iid = "BTC-USDT-SWAP"
    start = 1_700_000_000_000
    adapter.step({"BTC": {"ts_ms": start, "open": 100, "high": 100, "low": 100, "close": 100}})
    adapter.place_order(iid, "buy", 4, order_type="market", initial_sl_px=95)
    adapter.place_order("SOL", "buy", 1, order_type="limit", price=10)
    now = start + 3 * 3600000
    adapter.step({"BTC": {"ts_ms": now, "open": 110, "high": 110, "low": 110, "close": 110}})
    counts = Counter()

    def manage():
        live = {p["base"]: p for p in adapter.positions()}
        plan = allocate_portfolio_v3(
            bundle=OpportunityBundle(as_of_ms=now), packages=[], equity_usdt=10000, risk={},
            live_positions=live, pending_orders=adapter.open_orders(), timestamp_ms=now,
            position_reviews={iid: {"verdict": "REDUCE_PARTIAL", "reduce_pct": 0.15}},
        )
        assert plan["position_management"][0]["reduce_pct"] == 0.25
        signals = build_management_signals(
            plan=plan, packages=[], live=live, timestamp_ms=now, stops={}, prot_legs=[],
            counts=Counter(), mgmt_actions={}, risk_values={},
        )
        dispatch_sandbox_signals(adapter, signals, counts)

    manage()
    assert not adapter.open_orders()
    assert adapter.positions()[0]["amount"] == 3
    manage()
    assert adapter.positions()[0]["amount"] == 3
    dispatch_sandbox_signals(adapter, [{
        "symbol": iid, "action": "BUY_LONG", "order_type": "post_only", "price": 111, "contracts": 1,
    }], counts)
    assert counts == {"REDUCE_PARTIAL": 1, "CANCEL_ORDER": 1, "ENTRY_REJECTED": 1}


def test_v3_deterministic_post_close_replay_and_shadow(monkeypatch, tmp_path):
    from collections import Counter
    from astra_backend.replay.planner import evaluate_post_close_reeval
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter
    from astra_backend.shadow_evaluation import _evaluate_shadow_decisions

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    adapter = SandboxExchangeAdapter()
    packages = _sample_v3_packages()
    watch = [{"instId": packages[1]["instId"]}]
    version = {"mode": "candidate_portfolio_v3", "veto_mode": "deterministic"}
    no_model = MagicMock(side_effect=AssertionError("deterministic review must not request a model"))
    common = dict(adapter=adapter, version=version, risk={"risk_ratio": 0.01}, owned={}, specs={}, cadence_ms=3600000)
    replay = evaluate_post_close_reeval(
        **common, timestamp=1700000000000, closed_watches=watch, is_v2=False, is_v3=True,
        mode=version["mode"], entry_policy="original", prompt="", eff_risk_ratio=0.01,
        effective_risk_values={}, decisions=Counter(), build_packages_fn=lambda *args: packages, decide=no_model,
    )
    _, _, reevaluate = _evaluate_shadow_decisions(
        **common, packages=packages, live={}, risk_ratio=0.01, now_ms=1700000000000, account="test",
        venue="okx", action_counts={}, usage_tracker={}, max_total_tokens=1000, max_cost_usd=1,
        llm_call_fn=no_model, warehouse=MarketReplayWarehouse(tmp_path / "sandbox.db"),
    )
    shadow = reevaluate(watch)
    assert len(shadow) == len(replay) == 1
    assert shadow[0]["contracts"] == replay[0]["contracts"]
    assert shadow[0]["symbol"] == replay[0]["symbol"] == watch[0]["instId"]
    no_model.assert_not_called()


def test_v3_replay_funding_matches_live_units_without_fallback():
    from datetime import date
    from decimal import Decimal
    from astra_backend.replay.legacy_allocation import build_bar_packages
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    iid = "BTC-USDT-SWAP"
    adapter = SandboxExchangeAdapter()

    def context():
        pkg = build_bar_packages(
            adapter=adapter, timestamp=0, as_of=900000, start_day=date(1970, 1, 1),
            minutes={iid: [[0, 100, 101, 99, 100, 10]]}, four_hours={iid: ([], [])},
            oi_data={}, is_v2=False, is_v3=True,
        )
        _, user = veto.build_v3_veto_prompts([{"inst_id": iid}], [], pkg, {}, None, "t")
        return json.loads(user)["market"][iid]

    assert "funding_pct" not in context()
    adapter.set_funding_rate(iid, 0.0001)
    assert Decimal(context()["funding_pct"]) == Decimal("0.01")
    adapter.set_funding_rate(iid, 0)
    assert Decimal(context()["funding_pct"]) == 0


def test_v3_audit_preserves_partial_reduction_and_zero_equity():
    from astra_backend.parity_audit import _replay_v3_expected_intents

    btc, sol = _sample_v3_packages()
    snapshot = {
        "packages": [btc, sol], "equity": 0, "usdt_available": 5000,
        "risk": {"max_correlated_r": 3},
        "positions": {"BTC": {"instId": btc["instId"], "pos": 1, "posSide": "net", "avgPx": 90000}},
    }
    plan = {
        "decisions": {sol["instId"]: {"veto_verdict": "APPROVE"}},
        "position_management": [{"instId": btc["instId"], "action": "REDUCE_PARTIAL", "reduce_pct": 0.25}],
    }
    def audit():
        return _replay_v3_expected_intents(plan, snapshot, "candidate_portfolio_v3")
    expected = audit()
    assert set(expected) == {"manage:BTC-USDT-SWAP"}
    assert expected["manage:BTC-USDT-SWAP"]["action"] == "REDUCE_PARTIAL"
    snapshot["equity"] = 5000
    assert "entry:SOL-USDT-SWAP" in audit()
    plan["veto_reviews"] = {}
    assert "entry:SOL-USDT-SWAP" not in audit()


def test_v3_council_post_close_does_not_switch_to_solo(monkeypatch, tmp_path):
    from scripts.brain.stage5_reeval import run_stage5_reversal_reeval

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    btc, sol = _sample_v3_packages()
    solo = MagicMock(side_effect=AssertionError("unexpected single model call"))
    with patch("astra_backend.council_manager.execute_council_debate", return_value=({}, {})) as council:
        out = run_stage5_reversal_reeval(
            watched_items=[{"instId": sol["instId"]}], all_factors=[btc, sol], usdt_available=10000,
            strategy={"mode": "candidate_portfolio_v3", "veto_mode": "council_veto"}, llm_request_fn=solo,
        )
    assert out == {}
    council.assert_called_once()
    assert council.call_args.kwargs["v3_veto_mode"] is True
    assert json.loads(council.call_args.args[0])["btc_14d_pct"] == 3
    solo.assert_not_called()


def test_partial_reduction_cannot_force_full_exit_below_minimum():
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    adapter = SandboxExchangeAdapter(instrument_specs={"SOL": {"lotSz": 1, "minSz": 2}})
    adapter.step({"SOL": {"ts_ms": 1700000000000, "open": 100, "high": 100, "low": 100, "close": 100}})
    adapter.place_order("SOL", "buy", 3, order_type="market")
    result = adapter.reduce_position("SOL", "long", reduce_pct=0.75)
    assert result["reduced"] is False
    assert adapter.positions()[0]["amount"] == 3


def test_replay_s4_post_only_uses_passive_tick_without_repricing_existing_limits():
    from astra_backend.replay.planner import price_breakout_maker

    pkg = {"price": 100, "bidPx": "99.98", "askPx": "100.02"}
    specs = {"BTC": {"tickSz": "0.1"}}
    order = {"playbook": "S4_DONCHIAN_BREAKOUT", "symbol": "BTCUSDT", "price": 100,
             "order_type": "post_only", "action": "BUY_LONG", "stop_loss_price": 95}
    assert price_breakout_maker(order, pkg, specs)["price"] == "99.9"
    short = {**order, "action": "SELL_SHORT", "stop_loss_price": 105}
    assert price_breakout_maker(short, pkg, specs)["price"] == "100.1"
    assert price_breakout_maker(order, {}, specs) is order
    for fields in ({"price": 99}, {"order_type": "market"}, {"stop_loss_price": "99.95"},
                   {"playbook": "S5_TREND_PULLBACK"}):
        existing = {**order, **fields}
        assert price_breakout_maker(existing, pkg, specs) is existing
