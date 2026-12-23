"""Milestone 2 regression suite: unified exit_kernel, Live-vs-Replay parity, WS circuit guard & parity audit."""
from __future__ import annotations

import json
import time
import types

import pytest


# ---------------------------------------------------------------------------
# 1. TP1 scale-out default ratio (0.50) + +0.20R breakeven SL parity
# ---------------------------------------------------------------------------

def test_tp1_breakeven_sl_parity_and_sandbox_default_ratio():
    from astra_backend.execution.exit_kernel import compute_tp1_breakeven_sl
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    # Entry=100, SL=90 => 1R=10, 0.20R=2.0 > 0.30%=0.30 => BE SL = 102.0
    be_long = compute_tp1_breakeven_sl(100.0, 90.0, True, min_be_pct=0.0030, lock_r=0.20, tick_size=0.5)
    assert be_long == pytest.approx(102.0)

    # Short: Entry=100, SL=110 => 1R=10, 0.20R=2.0 => BE SL = 98.0
    be_short = compute_tp1_breakeven_sl(100.0, 110.0, False, min_be_pct=0.0030, lock_r=0.20, tick_size=0.5)
    assert be_short == pytest.approx(98.0)

    adapter = SandboxExchangeAdapter(initial_balance=10_000.0, maker_fee=0.0, taker_fee=0.0, slippage=0.0)
    adapter.step({"BTC": {"ts": 1_700_000_000_000, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}})
    adapter.place_order(
        "BTC-USDT-SWAP",
        "buy",
        contracts=10.0,
        order_type="market",
        pos_side="long",
        atr=5.0,
        initial_sl_px=90.0,
        attached_sl_px=90.0,
        attached_tp_px=130.0,
        tp1_px=112.0,
    )
    # Bar hits TP1=112 -> default 50% scale-out (5.0 contracts closed) + BE stop raised to 102.0 (+0.20R)
    adapter.step({"BTC": {"ts": 1_700_000_900_000, "open": 100.0, "high": 113.0, "low": 100.0, "close": 112.5}})
    so_trades = [t for t in adapter._trades if t.get("exit_reason") == "SCALE_OUT_TP1"]
    assert len(so_trades) == 1
    assert so_trades[0]["contracts"] == pytest.approx(5.0)
    legs = [leg for leg in adapter.list_protective_orders("BTC") if leg["state"] == "live"]
    assert len(legs) == 1
    assert legs[0]["sl_trigger_px"] == pytest.approx(102.0)


# ---------------------------------------------------------------------------
# 2. Sandbox managed exit: is_chop derivation + immediate same-bar FLOOR_EXIT
# ---------------------------------------------------------------------------

def test_sandbox_managed_exit_is_chop_and_immediate_same_bar_floor_exit():
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    adapter = SandboxExchangeAdapter(initial_balance=10_000.0, maker_fee=0.0, taker_fee=0.0, slippage=0.0)
    adapter.step({"BTC": {"ts": 1_700_000_000_000, "open": 100.0, "high": 100.2, "low": 99.8, "close": 100.0}})
    adapter.place_order(
        "BTC-USDT-SWAP",
        "buy",
        contracts=2.0,
        order_type="market",
        pos_side="long",
        atr=2.0,
        initial_sl_px=90.0,
        attached_sl_px=90.0,
        attached_tp_px=150.0,
        entry_regime="CHOP_MEAN_REVERSION",
    )
    pos = adapter.positions()[0]
    assert pos["is_chop"] is True

    # In CHOP, Tier-1 breakeven activates at 1.10R = 11.0 (price >= 111.0).
    # Bar spikes to high=112.0 (activating Tier-1 BE at 101.5) and closes back at 100.1 (<= 101.5) -> SAME-BAR FLOOR_EXIT!
    adapter.step({"BTC": {"ts": 1_700_000_900_000, "open": 100.0, "high": 112.0, "low": 99.5, "close": 100.1}})
    assert adapter.positions() == []
    closed = [t for t in adapter._trades if t.get("exit_reason") == "FLOOR_EXIT"]
    assert len(closed) == 1


# ---------------------------------------------------------------------------
# 3. Signed time stop + CHOP acceleration + half-way stagnation stop decay
# ---------------------------------------------------------------------------

def test_signed_time_stop_and_halfway_decay_in_sandbox():
    from astra_backend.execution.exit_kernel import evaluate_time_stop_and_decay
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    # Direct kernel check: underwater long (-4.0, far below +0.15*atr) MUST trigger time_stop (old abs() bug missed this)
    ev = evaluate_time_stop_and_decay(
        entry_px=100.0,
        cur_px=96.0,
        initial_stop_px=90.0,
        old_sl_px=90.0,
        is_long=True,
        held_hours=6.5,
        max_hold_hours=8.0,
        atr_ref=2.0,
        is_chop=True,  # 8.0 * 0.75 = 6.0h effective max!
    )
    assert ev.effective_max_hours == pytest.approx(6.0)
    assert ev.no_progress is True
    assert ev.time_stop_due is True

    # Sandbox integration: half-way (3.5h >= 3.0h) tightens SL to entry - 0.55R = 94.5; at 6.5h triggers TIME_STOP
    adapter = SandboxExchangeAdapter(initial_balance=10_000.0, maker_fee=0.0, taker_fee=0.0, slippage=0.0)
    t0 = 1_700_000_000_000
    adapter.step({"BTC": {"ts": t0, "open": 100.0, "high": 100.1, "low": 99.9, "close": 100.0}})
    adapter.place_order(
        "BTC-USDT-SWAP",
        "buy",
        contracts=2.0,
        order_type="market",
        pos_side="long",
        atr=2.0,
        initial_sl_px=90.0,
        attached_sl_px=90.0,
        attached_tp_px=130.0,
        entry_regime="CHOP_MEAN_REVERSION",
        time_stop_hours=8.0,
        time_decay_stop_r=0.55,
    )
    # 3.5h later (half of 6h CHOP cap): price drifting at 98.0 (underwater) -> SL tightens to 94.5
    adapter.step({"BTC": {"ts": t0 + int(3.5 * 3600 * 1000), "open": 98.5, "high": 98.8, "low": 97.5, "close": 98.0}})
    legs = [leg for leg in adapter.list_protective_orders("BTC") if leg["state"] == "live"]
    assert legs[0]["sl_trigger_px"] == pytest.approx(94.5)

    # 6.5h later (> 6.0h CHOP cap): still underwater at 96.0 (abs diff=4.0 > 0.15*2) -> MUST fire TIME_STOP!
    adapter.step({"BTC": {"ts": t0 + int(6.5 * 3600 * 1000), "open": 96.5, "high": 96.8, "low": 95.5, "close": 96.0}})
    assert adapter.positions() == []
    assert any(t.get("exit_reason") == "TIME_STOP" for t in adapter._trades)


# ---------------------------------------------------------------------------
# 4. 4H Chandelier hysteresis & tick alignment
# ---------------------------------------------------------------------------

def test_chandelier_4h_step_min_step_and_tick_alignment():
    from astra_backend.execution.exit_kernel import evaluate_chandelier_4h_step

    # atr_4h=10, trail=3.0 => dist=30; min_step=0.05*10=0.5
    # wm=130 -> raw_sl=100.0; old_sl=99.8 -> diff=0.2 < 0.5 => NOT tightened (avoids noise churn)
    r_small = evaluate_chandelier_4h_step(
        is_long=True,
        cur_px=128.0,
        watermark_px=129.8,
        old_sl_px=99.8,
        atr_4h=10.0,
        trail_mult=3.0,
        tick_size=0.1,
        intrabar_extreme_px=130.0,
    )
    assert r_small.new_watermark == pytest.approx(130.0)
    assert r_small.sl_tightened is False
    assert r_small.new_sl == pytest.approx(99.8)

    # Intrabar spikes to 132.04 -> raw_sl=102.04 -> ceil to tick 0.1 => 102.1; diff=2.3 >= 0.5 => tightened!
    r_big = evaluate_chandelier_4h_step(
        is_long=True,
        cur_px=131.0,
        watermark_px=130.0,
        old_sl_px=99.8,
        atr_4h=10.0,
        trail_mult=3.0,
        tick_size=0.1,
        intrabar_extreme_px=132.04,
    )
    assert r_big.sl_tightened is True
    assert r_big.new_sl == pytest.approx(102.1)


# ---------------------------------------------------------------------------
# 5. Unified AI PM guardrails (CLOSE_MARKET, REDUCE_PARTIAL, UPDATE_SL, UPDATE_TP)
# ---------------------------------------------------------------------------

def test_ai_pm_guardrails_block_unsafe_actions_and_allow_valid_ones():
    from astra_backend.execution.exit_kernel import validate_ai_pm_instruction

    # Low-confidence CLOSE_MARKET blocked
    r1 = validate_ai_pm_instruction(
        action="CLOSE_MARKET", confidence=70.0, is_long=True, entry_px=100.0, cur_px=99.0,
        initial_stop_px=90.0, current_sl_px=90.0, current_tp_px=120.0,
    )
    assert r1.allowed is False and "close_confidence" in r1.reason

    # Second REDUCE_PARTIAL blocked
    r2 = validate_ai_pm_instruction(
        action="REDUCE_PARTIAL", confidence=88.0, is_long=True, entry_px=100.0, cur_px=105.0,
        initial_stop_px=90.0, current_sl_px=90.0, current_tp_px=120.0, reduced_count=1,
    )
    assert r2.allowed is False and r2.reason == "already_reduced_once"

    # Widening SL blocked; tightening SL allowed
    r3 = validate_ai_pm_instruction(
        action="UPDATE_SL", confidence=85.0, is_long=True, entry_px=100.0, cur_px=108.0,
        initial_stop_px=90.0, current_sl_px=95.0, current_tp_px=120.0, suggested_sl=92.0,
    )
    assert r3.allowed is False and r3.reason == "sl_not_tighter"

    r4 = validate_ai_pm_instruction(
        action="UPDATE_SL", confidence=85.0, is_long=True, entry_px=100.0, cur_px=108.0,
        initial_stop_px=90.0, current_sl_px=95.0, current_tp_px=120.0, suggested_sl=101.0,
    )
    assert r4.allowed is True and r4.effective_sl == pytest.approx(101.0)

    # Adverse TP tightening blocked when allow_adverse_tp=False
    r5 = validate_ai_pm_instruction(
        action="UPDATE_TP", confidence=85.0, is_long=True, entry_px=100.0, cur_px=108.0,
        initial_stop_px=90.0, current_sl_px=95.0, current_tp_px=125.0, suggested_tp=118.0,
    )
    assert r5.allowed is False and r5.reason == "adverse_tp_blocked"


# ---------------------------------------------------------------------------
# 6. Unified circuit guard (WS stream black-swan alerts + equity-based loss cap)
# ---------------------------------------------------------------------------

def test_circuit_guard_triggers_on_ws_stream_alerts(tmp_path):
    from scripts.trader.circuit_guard import is_circuit_breaker_active

    cb_file = tmp_path / "circuit_breaker.json"
    ledger_file = tmp_path / "trading_ledger.json"
    ws_file = tmp_path / "market_stream_health.json"
    ws_file.write_text(json.dumps({
        "alerts": [{
            "type": "btc_flash_crash",
            "symbol": "BTC-USDT-SWAP",
            "ts_ms": int(time.time() * 1000),
            "detail": "流式监测 BTC 5m 窗口回撤 -4.20%",
        }]
    }), encoding="utf-8")

    active, reason = is_circuit_breaker_active(
        usdt_available=5000.0,
        circuit_breaker_file=str(cb_file),
        ledger_json_file=str(ledger_file),
        current_environment=lambda: types.SimpleNamespace(mode="demo"),
        effective_daily_loss_limit=lambda _eq: 500.0,
        sentinel_check=lambda: (False, ""),
    )
    assert active is True
    assert "WS实时旁车黑天鹅拦截" in reason


def test_circuit_breaker_resolves_equity_with_open_margin():
    from astra_backend.execution.circuit_breaker import _resolve_circuit_equity_usdt

    eq = _resolve_circuit_equity_usdt(
        1000.0,
        open_positions=[{"margin": 400.0}, {"imr": 200.0}],
    )
    # Without cached balance, equity = avail + open_margin = 1600.0 (or higher if cached totalEq exists)
    assert eq is not None and eq >= 1600.0


# ---------------------------------------------------------------------------
# 7. Parity audit: favorable slippage tracking + post-fill exit parity summary
# ---------------------------------------------------------------------------

def test_parity_audit_tracks_favorable_slippage_and_exit_parity(tmp_path):
    from astra_backend.parity_audit import run_parity_audit
    from astra_backend.trace_store import TraceStore

    store = TraceStore(db_path=tmp_path / "trace.db")
    now_ms = int(time.time() * 1000)

    cid = store.record_cycle(
        account_key="acct_demo",
        venue="okx",
        environment="demo",
        trigger_type="scheduled",
        as_of_ms=now_ms - 60_000,
        snapshot={"packages": []},
        strategy_version_id="v3_test",
        strategy_schema="candidate_portfolio_v3",
        plan={"decisions": {}, "orders": []},
        status="completed",
    )
    store.upsert_order_intent(
        client_order_id="aq_fav_1",
        cycle_id=cid,
        intent_id="intent_fav_1",
        account_key="acct_demo",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="post_only",
        planned_px=60000.0,
        requested_sz=1.0,
    )
    store.apply_order_execution(
        "aq_fav_1",
        venue_order_id="ord-1",
        state="filled",
        filled_sz=1.0,
        fill_px=59988.0,  # -2.0 bps favorable slippage vs planned_px=60000
    )
    uid = store.open_or_resolve_position(
        account_key="acct_demo",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=now_ms - 120_000,
        open_px=60000.0,
        initial_sz=1.0,
        initial_sl_px=58800.0,
        current_sl_px=60200.0,
    )
    store.close_position_lifecycle(
        uid,
        close_ts_ms=now_ms - 10_000,
        close_cause="ratchet_lock",
        close_px=61500.0,
        net_pnl=15.0,
    )

    rep = run_parity_audit(
        trace_store=store,
        lookback_hours=24.0,
        venue="okx",
        environment="demo",
        now_ms=now_ms,
        output_path=tmp_path / "parity.json",
    )
    assert rep["favorable_slippage_samples"] == 1
    assert rep["favorable_slippage_bps_median"] == pytest.approx(-2.0)
    assert rep["exit_parity"]["closed_positions"] == 1
    assert rep["exit_parity"]["by_close_cause"] == {"ratchet_lock": 1}
    assert rep["exit_parity"]["sl_ratchet_coverage_pct"] == pytest.approx(100.0)
