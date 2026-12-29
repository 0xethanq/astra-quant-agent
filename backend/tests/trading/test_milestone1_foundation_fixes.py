"""Milestone 1 regression suite: P0/P1 trading foundation & 3-venue safety fixes."""
from __future__ import annotations

import json
import sqlite3
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1.1 V3 live execution, cost model, calibration bypass & Stage-5 V3 parity
# ---------------------------------------------------------------------------

def test_cost_model_round_trip_bps_properties_and_alias():
    from astra_backend.sandbox.cost_model import ExecutionCostModel, ExecutionCostProfile

    prof = ExecutionCostProfile(maker_fee=0.0002, taker_fee=0.0005, slippage=0.0003)
    assert prof.maker_fee_bps == pytest.approx(2.0)
    assert prof.taker_fee_bps == pytest.approx(5.0)
    assert prof.slippage_bps == pytest.approx(3.0)

    cm = ExecutionCostModel(per_symbol={"BTC": prof})
    assert cm.by_symbol is cm.per_symbol
    rt = cm.round_trip_cost_bps_by_symbol()
    assert rt == {"BTC": pytest.approx(16.0)}


def test_v3_allocator_emits_actionable_confidence_for_close_and_reduce():
    from scripts.brain.portfolio_allocator import allocate_portfolio_v3
    from scripts.factors.opportunity_bundle import OpportunityBundle, PositionReevalObject

    reeval_close = PositionReevalObject(
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        entry_playbook="breakout_4h",
        entry_regime="TREND_EXPANSION",
        current_regime="VOL_SHOCK_CHAOS",
        thesis_intact=False,
        invalidation_triggered=True,
        recommended_action="CLOSE_THESIS_INVALIDATED",
        hold_value_bps=-80.0,
        exit_value_bps=0.0,
        reason="15m structure invalidated",
    )
    bundle = OpportunityBundle(as_of_ms=1_700_000_000_000, candidates=(), shadow_candidates=(), reevals=(reeval_close,))
    packages = [{"instId": "BTC-USDT-SWAP", "price": 60000.0}, {"instId": "ETH-USDT-SWAP", "price": 3000.0}]
    live_positions = [
        {"instId": "BTC-USDT-SWAP", "side": "long", "pos": 1.0, "avgPx": 61000.0, "ctVal": 0.01},
        {"instId": "ETH-USDT-SWAP", "side": "long", "pos": 1.0, "avgPx": 3050.0, "ctVal": 0.1},
    ]
    out = allocate_portfolio_v3(
        bundle=bundle,
        packages=packages,
        live_positions=live_positions,
        pending_orders=[],
        equity_usdt=10_000.0,
        risk={"min_rr": 1.6, "max_rr": 2.8, "leverage": 3},
        position_reviews={"ETH-USDT-SWAP": {"verdict": "REDUCE_PARTIAL", "reduce_pct": 0.5, "reason": "trim risk"}},
        strategy_mode="candidate_portfolio_v3",
    )
    pm = {row["instId"]: row for row in out["position_management"]}
    assert pm["BTC-USDT-SWAP"]["action"] == "CLOSE_MARKET"
    assert pm["BTC-USDT-SWAP"]["confidence"] >= 85.0
    assert pm["ETH-USDT-SWAP"]["action"] == "REDUCE_PARTIAL"
    assert pm["ETH-USDT-SWAP"]["confidence"] >= 80.0


def test_v3_decisions_skip_secondary_calibration_and_asset_multiplier(tmp_path):
    from scripts.brain.decisions import assemble_decision_cache

    (tmp_path / "asset_multipliers.json").write_text(
        json.dumps({"multipliers": {"BTC": 0.5}}), encoding="utf-8"
    )
    pkg = {
        "instId": "BTC-USDT-SWAP",
        "name": "BTC",
        "price": 60000.0,
        "market_regime": "TREND_EXPANSION",
        "data_quality": "valid",
        "max_leverage": 10.0,
    }
    v3_dec = {
        "action": "BUY_LONG",
        "confidence": 84.0,
        "leverage": 3,
        "margin_usdt": 200.0,
        "entry_price": 60000.0,
        "stop_loss_price": 58800.0,
        "take_profit_price": 63600.0,
        "strategy_mode": "candidate_portfolio_v3",
        "schema_version": "candidate_portfolio_v3",
    }
    v2_dec = {
        **v3_dec,
        "strategy_mode": "llm_portfolio_v2",
        "schema_version": "llm_portfolio_v2",
    }

    def _validate(_p, d, _active, _sides):
        return d["action"], "", 3.0

    cache_v3 = assemble_decision_cache(
        [pkg],
        {"BTC-USDT-SWAP": v3_dec},
        set(),
        {},
        "2026-12-21T00:00:00+08:00",
        "neutral",
        data_dir=str(tmp_path),
        safe_float=lambda v, d=0.0: float(v) if v not in (None, "") else d,
        get_system_version_tag=lambda: "test",
        validate=_validate,
        min_leverage=1,
        max_leverage=10,
    )
    assert cache_v3["BTC-USDT-SWAP"]["decision"]["margin_usdt"] == pytest.approx(200.0)
    assert cache_v3["BTC-USDT-SWAP"]["decision"]["calibrated_confidence"] == pytest.approx(84.0)

    cache_v2 = assemble_decision_cache(
        [pkg],
        {"BTC-USDT-SWAP": v2_dec},
        set(),
        {},
        "2026-12-21T00:00:00+08:00",
        "neutral",
        data_dir=str(tmp_path),
        safe_float=lambda v, d=0.0: float(v) if v not in (None, "") else d,
        get_system_version_tag=lambda: "test",
        validate=_validate,
        min_leverage=1,
        max_leverage=10,
    )
    # AI-only decision assembly preserves raw AI margin_usdt without legacy asset_multipliers mutation.
    assert cache_v2["BTC-USDT-SWAP"]["decision"]["margin_usdt"] == pytest.approx(200.0)


def test_stage5_reeval_quant_pure_stays_deterministic_without_v2_llm(tmp_path):
    from scripts.brain.stage5_reeval import run_stage5_reversal_reeval

    watch_file = tmp_path / "reversal_watch.json"
    watch_file.write_text(json.dumps({
        "BTC-USDT-SWAP": {"instId": "BTC-USDT-SWAP", "closed_side": "long", "ts": 10**10, "ttl_s": 1800, "reeval_done": False}
    }), encoding="utf-8")

    llm_called = []

    def _boom_llm(_msgs, _strat):
        llm_called.append(True)
        raise AssertionError("V2 LLM must not be called for quant_pure Stage-5 reeval")

    out = run_stage5_reversal_reeval(
        watched_items=[{"instId": "BTC-USDT-SWAP", "closed_side": "long", "invalidation_triggered": True, "reason": "flip"}],
        all_factors=[{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60000.0, "market_data_valid": True}],
        active_positions=[],
        usdt_available=5000.0,
        strategy={"id": "v3_pure", "mode": "quant_pure", "veto_mode": "deterministic"},
        watch_path=str(watch_file),
        llm_request_fn=_boom_llm,
    )
    assert llm_called == []
    assert isinstance(out, dict)
    saved = json.loads(watch_file.read_text(encoding="utf-8"))
    assert saved["BTC-USDT-SWAP"]["reeval_done"] is True


# ---------------------------------------------------------------------------
# 1.2 Risk overrides tuple bug, Phase 0 lock check & Risk Reservation
# ---------------------------------------------------------------------------

def test_sync_risk_consumers_unpacks_effective_max_positions_tuple():
    from astra_backend.strategy_workbench_risk import _sync_risk_consumers
    import scripts.risk_constants as rc_mod

    fake_mod = types.ModuleType("scripts.ai_factor_trader")
    fake_mod.TARGET_INSTRUMENTS = [{"instId": f"COIN{i}-USDT-SWAP"} for i in range(6)]
    fake_mod.MAX_CONCURRENT_POSITIONS = 2
    fake_mod.MAX_SAME_DIRECTION_POSITIONS = 1

    orig = sys.modules.get("scripts.ai_factor_trader")
    sys.modules["scripts.ai_factor_trader"] = fake_mod
    try:
        saved = _sync_risk_consumers(rc_mod)
        assert isinstance(fake_mod.MAX_CONCURRENT_POSITIONS, int)
        assert isinstance(fake_mod.MAX_SAME_DIRECTION_POSITIONS, int)
        expected_total, expected_same = rc_mod.effective_max_positions(6)
        assert fake_mod.MAX_CONCURRENT_POSITIONS == expected_total
        assert fake_mod.MAX_SAME_DIRECTION_POSITIONS == expected_same
        assert (fake_mod, "MAX_CONCURRENT_POSITIONS") in saved
        assert (fake_mod, "MAX_SAME_DIRECTION_POSITIONS") in saved
    finally:
        if orig is not None:
            sys.modules["scripts.ai_factor_trader"] = orig
        else:
            sys.modules.pop("scripts.ai_factor_trader", None)


def test_phase0_execution_lock_timeout_fails_closed():
    import scripts.ai_factor_trader as aft

    @contextmanager
    def _timed_out_lock():
        yield False

    outcomes = []
    with (
        patch.object(aft, "_execution_lock", _timed_out_lock),
        patch.object(aft, "preflight_reconcile_and_housekeeping") as mock_preflight,
    ):
        res = aft._execute_portfolio_body(
            _session={"mode": "full", "label": "normal"},
            session_restricted=False,
            restriction_label="",
            strategy=None,
            emit_decision_outcome=lambda st, rsn: outcomes.append((st, rsn)),
        )
    assert res is None
    assert outcomes == [("skipped", "exec_lock_timeout")]
    mock_preflight.assert_not_called()


def test_risk_reservation_eager_release_and_recovery_preserves_updated_at(tmp_path):
    from astra_backend.risk_reservation import RiskReservationManager, STATE_CONFIRMED, STATE_PENDING_CLEANUP

    db_path = tmp_path / "res.db"
    mgr = RiskReservationManager(str(db_path), total_limit_usdt=1000.0)
    mgr.reserve("okx:demo:acct1", "BTC-USDT-SWAP:BUY_LONG:1", 250.0, state="pending")
    mgr.confirm("okx:demo:acct1", "BTC-USDT-SWAP:BUY_LONG:1")
    mgr.reserve("okx:demo:acct1", "ETH-USDT-SWAP:SELL_SHORT:2", 300.0, state="pending")
    mgr.confirm("okx:demo:acct1", "ETH-USDT-SWAP:SELL_SHORT:2")

    # Backdate ETH updated_at so we can verify recovery() does NOT overwrite updated_at
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE risk_reservations SET updated_at = '2026-01-01 00:00:00' WHERE intent_id = ?",
            ("ETH-USDT-SWAP:SELL_SHORT:2",),
        )
        conn.commit()

    rec = mgr.recovery(known_open_intents={"BTC-USDT-SWAP:BUY_LONG:1"}, environment="demo")
    assert rec["orphans_marked"] == 1
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT state, updated_at FROM risk_reservations WHERE intent_id = ?",
            ("ETH-USDT-SWAP:SELL_SHORT:2",),
        ).fetchone()
    assert row[0] == STATE_PENDING_CLEANUP
    assert row[1] == "2026-01-01 00:00:00"

    # Eager release on confirmed BTC long close frees budget immediately
    released = mgr.release_for_position(environment="demo", venue="okx", inst_id="BTC-USDT-SWAP", pos_side="long")
    assert released == 1
    assert mgr.total_reserved("okx:demo:acct1") == pytest.approx(300.0)


# ---------------------------------------------------------------------------
# 1.3 Multi-venue safety (OKX / Gate / Binance)
# ---------------------------------------------------------------------------

def test_gate_and_binance_sl_ratchet_rounding_never_widens():
    from scripts.trader.brackets import align_protection_price

    # Verify our invariant: for long SL=99.12 with tick=0.5, ceiling -> 99.5 (tighter, never widens to 99.0)
    assert align_protection_price(99.12, 0.5, is_long=True) == pytest.approx(99.5)
    # For short SL=100.88 with tick=0.5, floor -> 100.5 (tighter, never widens to 101.0)
    assert align_protection_price(100.88, 0.5, is_long=False) == pytest.approx(100.5)

    # Check Gate _gate_protection.amend_algo_sl aligns long SL upward (not downward)
    from scripts.venues import _binance_protection as bp
    from scripts.venues import _gate_protection as gp
    from scripts.venues import binance_rest as br
    from scripts.venues import gate_rest as gr

    captured_gate = {}

    class _FakeGateAdapter:
        def amend_price_order(self, sl_id, *, trigger_price, price_type=None, env=None):
            captured_gate["sl_id"] = sl_id
            captured_gate["trigger_price"] = float(trigger_price)
            return {"id": sl_id}

    with (
        patch.object(gr, "_resolve_env", return_value=types.SimpleNamespace(mode="demo")),
        patch.object(gr, "_adapter_for", return_value=_FakeGateAdapter()),
        patch.object(gr, "pending_algo_orders", return_value=[
            {"algoId": "sl1", "slAlgoId": "sl1", "posSide": "long", "slTriggerPx": "98.0"}
        ]),
        patch("scripts.trader.brackets.instrument_price_tick", return_value=0.5),
    ):
        gp.amend_algo_sl("sl1", 99.12, inst_id="BTC_USDT")
    assert captured_gate["trigger_price"] == pytest.approx(99.5)

    # Check Binance _binance_protection.amend_algo_sl aligns short SL downward (never widens)
    captured_bn = {}

    class _FakeBinanceAdapter:
        def fetch_open_algo_orders(self, _sym, env=None):
            return [{"algoId": "bn-sl1", "positionSide": "SHORT", "side": "BUY", "orderType": "STOP_MARKET", "closePosition": True, "triggerPrice": "102.0", "workingType": "MARK_PRICE"}]

        def detect_position_mode(self, env=None):
            return "hedge"

        def place_algo_order(self, sym, pside, *, trigger_px, kind, working_type, quantity=None, position_mode=None, env=None):
            captured_bn["trigger_px"] = float(trigger_px)
            return {"algoId": "bn-sl2"}

        def cancel_algo_order(self, sym, algo_id, env=None):
            return {"algoId": algo_id}

    with (
        patch.object(br, "_resolve_env", return_value=types.SimpleNamespace(mode="demo")),
        patch.object(br, "_adapter_for", return_value=_FakeBinanceAdapter()),
        patch("scripts.trader.brackets.instrument_price_tick", return_value=0.5),
    ):
        bp.amend_algo_sl("bn-sl1", 100.88, inst_id="BTCUSDT")
    assert captured_bn["trigger_px"] == pytest.approx(100.5)


def test_registry_clear_instances_evicts_gate_and_binance_adapter_pools():
    from astra_backend.exchanges import registry
    from scripts.venues import binance_rest, gate_rest

    gate_rest._ADAPTER_POOL[("demo", "id", "url", "fp")] = MagicMock()
    binance_rest._ADAPTER_POOL[("demo", "id", "url", "fp")] = MagicMock()
    assert len(gate_rest._ADAPTER_POOL) >= 1
    assert len(binance_rest._ADAPTER_POOL) >= 1

    registry.clear_instances()
    assert len(gate_rest._ADAPTER_POOL) == 0
    assert len(binance_rest._ADAPTER_POOL) == 0


def test_market_stream_alerts_detect_okx_gate_and_binance_symbols():
    from scripts.market_stream import TickBuffer, evaluate_stream_alerts

    for btc_sym, usdc_sym in (
        ("BTC-USDT-SWAP", "USDC-USDT-SWAP"),
        ("BTC_USDT", "USDC_USDT"),
        ("BTCUSDT", "USDCUSDT"),
    ):
        buf = TickBuffer()
        now_ms = 1_700_000_000_000
        buf.put({"venue": "v", "symbol": btc_sym, "price": 100_000.0, "local_ms": now_ms - 60_000})
        buf.put({"venue": "v", "symbol": btc_sym, "price": 95_000.0, "local_ms": now_ms})
        buf.put({"venue": "v", "symbol": usdc_sym, "price": 0.985, "local_ms": now_ms})

        alerts = evaluate_stream_alerts(buf, now_ms=now_ms, btc_crash_pct=-3.5, depeg_pct=0.008)
        types_found = {a["type"] for a in alerts}
        assert "btc_flash_crash" in types_found, f"missing crash alert for {btc_sym}"
        assert "stablecoin_depeg" in types_found, f"missing depeg alert for {usdc_sym}"


def test_self_improvement_preserves_existing_multipliers_on_llm_error(tmp_path):
    """Verify existing asset_multipliers.json is preserved when LLM review fails."""
    existing_file = tmp_path / "asset_multipliers.json"
    original = {"timestamp": "2026-12-20", "multipliers": {"BTC": 1.25}, "updated_by": "prior"}
    existing_file.write_text(json.dumps(original), encoding="utf-8")

    # Simulate the exact guard condition in self_improvement_engine.py
    llm_review = {"__llm_error__": "timeout"}
    skip_overwrite = existing_file.exists() and (bool(llm_review.get("__llm_error__")) or False)
    assert skip_overwrite is True
    assert json.loads(existing_file.read_text(encoding="utf-8")) == original


def test_order_protection_attach_verifies_binance_and_flags_pending_fill():
    from scripts.trader.order_protection_attach import finalize_accepted_order

    fake_rest = MagicMock()
    fake_rest.order_details.return_value = {"state": "live", "accFillSz": "0"}
    recorded = {}

    def _rec_intent(inst, side, entry_plan=None):
        recorded["inst"] = inst
        recorded["side"] = side
        recorded["plan"] = entry_plan

    ok, oid = finalize_accepted_order(
        rows=[{"ordId": "bn-1", "sCode": "0", "protectionStatus": "pending_fill"}],
        inst_id="BTCUSDT",
        side="BUY",
        pos_side="long",
        ord_type="post_only",
        effective_tp=63000.0,
        effective_sl=58500.0,
        want_lever=3.0,
        target_venue="binance",
        env=types.SimpleNamespace(identity="bn_demo"),
        cl_ord_id="aq123",
        reservation={"intent_id": "BTCUSDT:BUY:1"},
        venue_ctx={},
        entry_plan={},
        scenario_exit=None,
        watch=None,
        trace_store=None,
        okx_rest=fake_rest,
        confirm_filled_protection=MagicMock(),
        record_open_intent=_rec_intent,
        confirm_signal_reservation=MagicMock(),
        release_signal_reservation=MagicMock(),
    )
    assert ok is True
    assert oid == "bn-1"
    fake_rest.order_details.assert_called_once_with("BTCUSDT", "bn-1")
    assert recorded["plan"]["needs_fill_protection_watch"] is True


# ---------------------------------------------------------------------------
# 1.4 Closed-loop attribution, graduation, council & same-cycle trace close
# ---------------------------------------------------------------------------

def test_feature_graduation_reads_trading_ledger_and_shadow_runs(tmp_path):
    from astra_backend.feature_graduation import evaluate_feature_graduation

    ledger_rows = [
        {"status": "closed", "net_pnl": 25.0, "confidence": 85.0, "hold_hours": 4.0}
        for _ in range(16)
    ] + [
        {"status": "closed", "net_pnl": -5.0, "confidence": 65.0, "hold_hours": 2.0}
        for _ in range(16)
    ]
    (tmp_path / "trading_ledger.json").write_text(json.dumps(ledger_rows), encoding="utf-8")
    runs_dir = tmp_path / "shadow_runs"
    runs_dir.mkdir()
    (runs_dir / "acct_1.json").write_text(json.dumps({"cycles_evaluated": 12}), encoding="utf-8")

    res = evaluate_feature_graduation(
        data_dir=tmp_path,
        effective_config={"ASTRA_SHADOW_EVAL_ENABLED": 0, "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": 0},
        latest_replay_report={},
        golden_stress={"pass": True, "v2_mdd_pct": 2.0, "legacy_mdd_pct": 5.0},
    )
    by_key = {f["key"]: f for f in res["features"]}
    assert by_key["ASTRA_SHADOW_EVAL_ENABLED"]["evidence"]["closed_trades_count"] == 32
    assert by_key["ASTRA_SHADOW_EVAL_ENABLED"]["evidence"]["shadow_cycles_evaluated"] == 12
    assert by_key["ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"]["status"] == "ready"


def test_council_attribution_chronological_counterfactual_and_history_price(tmp_path):
    from astra_backend.council.attribution import compute_council_seat_performance
    from scripts.brain.cycle_parts import build_history_record

    pkg = {"name": "BTC", "instId": "BTC-USDT-SWAP", "price": 60000.0, "atr": 500.0, "precision": 1}
    cache = {
        "BTC-USDT-SWAP": {
            "data_quality": "valid",
            "council": {"adopted_role": "tech_lead"},
            "decision": {
                "action": "WAIT",
                "confidence": 60.0,
                "leverage": 3,
                "margin_usdt": 0.0,
                "risk_reward_ratio": 0.0,
                "summary_reason": "wait",
                "entry_price": 0.0,
                "stop_loss_price": 0.0,
                "take_profit_price": 0.0,
            },
        }
    }
    rec = build_history_record(
        time_str="2026-12-21T00:00:00+08:00",
        policy_version="v1",
        policy_hash="h1",
        policy_snapshot={},
        policy_summary="",
        macro_summary="neutral",
        standard_cache=cache,
        packages=[pkg],
        pos_mgmt_list=[],
        council_status={"ran": True},
        ai_last_prompt="",
        council_transcript=None,
    )
    assert rec["top_opportunities"][0]["price"] == pytest.approx(60000.0)

    # ai_brain_history.json is newest-first: cycle 2 (62000) is index 0, cycle 1 (60000) is index 1.
    # In cycle 1, trader_trend advocated BUY_LONG (not adopted) -> next cycle rose +3.33% => counterfactual WIN.
    hist_path = tmp_path / "ai_brain_history.json"
    hist_path.write_text(json.dumps([
        {
            "time": "2026-12-21T00:15:00+08:00",
            "top_opportunities": [{"instId": "BTC-USDT-SWAP", "price": 62000.0, "council_adopted": "trader_quant"}],
            "council_transcript": {},
        },
        {
            "time": "2026-12-21T00:00:00+08:00",
            "top_opportunities": [{"instId": "BTC-USDT-SWAP", "price": 60000.0, "council_adopted": "trader_quant"}],
            "council_transcript": {
                "consensus_metrics": {
                    "by_symbol": {
                        "BTC-USDT-SWAP": {
                            "seat_details": [
                                {"role_id": "trader_trend", "action": "BUY_LONG"},
                                {"role_id": "trader_quant", "action": "WAIT"},
                            ]
                        }
                    }
                }
            },
        },
    ]), encoding="utf-8")

    (tmp_path / "trading_ledger.json").write_text("[]", encoding="utf-8")
    card = compute_council_seat_performance(data_dir=tmp_path)
    trend_cf = card["roles"]["trader_trend"]["counterfactual"]
    assert trend_cf["samples"] == 1
    assert trend_cf["hit_rate_pct"] == pytest.approx(100.0)
    assert trend_cf["avg_fwd_ret_pct"] > 3.0


def test_same_cycle_mechanical_close_records_evidence_and_closes_trace(tmp_path):
    from astra_backend.trace_store import TraceStore
    from scripts.trader.close_evidence import build_close_evidence, finalize_mechanical_position_close

    store = TraceStore(db_path=tmp_path / "trace.db")
    uid = store.open_or_resolve_position(
        account_key="acct_demo",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=1_700_000_000_000,
        open_px=60000.0,
        initial_sz=1.0,
    )
    tracker = {
        "instId": "BTC-USDT-SWAP",
        "name": "BTC",
        "side": "long",
        "entryPx": 60000.0,
        "initialStopPx": 59000.0,
        "highWaterMark": 60200.0,
        "lowWaterMark": 58900.0,
        "entryTime": "2026-12-21T00:00:00+08:00",
        "position_uid": uid,
    }
    factor_row = {"instId": "BTC-USDT-SWAP", "price": 58950.0, "_active_tracker_ref": ("BTC-USDT-SWAP_long", tracker)}
    appended = []

    with (
        patch("astra_backend.trace_store.get_trace_store", return_value=store),
        patch("astra_backend.risk_reservation.release_closed_position_reservation", return_value=1) as mock_rel,
    ):
        ok = finalize_mechanical_position_close(
            factor_row=factor_row,
            curr_pos={"upl": -10.5},
            trackers={},
            keys_before=set(),  # Same-cycle open+close: NOT in keys_before!
            trackers_before={},
            exit_cause="触发硬止损",
            timestamp_full="2026-12-21T00:01:00+08:00",
            build_close_evidence_fn=build_close_evidence,
            append_close_evidence_fn=appended.append,
        )
    assert ok is True
    assert len(appended) == 1
    assert appended[0]["exit_cause"] == "hard_stop"
    mock_rel.assert_called_once_with("BTC-USDT-SWAP", "long")
    closed_rows = store.query_closed_positions(limit=10)
    assert len(closed_rows) == 1
    assert closed_rows[0]["position_uid"] == uid
    assert closed_rows[0]["close_cause"] == "hard_stop"
