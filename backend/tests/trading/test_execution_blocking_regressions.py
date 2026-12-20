"""Regression tests for trade execution blocking P0/P1 fixes."""
from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from astra_backend.council.debate_seats import _execute_v3_veto_council_debate
from astra_backend.exchanges._binance_trading_mixin import BinanceAPIError, _BinanceTradingMixin
from astra_backend.exchanges._gate_trading_mixin import _GateTradingMixin
from astra_backend.execution.cooldowns import is_direction_in_streak_cooldown
from astra_backend.risk_reservation import STATE_CONFIRMED, STATE_PENDING
from astra_gateway.scheduler import GatewayScheduler, JobSpec
from astra_gateway.store import GatewayStore
from scripts.brain.entry_watches import reconcile_entry_watches
from scripts.brain.package_cache import build_package_from_cached_sources_impl
from scripts.event_sentinel import run_event_sentinel
from scripts.trader.circuit_guard import _resolve_circuit_equity_usdt
from scripts.trader.cloud_protection import confirm_filled_entry_protection
from scripts.trader.cycle_orchestrator import execution_lock
from scripts.trader.cycle_stages import (
    fetch_positions_and_reconcile,
    preflight_reconcile_and_housekeeping,
    refresh_cycle_account_state,
)
from scripts.trader.entry_guards import apply_phase2b_entry_risk_controls_impl
from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders
from scripts.trader.order_protection_attach import finalize_accepted_order
from scripts.trader.order_validation import (
    _extract_confirmed_lever,
    resolve_execution_brackets,
    validate_pre_submission_gates,
)
from scripts.trader.sizing import resolve_account_equity_usdt
from scripts.trader.trigger_scanner import scan_factor_triggers
from scripts.venues import gate_rest


def _dummy_env(mode: str = "demo", simulated: bool = True, identity: str = "acct-1"):
    return SimpleNamespace(mode=mode, simulated=simulated, identity=identity, configured=True)


def test_p0_1_pullback_limit_not_charged_as_market_ioc_and_edge_only_for_range():
    released = []
    # R:R = 1.5, reward_pct = 0.003 (30 bps), risk_pct = 0.002 (20 bps):
    # Under pullback_limit (2+5 bps = 7 bps), edge = 30/7 = 4.28, net_rr = 23/27 = 0.85 -> adjust to reward_pct = 0.0042 (42 bps), risk_pct = 0.0024 (24 bps):
    # Under market_ioc (10+2 = 12 bps): net_rr = (42-12)/(24+12) = 30/36 = 0.83 < 1.2 (FAIL)
    # Under pullback_limit (2+5 = 7 bps): net_rr = (42-7)/(24+7) = 35/31 = 1.13; use reward=0.006, risk=0.003 (2R):
    # market_ioc cost=12bps -> net_rr=48/42=1.14 (<1.2 FAIL); pullback_limit cost=7bps -> net_rr=53/37=1.43 (>=1.2 PASS)
    # Also reward=0.0036 vs cost=7bps -> edge < 4.0 wouldn't block non-range if net_rr >= 1.2
    with patch("scripts.order_risk.validate_quote_geometry_and_rr", return_value=(True, "", 2.0)):
        ok, res = validate_pre_submission_gates(
            inst_id="BTC-USDT-SWAP",
            side="buy",
            pos_side="long",
            size=1.0,
            effective_px=100.0,
            effective_tp=100.6,
            effective_sl=99.7,
            ord_type="limit",
            entry_px=100.0,
            anchor_last=100.1,
            exec_tick_used=True,
            exec_bid=100.05,
            exec_ask=100.10,
            exec_spread_pct=0.0,
            cross_pct=0.005,
            far_pct=0.5,
            venue_ctx={},
            ctx={"confidence_tier": "mid"},
            env=_dummy_env(),
            is_v2_range=False,
            range_setup=None,
            stop_cooldown_file=None,
            max_leverage=20.0,
            okx_rest=MagicMock(),
            quantize_size=lambda raw, step: float(int(raw / step) * step) if raw > 0 else 0.0,
            reservation="res-1",
            release_signal_reservation=lambda r, w: released.append((r, w)),
            gate_checker=lambda _a: (True, ""),
        )
    assert ok is True, res
    assert released == []


def test_p0_2_one_lot_order_survives_four_decimal_margin_rounding():
    with patch("scripts.order_risk.validate_quote_geometry_and_rr", return_value=(True, "", 2.0)):
        # okx_want = (0.996 * 1) / (1 * 1) = 0.996 -> within 0.5% tolerance preserves 1 lot
        ok, res = validate_pre_submission_gates(
            inst_id="BTC-USDT-SWAP",
            side="buy",
            pos_side="long",
            size=1.0,
            effective_px=100.0,
            effective_tp=105.0,
            effective_sl=97.0,
            ord_type="limit",
            entry_px=100.0,
            anchor_last=100.1,
            exec_tick_used=True,
            exec_bid=100.05,
            exec_ask=100.10,
            exec_spread_pct=0.0,
            cross_pct=0.005,
            far_pct=0.5,
            venue_ctx={"margin_usdt": 99.6, "ct_val": 1.0, "min_sz": 1.0, "leverage": 1.0},
            ctx={},
            env=_dummy_env(),
            is_v2_range=False,
            range_setup=None,
            stop_cooldown_file=None,
            max_leverage=20.0,
            okx_rest=MagicMock(),
            quantize_size=lambda raw, step: float(int(raw / step) * step) if raw > 0 else 0.0,
            reservation="res-1",
            release_signal_reservation=lambda *_a: None,
            gate_checker=lambda _a: (True, ""),
        )
    assert ok is True
    assert res["size"] == 1.0


def test_p0_3_post_only_clamps_crossing_bbo_by_one_tick_and_aligns_entry():
    with patch("scripts.trader.order_validation.load_trading_env", return_value={"order_mode": "limit"}):
        ok, res = resolve_execution_brackets(
            inst_id="ETH-USDT-SWAP",
            side="buy",
            pos_side="long",
            price=2500.37,
            tp_px=2600.0,
            sl_px=2450.0,
            anchor_last=2500.1,
            tick_last_raw="2500",
            exec_tick_used=True,
            exec_bid=2500.0,
            exec_ask=2500.1,
            exec_spread_pct=0.00004,
            target_venue="okx",
            env=_dummy_env(simulated=False),
            ctx={"confidence_tier": "low"},
            venue_ctx={"execution_style": "post_only_maker", "tick_size": "0.1", "precision": 1},
            range_plan=None,
            is_v2_range=False,
            initial_tp_plan=None,
            reservation="r1",
            release_signal_reservation=lambda *_a: None,
        )
    assert ok is True, res
    assert res["ord_type"] == "post_only"
    assert res["entry_px"] == 2500.0


def test_p0_4_gate_leverage_zero_string_and_binance_4048():
    assert _extract_confirmed_lever({"leverage": "0", "cross_leverage_limit": "5"}) == 5.0
    assert _extract_confirmed_lever({"lever": "3", "leverage": "0"}) == 3.0

    class _FakeGate(_GateTradingMixin):
        def native_symbol(self, s):
            return s

        def signed_request(self, method, path, params=None, **kw):
            self.last_params = params
            return {"leverage": "0", "cross_leverage_limit": "5"}

    g = _FakeGate()
    out = g.set_leverage("BTC_USDT", 5, margin_mode="cross")
    assert g.last_params == {"leverage": "0", "cross_leverage_limit": "5"}
    assert out["lever"] == "5"

    class _FakeBinance(_BinanceTradingMixin):
        def native_symbol(self, s):
            return s

        def signed_request(self, method, path, params=None, **kw):
            if path == "/fapi/v1/marginType":
                raise BinanceAPIError("-4048", "Margin type cannot be changed if there exists position")
            return {"leverage": 5}

    b = _FakeBinance()
    assert b.set_leverage("BTCUSDT", 5, margin_mode="cross") == {"leverage": 5}


def test_p0_5_submitted_with_empty_rows_attempts_repair():
    rest, close = MagicMock(), MagicMock(return_value=(True, "closed"))
    rest.pending_algo_orders.side_effect = [
        [], [], [], [], [],  # initial confirm retries saw zero live legs
        [],                  # ensure_cloud_position_protection read
        [{"instId": "BTC_USDT", "posSide": "short", "state": "live", "side": "buy",
          "reduceOnly": "true", "sz": "10", "algoId": "sl|tp", "slAlgoId": "sl", "tpAlgoId": "tp",
          "slTriggerPx": "130", "tpTriggerPx": "80"}],
    ]
    with patch("scripts.trader.cloud_protection.time.sleep"):
        status, _ = confirm_filled_entry_protection(
            "BTC_USDT", "short", 10, 80, 130, "submitted", "",
            okx_rest=rest, close_position_confirmed=close,
        )
    assert status == "verified"
    rest.place_algo_oco.assert_called_once()
    close.assert_not_called()


def test_p0_6_dead_ioc_and_gate_poc_unfilled_are_rejected():
    released, recorded, confirmed = [], [], []
    ok, reason = finalize_accepted_order(
        rows=[{"ordId": "oid-1", "state": "canceled", "accFillSz": "0"}],
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        ord_type="ioc",
        target_venue="okx",
        effective_tp=105.0,
        effective_sl=95.0,
        want_lever=3.0,
        watch=None,
        scenario_exit=None,
        entry_plan={},
        venue_ctx={},
        env=_dummy_env(),
        cl_ord_id=None,
        trace_store=None,
        reservation="res-ioc",
        okx_rest=MagicMock(),
        record_open_intent=lambda *a, **k: recorded.append(a),
        confirm_signal_reservation=lambda r: confirmed.append(r),
        release_signal_reservation=lambda r, why: released.append((r, why)),
        confirm_filled_protection=None,
    )
    assert ok is False
    assert reason == "ioc_unfilled_canceled"
    assert recorded == []
    assert confirmed == []
    assert released == [("res-ioc", "ioc_unfilled_canceled")]

    fake_adapter = MagicMock()
    fake_adapter.place_order.return_value = {
        "id": 99, "contract": "BTC_USDT", "size": 1, "left": 1, "status": "finished", "finish_as": "poc",
    }
    with patch("scripts.venues.gate_rest._resolve_env", return_value=_dummy_env()), \
         patch("scripts.venues.gate_rest._adapter_for", return_value=fake_adapter):
        try:
            gate_rest.place_order("BTC_USDT", "buy", 1, ord_type="post_only", px=100.0)
            raise AssertionError("expected GateAPIError for unfilled poc")
        except gate_rest.GateAPIError as exc:
            assert exc.label == "poc_unfilled"


def test_p0_6_cancel_releases_confirmed_reservation_only_on_exact_match():
    released = []

    class _FakeMgr:
        def list_unreleased(self, _env):
            return [
                {"account_key": "a", "intent_id": "ord-1", "state": STATE_CONFIRMED},
                {"account_key": "a", "intent_id": "BTC-USDT-SWAP:other", "state": STATE_CONFIRMED},
                {"account_key": "a", "intent_id": "ETH-USDT-SWAP:1", "state": STATE_PENDING},
            ]

        def release(self, acct, iid, state=None):
            released.append((acct, iid, state))

    fake_rest = MagicMock()
    fake_rest.pending_orders.return_value = [
        {"instId": "BTC-USDT-SWAP", "ordId": "ord-1", "side": "buy", "state": "live",
         "ordType": "limit", "cTime": "1000"},
    ]
    fake_aft = SimpleNamespace(reservation_manager=lambda: _FakeMgr(), current_environment=lambda: _dummy_env())
    with patch.dict("sys.modules", {"scripts.ai_factor_trader": fake_aft}):
        cancelled = cancel_expired_or_drifted_limit_orders(
            all_factors=[{"instId": "BTC-USDT-SWAP", "price": 100.0, "atr": 1.0}],
            okx_rest=fake_rest,
            now_ms=1000 + 120 * 60_000,
            ttl_minutes=60,
        )
    assert len(cancelled) == 1
    assert [r[1] for r in released] == ["ord-1"]


def test_p0_7_expired_or_opposite_watch_does_not_block_fresh_entry():
    now_ms = 10_000_000
    bar_ms = 15 * 60_000
    plan = {"decisions": {"BTC-USDT-SWAP": {"action": "BUY_LONG", "entry_price": 100.0}}}
    prior = {"BTC-USDT-SWAP": [
        {"action": "BUY_LONG", "status": "expired", "created_ms": now_ms - 5 * bar_ms, "expires_ms": now_ms - bar_ms},
        {"action": "SELL_SHORT", "status": "ready", "created_ms": now_ms - bar_ms, "expires_ms": now_ms + bar_ms},
    ]}
    reconcile_entry_watches(
        plan, prior, [{"instId": "BTC-USDT-SWAP", "data_quality": "valid", "price": 100.0}],
        active_inst_ids=set(), now_ms=now_ms, completed_ms=now_ms - 1000,
    )
    assert plan["decisions"]["BTC-USDT-SWAP"]["action"] == "BUY_LONG"


def test_p0_9_reconcile_failure_skips_clean_and_pending_sides_deduped(tmp_path):
    cleaned = []
    out = preflight_reconcile_and_housekeeping(
        WORKSPACE_DIR=str(tmp_path),
        _run_captured=lambda *_a, **_k: None,
        clean_stale_open_orders=lambda **k: (cleaned.append(k), (True, ""))[1],
        current_environment=lambda: _dummy_env(),
        datetime=dt,
        load_trackers=lambda: {},
        os=__import__("os"),
        reconcile_pending_orders=lambda **_k: (False, set()),
    )
    assert out is not None and out[0] is True
    assert cleaned == []

    fake_rest = MagicMock()
    fake_rest.pending_orders.return_value = [
        {"instId": "BTC-USDT-SWAP", "state": "live", "side": "sell", "posSide": "short", "reduceOnly": "false"},
        {"instId": "ETH-USDT-SWAP", "state": "live", "side": "sell", "posSide": "long", "reduceOnly": "true"},
        {"instId": "SOL-USDT-SWAP", "state": "live", "side": "sell", "posSide": "short", "reduceOnly": "false"},
    ]
    fake_rest.balances.return_value = [{"details": [{"ccy": "USDT", "availBal": "1000"}]}]
    sides = {}
    phase1 = fetch_positions_and_reconcile(
        entries_blocked=False,
        current_environment=lambda: _dummy_env(),
        okx_rest=fake_rest,
        query_positions=lambda: (True, [{"instId": "BTC-USDT-SWAP", "pos": "1", "posSide": "long"}], ""),
        reconcile_reservation_ledger=lambda *_a: None,
        pending_order_sides=sides,
    )
    assert phase1 is not None
    pending_ids = phase1[4]
    reserved_slots = phase1[8]
    assert pending_ids == {"BTC-USDT-SWAP", "SOL-USDT-SWAP"}
    assert reserved_slots == 2  # BTC pos + BTC pending deduped, ETH reduceOnly excluded
    assert sides == {"BTC-USDT-SWAP": "short", "SOL-USDT-SWAP": "short"}

    refreshed = refresh_cycle_account_state(
        query_balance=fake_rest.balances,
        query_positions=lambda: (True, [{"instId": "BTC-USDT-SWAP", "pos": "1", "posSide": "long"}], ""),
        pending_orders_fn=fake_rest.pending_orders,
    )
    assert refreshed["ok"] is True
    assert refreshed["reserved_slot_count"] == 2
    assert refreshed["pending_order_sides"] == {"BTC-USDT-SWAP": "short", "SOL-USDT-SWAP": "short"}


def test_p0_10_execution_lock_is_reentrant_without_timeout(tmp_path):
    lock_file = str(tmp_path / ".ai_trade_exec.lock")
    t0 = time.monotonic()
    with execution_lock(lock_file, timeout_s=5.0) as outer:
        assert outer is True
        with execution_lock(lock_file, timeout_s=5.0) as inner:
            assert inner is True
    assert time.monotonic() - t0 < 1.0


def test_p0_11_trigger_scanner_and_sentinel_busy_does_not_burn_state(tmp_path):
    snap = {"instruments": [{
        "instId": "BTC-USDT-SWAP",
        "price": 100.0,
        "structure_1h": "LH_LL",
        "bars_1h": [[0, 100.0, 101.0, 95.0, 96.0, 10.0]],
        "range_bars_15m": [[0, 100.0, 100.0, 96.0, 96.5, 5.0]],
    }]}
    res = scan_factor_triggers(
        snap, prev_state={"last_structure_1h": {"BTC-USDT-SWAP": "BULL"}}, now_ts=1000.0,
    )
    types = {t["type"] for t in res["triggers"]}
    assert "structure_1h_flip" in types
    assert "shock_move_detected" in types

    snap_file = tmp_path / "snap.json"
    snap_file.write_text(json.dumps(snap), encoding="utf-8")
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"last_structure_1h": {"BTC-USDT-SWAP": "BULL"}}), encoding="utf-8")
    busy_lock = tmp_path / ".trader.lock"
    from astra_backend.file_locks import NonBlockingFileLock
    guard = NonBlockingFileLock(busy_lock)
    assert guard.try_acquire()
    try:
        sent = run_event_sentinel(
            snapshot_path=snap_file,
            trackers_path=tmp_path / "tr.json",
            state_path=state_file,
            watch_path=tmp_path / "w.json",
            trader_lock_path=busy_lock,
            session_state_fn=lambda: {"mode": "full"},
            strategy={"wakeup_policy": {"enabled": True, "cooldown_seconds": 1200, "max_per_hour": 2}},
            now_s=2000.0,
        )
    finally:
        guard.release()
    assert sent["skipped_reason"] == "trader_busy"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["last_structure_1h"]["BTC-USDT-SWAP"] == "BULL"
    assert saved["last_fired"] == {}


def test_p0_12_v3_veto_council_call_signature_and_package_cache_specs():
    seen = []

    def fake_call_trader(rid, spec, prompt, sys_prompt, budget, ctx):
        seen.append((rid, spec["name"]))
        return {"role_id": rid, "status": "ok", "content": "APPROVE"}

    def fake_llm(**_kw):
        return (json.dumps({"macro_assessment": "ok", "veto_reviews": {}, "position_reviews": {}}), "stop", {}, 10)

    out, _ = _execute_v3_veto_council_debate(
        roles={"adv1": {"name": "Trend", "enabled": True}, "cio": {"name": "CIO", "enabled": True, "is_arbitrator": True}},
        config={},
        consensus_mode="standard",
        resolve_seat=lambda *a, **k: {},
        call_trader=fake_call_trader,
        market_prompt="test",
        original_system_prompt="sys",
        runtime_context={},
        t_start=time.time(),
        deadline=time.time() + 60,
        execute_llm_request=fake_llm,
        get_active_llm_runtime=lambda: {"model": "m"},
    )
    assert seen == [("adv1", "Trend")]
    assert out["macro_assessment"] == "ok"

    pkg = build_package_from_cached_sources_impl(
        {"instId": "BTC-USDT-SWAP", "ctVal": 0.01, "minSz": 1, "lotSz": 1, "max_leverage": 10},
        prefetched_factor={
            "market_data_valid": True, "price": 100.0, "bidPx": 99.9, "askPx": 100.1,
            "trend_1h_bullish": True, "trend_1h_bearish": False,
            "trend_4h_bullish": True, "trend_4h_bearish": False,
            "range_bars_15m": [[i * 900_000, 100, 101, 99, 100 + i, 1] for i in range(15)],
            "position": {"instId": "BTC-USDT-SWAP", "pos": "1"},
        },
        snapshot_entry={"trend_momentum": {}, "microstructure": {}, "smart_money_derivatives": {}},
        enrich_anchors_fn=lambda _p: None,
    )
    assert pkg["ctVal"] == 0.01
    assert pkg["minSz"] == 1
    assert pkg["max_leverage"] == 10
    assert pkg["position"]["instId"] == "BTC-USDT-SWAP"
    assert len(pkg["entry_watch_closes"]) == 12


def test_p1_1_direction_streak_ignores_profit_lock_stops(tmp_path):
    now = int(time.time())
    cd_file = tmp_path / "stop_cooldown.json"
    cd_file.write_text(json.dumps({
        "BTC_long": {"side": "long", "ts": now - 60, "reason": "锁利止损", "environment": "demo"},
        "ETH_long": {"side": "long", "ts": now - 50, "reason": "锁利止损", "environment": "demo"},
        "SOL_long": {"side": "long", "ts": now - 40, "reason": "硬止损", "environment": "demo"},
    }), encoding="utf-8")
    blocked, count = is_direction_in_streak_cooldown("long", cd_file, environment="demo", now_s=now)
    assert blocked is False
    assert count == 1


def test_p1_2_equity_fallback_adds_back_open_margin():
    with patch("scripts.okx_rest.last_balance_equity", return_value=None):
        eq = resolve_account_equity_usdt(
            300.0, all_factors=[{"position": {"margin": 400.0}}, {"position": {"imr": 300.0}}],
        )
        cb_eq = _resolve_circuit_equity_usdt(300.0, open_positions=[{"margin": 700.0}])
    assert eq == 1000.0
    assert cb_eq == 1000.0


def test_p1_3_scheduler_allows_600s_trader_catchup_and_wakeup(tmp_path):
    store = GatewayStore(tmp_path / "astra_gateway.db")
    sched = GatewayScheduler(store)
    spec = JobSpec(name="trader", script="ai_factor_trader.py", interval_seconds=900, timeout_seconds=300)
    base = dt.datetime(2026, 12, 20, 0, 0, 0, tzinfo=dt.timezone.utc)
    store.set_state("job.last.trader", (base - dt.timedelta(seconds=900)).isoformat())
    assert sched.due(spec, base + dt.timedelta(seconds=420), {}) is True
    assert sched.due(spec, base + dt.timedelta(seconds=610), {}) is False

    store.set_state("wakeup.trader.pending", json.dumps({"reason": "shock", "requested_at": base.timestamp()}))
    env = sched._consume_pending_wakeup(base + dt.timedelta(seconds=400))
    assert env is not None and env["ASTRA_EVENT_WAKEUP_REASON"] == "shock"


def test_p1_4_range_playbook_exempts_1h_atr_floor_and_keeps_macro_counter_guard():
    now_ms = int(time.time() * 1000)
    range_setup = {
        "low": 98.0, "high": 102.0, "mid": 100.0, "as_of_ms": now_ms,
        "confirm_bar_ms": now_ms - 900_000, "confirmed_ms": now_ms, "valid_until_ms": now_ms + 900_000,
    }
    f = {
        "instId": "SOL-USDT-SWAP", "price": 98.5, "atr": 5.0, "atr_1h": 5.0,
        "trend_4h_bullish": False, "trend_4h_bearish": False,
        "range_setup_15m": range_setup,
    }
    all_f = [
        f,
        {"instId": "BTC-USDT-SWAP", "trend_4h_bullish": False, "trend_4h_bearish": False},
        {"instId": "ETH-USDT-SWAP", "trend_4h_bullish": False, "trend_4h_bearish": False},
    ]
    with patch("scripts.trader.entry_guards.range_bracket_reason", return_value=""), \
         patch("scripts.trader.entry_guards.range_price_valid", return_value=True):
        ok, sz, _m, reason = apply_phase2b_entry_risk_controls_impl(
            is_long=True, f=f, ai_conf=65.0, limit_px=98.4, sl_px=97.6,
            actual_sz=1.0, ai_margin=50.0, ai_lever=3.0, ct_val=1.0, step_sz=1.0, min_sz=1.0,
            usdt_available=1000.0, asset_margin_cap=500.0, all_factors=all_f, trackers={},
            ai_decision={"schema_version": "llm_portfolio_v2", "playbook": "wide_range_repricing", "take_profit_price": 101.8},
            cycle_budget={}, counter_4h_min_confidence=80.0, counter_4h_risk_scale=0.5,
            max_portfolio_open_risk_r=3.0, risk_per_trade_equity_ratio=0.02, max_risk_per_trade_usdt=0.0,
            corr_cap=3.0, min_sl_mult=1.15, macro_counter_enabled=True, macro_counter_min_conf=74.0,
            max_initial_entry_r=1.0, atr_floor_ratio=0.008,
            apply_confidence_tier_fn=lambda _d: {}, resolve_equity_fn=lambda *_a, **_k: 1000.0,
            estimate_open_risk_fn=lambda **_k: 0.0,
            size_for_stop_risk_fn=lambda **_k: (10.0, 8.0, 328.0),
            collect_legs_fn=lambda **_k: ([], [], []),
        )
    assert ok is True, reason
    assert sz == 10.0


def test_p1_6_smart_mode_allows_pullback_limit_near_market_ioc():
    with patch("scripts.trader.order_validation.load_trading_env", return_value={"order_mode": "smart"}):
        ok, res = resolve_execution_brackets(
            inst_id="BTC-USDT-SWAP",
            side="buy",
            pos_side="long",
            price=100000.0,
            tp_px=105000.0,
            sl_px=97000.0,
            anchor_last=100050.0,
            tick_last_raw="100050.0",
            exec_tick_used=True,
            exec_bid=100049.0,
            exec_ask=100051.0,
            exec_spread_pct=0.00002,
            target_venue="okx",
            env=_dummy_env(simulated=False),
            ctx={"confidence_tier": "mid"},
            venue_ctx={"execution_style": "pullback_limit", "confidence": 72.0, "tick_size": "0.1", "precision": 1},
            range_plan=None,
            is_v2_range=False,
            initial_tp_plan=None,
            reservation="r-smart",
            release_signal_reservation=lambda *_a: None,
        )
    assert ok is True, res
    assert res["ord_type"] == "ioc"
    assert res["entry_px"] is not None


def test_p2_1_strict_v2_degrades_single_bad_geometry_symbol_without_aborting_cycle():
    from scripts.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2

    raw = {
        "schema_version": "llm_portfolio_v2",
        "macro_assessment": "ok",
        "regime_conflicts": [],
        "position_management": [],
        "decisions": {
            "BTC-USDT-SWAP": {
                "action": "BUY_LONG", "playbook": "trend_continuation", "portfolio_rank": 1,
                "risk_weight_r": 0.75, "execution_style": "pullback_limit", "confidence": 78,
                "leverage": 3, "margin_usdt": 100, "entry_price": 100.0, "stop_loss_price": 95.0,
                "take_profit_price": 110.0,
            },
            "ETH-USDT-SWAP": {
                "action": "BUY_LONG", "playbook": "trend_continuation", "portfolio_rank": 2,
                "risk_weight_r": 0.5, "execution_style": "pullback_limit", "confidence": 70,
                "leverage": 3, "margin_usdt": 50, "entry_price": 100.0, "stop_loss_price": 105.0,
                "take_profit_price": 110.0,
            },
        },
    }
    norm, errors = validate_and_normalize_portfolio_plan_v2(
        raw, packages=[{"instId": "BTC-USDT-SWAP"}, {"instId": "ETH-USDT-SWAP"}], strict_v2=True,
    )
    assert errors == []
    assert norm["decisions"]["BTC-USDT-SWAP"]["action"] == "BUY_LONG"
    assert norm["decisions"]["ETH-USDT-SWAP"]["action"] == "WAIT"
    assert norm["decisions"]["ETH-USDT-SWAP"]["gate_blocked"] is True
    assert "invalid_or_inverted_geometry" in norm["decisions"]["ETH-USDT-SWAP"]["gate_reason"]


def test_p2_2_exact_calibration_caps_small_streak_but_shrinks_confirmed_sample():
    from scripts.brain.calibration import calibrate_confidence

    def _losses(n):
        return [
            {"status": "closed", "inst": "BTC", "setup_type": "BREAKOUT", "market_regime": "TREND_EXPANSION", "pnl": -10.0}
            for _ in range(n)
        ]

    # Small 5-trade losing streak should not crash below raw - 12pp (80 -> >=68)
    assert calibrate_confidence(80.0, setup_type="BREAKOUT", symbol="BTC", regime="TREND_EXPANSION", ledger_rows=_losses(5)) == 68.0
    # Confirmed 10-trade losing pattern still receives full Bayesian shrinkage
    assert calibrate_confidence(90.0, setup_type="BREAKOUT", symbol="BTC", regime="TREND_EXPANSION", ledger_rows=_losses(10)) < 60.0


def test_p2_3_prompt_library_and_council_quorum_aligned():
    pl_text = Path(__file__).resolve().parents[2].joinpath("data", "prompt_library.json").read_text(encoding="utf-8")
    assert "任一核心梯队缺失 ⇒ WAIT" not in pl_text
    assert "output WAIT when core tiers are missing" not in pl_text
    prompt_src = Path(__file__).resolve().parents[2].joinpath("scripts", "brain", "prompt.py").read_text(encoding="utf-8")
    assert "严禁追单" not in prompt_src
    assert "谨慎观望" not in prompt_src
    debate_src = Path(__file__).resolve().parents[2].joinpath("astra_backend", "council", "debate.py").read_text(encoding="utf-8")
    assert "方向共识度 ≥65%" in debate_src
    assert "方向共识度 ≥80%" not in debate_src


def test_p0_facade_resolves_main_module_when_run_as_script(tmp_path):
    import sys
    from scripts.trader.cycle_orchestrator import resolve_trader_facade, run_single_trader_cycle

    fake_main = SimpleNamespace(
        DATA_DIR=str(tmp_path),
        TRADER_LOCK_FILE=str(tmp_path / ".trader.lock"),
        TRADER_SLOT_FILE=str(tmp_path / ".slot.json"),
        _atomic_write_json=lambda *_a, **_k: None,
        _slot_guard_should_skip=lambda _slot: False,
        freeze_okx_environment=lambda: _dummy_env(),
        unfreeze_okx_environment=lambda: None,
    )
    saved = {k: sys.modules.get(k) for k in ("scripts.ai_factor_trader", "ai_factor_trader", "__main__")}
    try:
        sys.modules.pop("scripts.ai_factor_trader", None)
        sys.modules.pop("ai_factor_trader", None)
        sys.modules["__main__"] = SimpleNamespace()  # non-trader __main__ must be rejected
        assert resolve_trader_facade() is None
        sys.modules["__main__"] = fake_main
        assert resolve_trader_facade() is fake_main
        with patch("scripts.trader.cycle_orchestrator.load_trading_env", return_value={"session_force": False}):
            assert run_single_trader_cycle(lambda: "cycle_ok") == "cycle_ok"
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_range_mismatch_error_flag_enables_repair_without_breaking_default():
    from scripts.brain.portfolio_v2 import validate_and_normalize_portfolio_plan_v2

    raw = {
        "schema_version": "llm_portfolio_v2",
        "macro_assessment": "range",
        "regime_conflicts": [],
        "position_management": [],
        "decisions": {
            "SUI-USDT-SWAP": {
                "action": "SELL_SHORT", "playbook": "wide_range_repricing", "portfolio_rank": 1,
                "risk_weight_r": 0.45, "execution_style": "post_only_maker", "confidence": 65,
                "leverage": 2, "margin_usdt": 100, "entry_price": 0.616, "stop_loss_price": 0.627,
                "take_profit_price": 0.595,
            }
        },
    }
    pkgs = [{"instId": "SUI-USDT-SWAP", "range_setup_15m": None}]

    norm_default, err_default = validate_and_normalize_portfolio_plan_v2(raw, packages=pkgs, strict_v2=True)
    assert err_default == []
    assert norm_default["decisions"]["SUI-USDT-SWAP"]["action"] == "WAIT"
    assert norm_default["decisions"]["SUI-USDT-SWAP"]["gate_reason"] == "range_missing_closed_rejection"

    norm_repair, err_repair = validate_and_normalize_portfolio_plan_v2(
        raw, packages=pkgs, strict_v2=True, report_range_mismatch_error=True,
    )
    assert len(err_repair) == 1
    assert "without matching range_setup_15m" in err_repair[0]
    assert "shock_reclaim_reversal" in err_repair[0]
    assert norm_repair["decisions"]["SUI-USDT-SWAP"]["action"] == "WAIT"


