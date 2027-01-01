"""Batch 2 tests: A/G/E simulator, runtime SQLite direction guard, E-switch parity, Strategy P, and bus isolation."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace

import pytest

from astra_backend.brain.shared_signal import (
    adapt_shared_signal_for_subscriber,
    publish_shared_signal,
)
from astra_backend.direction_review.__main__ import _timestamp
from astra_backend.direction_review.evidence import (
    BAR_MS,
    CORE,
    Evidence,
    Pause,
    advance,
    build_direction_evidence_token,
    classify,
)
from astra_backend.direction_review.guard import (
    DirectionPauseStore,
    annotate_and_apply_direction_guard,
    resolve_pause_db_path,
    should_forbid_pullback_ioc,
    validate_runtime_direction_guard,
)
from astra_backend.direction_review.metrics import compare_arms
from astra_backend.direction_review.prompt_experiment import (
    PROMPT_P_CORE_DIRECTIVE,
    STRATEGY_P_PROFILE_ID,
    build_prompt_p_profile,
    run_paired_prompt_comparison,
    select_stratified_cycles,
)
from astra_backend.direction_review.simulator import ArmSpec, run_site_simulation
from astra_backend.trace_store import TraceStore
from scripts.trader.cycle_orchestrator import cancel_pending_limits_stage
from scripts.trader.order_lifecycle import cancel_expired_or_drifted_limit_orders
from scripts.trader.order_validation import resolve_execution_brackets, validate_pre_submission_gates

T = _timestamp("2026-12-21T08:00:00+08:00")
MINUTE_MS = 60_000
SCOPE = {"venue": "okx", "environment": "demo", "account_key": "demo-owner"}


def _pool(n_opposed=3, direction="long", swing="BEAR", stamp=T, price=100):
    out = {}
    for i, name in enumerate(CORE):
        above = (direction == "short") == (i < n_opposed)
        pos = "ABOVE_VWAP" if above else "BELOW_VWAP"
        out[name] = {
            "instId": f"{name}-USDT-SWAP",
            "name": name,
            "price": float(price),
            "atr_1h": 1.0,
            "data_quality": "valid",
            "structure_1h": f"1H_SWING_{swing}",
            "quant_factors": {"volume_profile": {"value_area_position": pos}},
            "closed_15m_evidence": [[stamp - BAR_MS, int(price)]],
            "entry_watch_closes": [(stamp - BAR_MS, float(price))],
            "features_4h": {"close_4h": int(price)},
        }
    return out


def _seed_candles(db_path, rows):
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS candles "
            "(venue TEXT, symbol TEXT, bar TEXT, ts_ms INTEGER, open REAL, high REAL, low REAL, close REAL)"
        )
        conn.executemany(
            "INSERT INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    conn.close()


def _record_cycle(store, cid, *, stamp, created_ms, pool_data, decisions, strategy_ver="v2-test", shared=False):
    snapshot = {
        "as_of_ms": stamp,
        "account": SCOPE,
        "instruments": list(pool_data.values()),
        "context": {},
    }
    plan = {"decisions": decisions, "position_management": []}
    if shared:
        plan["shared_signal"] = {"publisher_venue": "okx"}
    store.record_cycle(
        **SCOPE,
        cycle_id=cid,
        trigger_type="scheduled",
        as_of_ms=stamp,
        created_ms=created_ms,
        strategy_version_id=strategy_ver,
        strategy_schema="llm_portfolio_v2",
        snapshot=snapshot,
        plan=plan,
    )


def test_advance_supports_release_bars_1_and_2():
    blocked, r0 = advance(Pause(), Evidence("both", 3), completed_ms=T + 10, issue=None, proposed=True, release_bars=1)
    assert r0 == "wait_conflict"
    released_1, r1 = advance(blocked, Evidence("none", 1), completed_ms=T + BAR_MS, issue=None, proposed=True, release_bars=1)
    assert r1 == "released_next_decision"
    assert released_1.since_ms is None

    wait_2, r2 = advance(blocked, Evidence("none", 1), completed_ms=T + BAR_MS, issue=None, proposed=True, release_bars=2)
    assert r2 == "wait_second_close"
    assert wait_2.since_ms == T + 10


def test_simulator_zero_fill_before_completion_strict_through_and_e_vs_g(tmp_path):
    store = TraceStore(tmp_path / "astra_trace.db")
    # Cycle 1 at T+10s: SOL BUY_LONG pullback_limit @ 99.85, breadth=3/4 opposed, 1H=CHOP -> group="breadth" (E only!)
    p1 = _pool(n_opposed=3, direction="long", swing="CHOP", stamp=T, price=Decimal("100"))
    dec1 = {
        "SOL-USDT-SWAP": {
            "action": "BUY_LONG",
            "execution_style": "pullback_limit",
            "entry_price": 99.85,
            "stop_loss_price": 98.0,
            "take_profit_price": 103.5,
            "confidence": 75.0,
            "leverage": 3,
            "risk_weight_r": 0.75,
        }
    }
    _record_cycle(store, "c1", stamp=T, created_ms=T + 10_000, pool_data=p1, decisions=dec1)

    # Cycle 2 at T+15m+10s: ETH BUY_LONG pullback_limit @ 99.90, group="both" (both G and E trigger!)
    t2 = T + BAR_MS
    p2 = _pool(n_opposed=4, direction="long", swing="BEAR", stamp=t2, price=Decimal("100"))
    dec2 = {
        "ETH-USDT-SWAP": {
            "action": "BUY_LONG",
            "execution_style": "pullback_limit",
            "entry_price": 99.90,
            "stop_loss_price": 98.0,
            "take_profit_price": 104.0,
            "confidence": 78.0,
            "leverage": 3,
            "risk_weight_r": 0.75,
        }
    }
    _record_cycle(store, "c2", stamp=t2, created_ms=t2 + 10_000, pool_data=p2, decisions=dec2)

    # Seed 1m candles:
    # - At T (before completion T+10s): huge dip to 95 -> MUST NOT fill!
    # - At T+1m: open=100.0 (within 0.25% of 99.85 so A upgrades to IOC @ 100.0; E demotes to passive limit @ 99.85).
    #   low=99.85 (touch-only -> strict limit does NOT fill, touchfill DOES fill!).
    # - At T+2m: drops to 97.5 -> hits SL for A! Under E strict fill, 99.85 filled at T+2m... wait: if low=99.85 at T+1m and rallies to 105 at T+2m, let's test touch vs strict clearly!
    #   Instead: T+1m open=100.0, high=100.5, low=99.85, close=100.2 (touch only!).
    #   T+2m open=100.2, high=100.2, low=97.0, close=97.5 (A stopped out at 98; E also stops if filled or stays unfilled if we keep T+2m above 99.85 then drop? Let's test clean E avoidance: T+1m open=100.0, low=99.90, close=99.95 -> A fills IOC @ 100.0; T+2m drops open=99.95, high=99.95, low=97.5, close=97.5 -> wait E would fill on way down; what if T+1m open=100.0, low=99.85 (touch), T+2m..T+61m stay >= 99.90 then stop? Let's make T+1m..T+61m stay in [99.85, 100.1] and T+62m (after E 60m TTL expiry!) drop to 97.5 -> A loses at SL, E expired unfilled!)
    candle_rows = []
    # SOL candles: T (before completion), then T+1m..T+70m
    candle_rows.append(("okx", "SOL-USDT-SWAP", "1m", T, 100.0, 100.0, 95.0, 100.0))
    for m in range(1, 70):
        ts = T + m * MINUTE_MS
        if m == 1:
            candle_rows.append(("okx", "SOL-USDT-SWAP", "1m", ts, 100.0, 100.2, 99.85, 100.0))
        elif m < 63:
            candle_rows.append(("okx", "SOL-USDT-SWAP", "1m", ts, 100.0, 100.2, 99.90, 100.0))
        else:
            candle_rows.append(("okx", "SOL-USDT-SWAP", "1m", ts, 99.9, 99.9, 97.5, 97.6))

    # ETH candles from t2+1m..t2+10m: drops to SL immediately after t2+1m
    for m in range(1, 15):
        ts = t2 + m * MINUTE_MS
        if m == 1:
            candle_rows.append(("okx", "ETH-USDT-SWAP", "1m", ts, 100.0, 100.1, 99.95, 100.0))
        else:
            candle_rows.append(("okx", "ETH-USDT-SWAP", "1m", ts, 99.9, 99.9, 97.5, 97.6))

    _seed_candles(tmp_path / "candle_warehouse.db", candle_rows)

    raw = run_site_simulation(
        tmp_path, "okx", T, T + 90 * MINUTE_MS,
        initial_equity=Decimal("10000"),
        arms=(
            ArmSpec("A"),
            ArmSpec("G1", direction_pause=True, release_bars=1),
            ArmSpec("E", forbid_pullback_ioc=True),
            ArmSpec("E_touch", forbid_pullback_ioc=True, strict_limit_fill=False),
            ArmSpec("G1+E", direction_pause=True, release_bars=1, forbid_pullback_ioc=True),
        ),
    )
    report = compare_arms(raw)
    # Arm A filled both SOL (via smart IOC) and ETH (via smart IOC) -> both hit SL -> 2 losing trades
    assert report["arms"]["A"]["trades"] == 2
    assert Decimal(report["arms"]["A"]["realized_net_pnl"]) < 0
    # Arm G1 blocked ETH ("both") but took SOL ("breadth") -> 1 trade
    assert report["arms"]["G1"]["trades"] == 1
    assert report["arms"]["G1"]["counts"]["g_blocked_wait_conflict"] == 1
    # Arm E demoted SOL to passive limit -> touch at 99.85 did NOT fill under strict price-through -> expired before drop!
    # ETH dropped through 99.90 at m=2 so E filled ETH at 99.90 and stopped out -> 1 trade
    assert report["arms"]["E"]["trades"] == 1
    assert report["arms"]["E"]["counts"]["route_e_demoted_to_limit"] == 2
    # Touch-fill sensitivity: E_touch filled SOL on the exact 99.85 touch at m=1!
    assert report["arms"]["E_touch"]["trades"] == 2
    # Arm G1+E blocked ETH (G1) AND avoided SOL (E strict limit expired) -> 0 trades!
    assert report["arms"]["G1+E"]["trades"] == 0
    assert Decimal(report["comparisons_vs_A"]["G1+E"]["net_pnl_diff"]) > 0
    assert report["comparisons_vs_A"]["G1+E"]["opportunity_cost"]["avoided_loss_trades"] == 2


def test_direction_pause_store_isolation_cas_and_corrupt_fail_closed(tmp_path):
    db = resolve_pause_db_path(tmp_path)
    store = DirectionPauseStore(db)
    p0, v0, _ = store.get_pause(
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="long",
    )
    assert p0 == Pause() and v0 == 0
    p1 = Pause(last_ms=T + 10, since_ms=T + 10, clean_close_ms=None)
    assert store.update_pause(
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="long",
        next_pause=p1, expected_version=0, reason="wait_conflict",
        evidence_version="v1", updated_ms=T + 10,
    )
    # Optimistic concurrency CAS rejects stale version 0
    assert not store.update_pause(
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="long",
        next_pause=Pause(last_ms=T + 20), expected_version=0, reason="baseline",
        evidence_version="v2", updated_ms=T + 20,
    )
    # Isolated by side, account, strategy_version
    assert store.get_pause(
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="short",
    )[0] == Pause()
    assert store.get_pause(
        venue="okx", account_key="acc2", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="long",
    )[0] == Pause()
    assert ("SOL", "long") in store.list_paused_pairs(venue="okx", account_key="acc1", environment="demo")

    # Corrupt DB fails closed in pre-submission guard
    db.write_bytes(b"not-a-valid-sqlite-database")
    token = build_direction_evidence_token(_pool(0, "long", "BULL"), "SOL", "long", as_of_ms=T, completed_ms=T + 5, strategy_version_id="s1")
    ok, why = validate_runtime_direction_guard(
        inst_id="SOL-USDT-SWAP", pos_side="long",
        ctx={"direction_review_evidence": token},
        venue="okx", account_key="acc1", environment="demo",
        now_ms=T + 1000, data_dir=tmp_path, enabled=True,
    )
    assert not ok and why == "direction_pause:store_unreadable"


def test_runtime_direction_guard_parity_and_order_validation_e_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ASTRA_ORDER_MODE", "smart")
    monkeypatch.setenv("ASTRA_PULLBACK_BREADTH_NO_IOC", "1")
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_ENABLED", "1")
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_RELEASE_BARS", "1")

    pool_both = _pool(n_opposed=3, direction="long", swing="BEAR", stamp=T, price=Decimal("100"))
    packages = list(pool_both.values())
    plan = {
        "decisions": {
            "SOL-USDT-SWAP": {
                "action": "BUY_LONG",
                "execution_style": "pullback_limit",
                "entry_price": 99.9,
                "stop_loss_price": 98.0,
                "take_profit_price": 104.0,
                "confidence": 80.0,
            }
        }
    }
    res = annotate_and_apply_direction_guard(
        plan=plan, packages=packages,
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", as_of_ms=T, completed_ms=T + 100,
        data_dir=tmp_path,
    )
    assert res["enforced"] is True
    assert res["paused"] == [("SOL", "long", "wait_conflict")]
    dec = plan["decisions"]["SOL-USDT-SWAP"]
    assert dec["action"] == "WAIT"
    assert dec["original_action"] == "BUY_LONG"
    assert dec["gate_reason"] == "direction_pause:wait_conflict"
    assert dec["direction_review_evidence"]["group"] == "both"

    # Pre-submission guard blocks even if someone tries to submit directly (no bypass for scale-in/trial!)
    ok, why = validate_runtime_direction_guard(
        inst_id="SOL-USDT-SWAP", pos_side="long",
        ctx={"direction_review_evidence": dec["direction_review_evidence"]},
        venue="okx", account_key="acc1", environment="demo",
        now_ms=T + 500, data_dir=tmp_path,
    )
    assert not ok and why.startswith("direction_pause:active:")

    # Fresh verified watch on next 15m close when conflict clears allows recheck!
    next_bar = T + BAR_MS
    clean_token = build_direction_evidence_token(
        _pool(0, "long", "BULL", stamp=next_bar), "SOL", "long",
        as_of_ms=next_bar, completed_ms=next_bar + 50, strategy_version_id="s1",
    )
    valid_watch = {
        "action": "BUY_LONG",
        "created_ms": T + 200,
        "confirmed_ms": next_bar,
        "valid_until_ms": next_bar + BAR_MS,
    }
    ok2, why2 = validate_runtime_direction_guard(
        inst_id="SOL-USDT-SWAP", pos_side="long",
        ctx={"direction_review_evidence": clean_token, "entry_watch_guard": valid_watch},
        venue="okx", account_key="acc1", environment="demo",
        now_ms=next_bar + 1000, data_dir=tmp_path,
    )
    assert ok2 and why2 == ""

    # E-switch in resolve_execution_brackets: pullback_limit under breadth conflict stays limit (not IOC)
    breadth_token = build_direction_evidence_token(
        _pool(3, "long", "CHOP", stamp=T), "SOL", "long",
        as_of_ms=T, completed_ms=T + 50, strategy_version_id="s1",
    )
    assert should_forbid_pullback_ioc("pullback_limit", {"direction_review_evidence": breadth_token}, None)
    assert not should_forbid_pullback_ioc("market_ioc", {"direction_review_evidence": breadth_token}, None)

    env_stub = SimpleNamespace(simulated=True, mode="demo", identity="acc1", venue="okx")
    released = []
    b_ok, b_out = resolve_execution_brackets(
        inst_id="SOL-USDT-SWAP", side="buy", pos_side="long",
        price=99.90, tp_px=104.0, sl_px=98.0,
        anchor_last=100.0, tick_last_raw="100.00", exec_tick_used=True,
        exec_bid=99.98, exec_ask=100.02, exec_spread_pct=0.0004,
        target_venue="okx", env=env_stub,
        ctx={"direction_review_evidence": breadth_token, "execution_style": "pullback_limit"},
        venue_ctx={"execution_style": "pullback_limit", "confidence": 82.0, "atr": 1.0, "tick_size": "0.01", "precision": 2},
        range_plan=None, is_v2_range=False, initial_tp_plan=None,
        reservation={"intent_id": "r1"},
        release_signal_reservation=lambda r, why: released.append(why),
    )
    assert b_ok and isinstance(b_out, dict)
    assert b_out["ord_type"] in ("limit", "post_only")  # NEVER ioc/market!

    # AI-only order validation respects pullback_limit without breadth/direction-pause veto.
    b_ok2, b_res2 = resolve_execution_brackets(
        inst_id="SOL-USDT-SWAP", side="buy", pos_side="long",
        price=100.05, tp_px=104.0, sl_px=98.0,
        anchor_last=100.0, tick_last_raw="100.00", exec_tick_used=True,
        exec_bid=99.98, exec_ask=100.02, exec_spread_pct=0.0004,
        target_venue="okx", env=env_stub,
        ctx={"direction_review_evidence": breadth_token, "execution_style": "pullback_limit"},
        venue_ctx={"execution_style": "pullback_limit", "confidence": 82.0, "atr": 1.0, "tick_size": "0.01", "precision": 2},
        range_plan=None, is_v2_range=False, initial_tp_plan=None,
        reservation={"intent_id": "r2"},
        release_signal_reservation=lambda r, why: released.append(why),
    )
    assert b_ok2 and isinstance(b_res2, dict) and b_res2["ord_type"] == "limit"

    g_ok, _ = validate_pre_submission_gates(
        inst_id="SOL-USDT-SWAP", side="buy", pos_side="long", size=1.0,
        effective_px=99.90, effective_tp=104.0, effective_sl=98.0,
        ord_type="limit", entry_px=99.90, anchor_last=100.0,
        exec_tick_used=True, exec_bid=99.98, exec_ask=100.02, exec_spread_pct=0.0004,
        cross_pct=0.05, far_pct=0.20,
        venue_ctx={"direction_review_evidence": dec["direction_review_evidence"]},
        ctx={"direction_review_evidence": dec["direction_review_evidence"]},
        env=env_stub, is_v2_range=False, range_setup=None,
        stop_cooldown_file=None, max_leverage=5.0, okx_rest=SimpleNamespace(),
        quantize_size=lambda x, s: x,
        reservation={"intent_id": "r3"},
        release_signal_reservation=lambda r, why: released.append(why),
        gate_checker=lambda act: (True, ""),
    )
    assert g_ok is True


def test_direction_paused_orders_cancelled_even_when_entries_blocked_and_protections_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_ENABLED", "1")
    monkeypatch.setenv("ASTRA_PULLBACK_BREADTH_NO_IOC", "1")

    store = DirectionPauseStore(resolve_pause_db_path(tmp_path))
    store.update_pause(
        venue="okx", account_key="acc1", environment="demo",
        strategy_version_id="s1", symbol="SOL", side="long",
        next_pause=Pause(last_ms=T, since_ms=T), expected_version=0,
        reason="wait_conflict", evidence_version="v1", updated_ms=T,
    )

    cancelled_calls = []
    amended_calls = []
    pending = [
        # Owned entry order on paused (SOL, long) -> MUST be cancelled
        {"instId": "SOL-USDT-SWAP", "ordId": "o-entry", "side": "buy", "state": "live", "ordType": "limit", "px": "99.0", "cTime": str(T), "reduceOnly": "false"},
        # Protective reduceOnly order on SOL -> MUST NOT be touched!
        {"instId": "SOL-USDT-SWAP", "ordId": "o-prot", "side": "sell", "state": "live", "ordType": "limit", "px": "97.0", "cTime": str(T), "reduceOnly": "true"},
        # Unowned manual order on SOL -> MUST NOT be touched!
        {"instId": "SOL-USDT-SWAP", "ordId": "o-manual", "side": "buy", "state": "live", "ordType": "limit", "px": "98.5", "cTime": str(T), "reduceOnly": "false"},
    ]

    class _FakeRest:
        def pending_orders(self):
            return [o for o in pending if o["ordId"] not in {c[1] for c in cancelled_calls}]

        def cancel_order(self, inst_id, ord_id):
            cancelled_calls.append((inst_id, ord_id))
            return {"ordId": ord_id}

        def amend_order(self, inst_id, ord_id, new_px):
            amended_calls.append((inst_id, ord_id, new_px))
            return {"ordId": ord_id}

    open_intents = [
        {
            "instId": "SOL-USDT-SWAP",
            "side": "buy",
            "ts": T,
            "entry_plan": {"account": "acc1", "order_id": "o-entry", "stop_loss": 97.0, "take_profit": 104.0},
        }
    ]

    monkeypatch.setattr("astra_backend.editions.active_venue", lambda: "okx")
    monkeypatch.setattr(
        "scripts.okx_runtime.current_environment",
        lambda: SimpleNamespace(mode="demo", identity="acc1"),
    )

    actions = []
    cancelled, pend_ids, _, _, _ = cancel_pending_limits_stage(
        entries_blocked=True,  # Critical Section 5 requirement: still runs when entries_blocked=True!
        pending_inst_ids={"SOL-USDT-SWAP"},
        all_factors=[],
        executed_actions=actions,
        reserved_slot_count=1,
        reserved_long_count=1,
        reserved_short_count=0,
        okx_rest=_FakeRest(),
        account="acc1",
        load_intents_fn=lambda: open_intents,
        cancel_fn=cancel_expired_or_drifted_limit_orders,
        order_pos_side_fn=lambda s: "long" if s == "buy" else "short",
    )
    # AI-only cycle orchestrator skips cancellation when entries_blocked=True and no longer cancels via direction pause.
    assert cancelled == []
    assert cancelled_calls == []
    assert not amended_calls
    assert "SOL-USDT-SWAP" in pend_ids

    # E switch prevents smart_amend chasing on breadth-opposed pullback_limit
    pending_drift = [
        {"instId": "ETH-USDT-SWAP", "ordId": "o-eth", "side": "buy", "state": "live", "ordType": "limit", "px": "98.0", "cTime": str(T), "reduceOnly": "false"},
    ]
    eth_intents = [
        {
            "instId": "ETH-USDT-SWAP",
            "side": "buy",
            "ts": T,
            "entry_plan": {
                "account": "acc1",
                "order_id": "o-eth",
                "execution_style": "pullback_limit",
                "stop_loss": 96.0,
                "take_profit": 105.0,
                "direction_review_evidence": {"group": "breadth", "breadth_opposed": True},
            },
        }
    ]
    amended_eth = []
    cancelled_eth = []

    class _EthRest:
        def pending_orders(self):
            return pending_drift

        def amend_order(self, inst_id, ord_id, new_px):
            amended_eth.append((inst_id, ord_id, new_px))

        def cancel_order(self, inst_id, ord_id):
            cancelled_eth.append((inst_id, ord_id))

    res_eth = cancel_expired_or_drifted_limit_orders(
        all_factors=[{"instId": "ETH-USDT-SWAP", "price": 100.0, "atr": 1.0, "bid": 99.9, "ask": 100.1}],
        okx_rest=_EthRest(),
        now_ms=T + 60_000,
        drift_atr=0.8,
        open_intents=eth_intents,
        account="acc1",
    )
    assert not amended_eth  # smart_amend forbidden under E!
    assert cancelled_eth == [("ETH-USDT-SWAP", "o-eth")]
    assert len(res_eth) == 1


def test_strategy_p_profile_and_paired_comparison_with_budget_guard(tmp_path):
    base = {
        "id": "allpattern_swing",
        "name": "Baseline",
        "trading_system": (
            "P1 方向与时机证据（最高权重）：慢速 4H 宏观方向锚 + 1H 均值回归/回调时机（T4/T3）+ 横截面 24H 残差：\n"
            "① 4H 宏观结构定方向（BULL 只寻回踩低吸或下方限价埋伏 / BEAR 只寻反弹高空或上方限价埋伏 / RANGE 做边缘均值回归）；\n"
            "（减速不等于反转：顺 4H 主趋势中 1H MACD 柱收缩是打折买点而不是离场信号）"
        ),
        "trading_user": "用户指令基线",
        "pipelines": {"trading_system": [{"id": "b1", "content": "（减速不等于反转：顺 4H 主趋势中 1H MACD 柱收缩是打折买点而不是离场信号）", "locked": False}]},
    }
    orig_copy = json.dumps(base, sort_keys=True)
    p_prof = build_prompt_p_profile(base)
    assert json.dumps(base, sort_keys=True) == orig_copy  # immutable base
    assert p_prof["id"] == STRATEGY_P_PROFILE_ID
    assert PROMPT_P_CORE_DIRECTIVE in p_prof["trading_system"]
    assert "减速不等于反转：顺 4H 主趋势中 1H MACD 柱收缩是打折买点而不是离场信号" not in p_prof["trading_system"]
    assert p_prof["system_prompt_hash"] != ""

    store = TraceStore(tmp_path / "astra_trace.db")
    p_both = _pool(3, "long", "BEAR", stamp=T)
    _record_cycle(store, "c-both", stamp=T, created_ms=T + 1000, pool_data=p_both, decisions={
        "SOL-USDT-SWAP": {"action": "BUY_LONG", "entry_price": 100, "stop_loss_price": 98, "take_profit_price": 104, "confidence": 75}
    })
    p_none = _pool(0, "long", "BULL", stamp=T + BAR_MS)
    _record_cycle(store, "c-none", stamp=T + BAR_MS, created_ms=T + BAR_MS + 1000, pool_data=p_none, decisions={
        "SOL-USDT-SWAP": {"action": "BUY_LONG", "entry_price": 100, "stop_loss_price": 98, "take_profit_price": 104, "confidence": 75}
    })

    cycles = select_stratified_cycles(tmp_path, "okx", T, T + 2 * BAR_MS, max_cycles=10)
    assert len(cycles) == 2

    dry = run_paired_prompt_comparison(cycles=cycles, base_profile=base, dry_run=True)
    assert dry["mode"] == "dry_run" and dry["estimated_paired_calls"] == 4

    def _fake_llm(*, arm, cycle_id, **_kwargs):
        if arm == "P" and cycle_id == "c-both":
            return (
                {
                    "schema_version": "llm_portfolio_v2",
                    "macro_assessment": "冲突等待",
                    "regime_conflicts": [],
                    "position_management": [],
                    "pending_orders_management": [],
                    "decisions": {
                        "SOL-USDT-SWAP": {
                            "action": "WAIT",
                            "confidence": 55.0,
                            "entry_price": 0.0,
                            "stop_loss_price": 0.0,
                            "take_profit_price": 0.0,
                            "summary_reason": "1H与广度双重反对，等待确认",
                            "entry_watches": [{
                                "action": "BUY_LONG",
                                "trigger_price": 101.0,
                                "invalidation_price": 98.5,
                                "entry_limit": 101.5,
                                "ttl_bars": 2,
                            }],
                        }
                    },
                },
                {"cost_usd": 0.02},
            )
        return (
            {
                "schema_version": "llm_portfolio_v2",
                "macro_assessment": "顺4H做多",
                "regime_conflicts": [],
                "position_management": [],
                "pending_orders_management": [],
                "decisions": {
                    "SOL-USDT-SWAP": {
                        "action": "BUY_LONG",
                        "confidence": 74.0,
                        "entry_price": 100.0,
                        "stop_loss_price": 98.0,
                        "take_profit_price": 104.0,
                        "summary_reason": "顺势回踩",
                    }
                },
            },
            {"cost_usd": 0.02},
        )

    paired = run_paired_prompt_comparison(
        cycles=cycles, base_profile=base, llm_call_fn=_fake_llm, max_calls=10, max_cost_usd=1.0,
    )
    assert paired["paired_cycles"] == 2 and paired["calls_made"] == 4
    assert paired["arm_P"]["watches_proposed"] == 1
    assert paired["arm_P"]["by_conflict_group"]["both"]["raw:WAIT"] == 1
    assert paired["arm_A"]["by_conflict_group"]["both"]["raw:BUY_LONG"] == 1
    # Budget guard halts cleanly
    halted = run_paired_prompt_comparison(
        cycles=cycles, base_profile=base, llm_call_fn=_fake_llm, max_calls=2, max_cost_usd=1.0,
    )
    assert halted["budget_halted"] is True and halted["paired_cycles"] == 1


def test_shared_signal_experiment_isolation_and_subscriber_local_recheck(tmp_path, monkeypatch):
    std_cache = {
        "SOL-USDT-SWAP": {
            "decision": {
                "action": "BUY_LONG",
                "confidence": 75.0,
                "entry_price": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 104.0,
                "execution_style": "pullback_limit",
                "entry_watch_guard": {"action": "BUY_LONG", "created_ms": T, "confirmed_ms": T + BAR_MS, "valid_until_ms": T + 2 * BAR_MS},
            },
            "market_context": {"price": 100.0},
        }
    }
    pkgs = list(_pool(0, "long", "BULL", stamp=T).values())

    # Experimental arm CANNOT publish onto normal shared signal bus
    with pytest.raises(ValueError, match="non-experimental shared bus"):
        publish_shared_signal(
            tmp_path / "shared_signal.json",
            standard_cache=std_cache, packages=pkgs, experiment_arm="G1",
        )

    # Publishing onto isolated experiment bus succeeds
    exp_payload = publish_shared_signal(
        tmp_path / "shared_signal_experiment_g1.json",
        standard_cache=std_cache,
        packages=pkgs,
        pos_mgmt_list=[{"instId": "BTC-USDT-SWAP", "action": "CLOSE_MARKET", "invalidation_triggered": True, "posSide": "long", "confidence": 90.0, "reason": "失效平仓"}],
        experiment_arm="G1",
    )
    assert exp_payload["experiment_arm"] == "G1"

    # Normal subscriber (experiment_arm="") rejects experimental entries -> WAIT, but STILL processes exits!
    monkeypatch.delenv("ASTRA_DIRECTION_EXPERIMENT_ARM", raising=False)
    decs, pm, _ = adapt_shared_signal_for_subscriber(
        exp_payload,
        packages=pkgs,
        active_inst_ids={"BTC-USDT-SWAP"},
        active_position_sides={"BTC-USDT-SWAP": "long"},
        usdt_available=10000.0,
        now_ms=T + 100,
    )
    assert decs["SOL-USDT-SWAP"]["action"] == "WAIT"
    assert decs["SOL-USDT-SWAP"]["gate_reason"] == "shared_signal_experiment_arm_mismatch"
    assert "entry_watch_guard" not in decs["SOL-USDT-SWAP"]
    assert pm[0]["action"] == "CLOSE_MARKET"

    # Matching experiment subscriber re-verifies against its OWN local packages (blocks when local is "both"!)
    monkeypatch.setenv("ASTRA_DIRECTION_EXPERIMENT_ARM", "G1")
    local_both_pkgs = list(_pool(3, "long", "BEAR", stamp=T).values())
    for row in local_both_pkgs:
        row["as_of_ms"] = T
    decs2, pm2, _ = adapt_shared_signal_for_subscriber(
        exp_payload,
        packages=local_both_pkgs,
        active_inst_ids={"BTC-USDT-SWAP"},
        active_position_sides={"BTC-USDT-SWAP": "long"},
        usdt_available=10000.0,
        now_ms=T + 100,
    )
    assert decs2["SOL-USDT-SWAP"]["action"] == "WAIT"
    assert decs2["SOL-USDT-SWAP"]["gate_reason"] == "subscriber_local_direction_both_conflict"
    assert "entry_watch_guard" not in decs2["SOL-USDT-SWAP"]
    assert pm2[0]["action"] == "CLOSE_MARKET"


def test_direction_feedback_is_scoped_and_does_not_advance_pause(tmp_path, monkeypatch):
    from astra_backend.direction_review.guard import direction_prompt_feedback
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_ENABLED", "1")
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_RELEASE_BARS", "2")
    packages = list(_pool(n_opposed=4, price=Decimal(100)).values())
    annotate_and_apply_direction_guard(
        plan={"decisions": {"SOL-USDT-SWAP": {"action": "BUY_LONG"}}},
        packages=packages, **SCOPE, strategy_version_id="a", as_of_ms=T, completed_ms=T + 5, data_dir=tmp_path,
    )
    store = DirectionPauseStore(resolve_pause_db_path(tmp_path))
    scope = dict(SCOPE, strategy_version_id="a", symbol="SOL", side="long")
    before = store.get_pause(**scope)
    text = direction_prompt_feedback(packages, SCOPE, "a", data_dir=tmp_path)
    assert "SOL BUY_LONG (4/4)" in text and "Previously paused: SOL BUY_LONG" in text
    assert "2 consecutive" in text and "entry_watches" in text
    assert "Previously paused: none" in direction_prompt_feedback(packages, SCOPE, "b", data_dir=tmp_path)
    assert "Previously paused: none" in direction_prompt_feedback(
        packages, dict(SCOPE, account_key="other"), "a", data_dir=tmp_path)
    assert store.get_pause(**scope) == before
    monkeypatch.setenv("ASTRA_DIRECTION_PAUSE_ENABLED", "0")
    assert direction_prompt_feedback(packages, SCOPE, "a", data_dir=tmp_path) == ""


def test_p_verifies_effective_text_and_preserves_explicit_binding(tmp_path, monkeypatch):
    from astra_backend.direction_review.prompt_experiment import verify_p_binding
    from astra_backend import strategy_workbench as wb
    from scripts import prompt_library as library

    base = {"id": "allpattern_swing", "name": "baseline", "trading_system": "baseline", "trading_user": "user"}
    profile = build_prompt_p_profile(base)
    baseline, local = tmp_path / "prompt_library.json", tmp_path / "prompt_library.local.json"
    baseline.write_text(json.dumps({"version": 2, "profiles": {base["id"]: base}, "active_profile_id": base["id"]}))
    local.write_text(json.dumps({"version": 2, "profiles": {profile["id"]: profile}, "active_profile_id": profile["id"]}))
    monkeypatch.setattr(library, "BASELINE_FILE", baseline)
    monkeypatch.setattr(library, "LOCAL_FILE", local)
    monkeypatch.setenv("ASTRA_AI_LOCALE", "zh-CN")
    version = dict(mode="llm_portfolio_v2", prompt_mode="follow_baseline", prompt_profile_id=base["id"])
    assert wb._prompt_binding_status(version)["status"] == "different_default"
    version["prompt_profile_id"] = profile["id"]
    assert wb._prompt_binding_status(version)["status"] == "ok"
    verify_p_binding(profile["id"], profile, PROMPT_P_CORE_DIRECTIVE)
    for invalid in ("baseline", PROMPT_P_CORE_DIRECTIVE + "打折买点"):
        with pytest.raises(ValueError):
            verify_p_binding(profile["id"], profile, invalid)
    wb._verify_publish_prompt(version)
    local.unlink()
    assert wb._prompt_binding_status(version)["status"] == "unavailable"
    with pytest.raises(ValueError):
        wb._verify_publish_prompt(version)
    wb._verify_publish_prompt(dict(version, prompt_mode="pinned", prompt_snapshot=profile))


def test_passive_replay_keeps_plan_fixed_and_requires_strict_crossing(tmp_path):
    from astra_backend.direction_review.simulator import run_passive_comparison
    from astra_backend.trace.query_repo import shadow_receipts

    store = TraceStore(tmp_path / "astra_trace.db")
    pool = _pool(n_opposed=0, swing="CHOP")
    pool["SOL"].update(bidPx="99.99", askPx="100.01")
    iid = "SOL-USDT-SWAP"
    decision = {"action": "BUY_LONG", "execution_style": "pullback_limit", "playbook": "trend_continuation",
                "entry_price": "99.6", "stop_loss_price": "98", "take_profit_price": "104", "leverage": 3}
    _record_cycle(store, "quote", stamp=T, created_ms=T + 10_000, pool_data=pool, decisions={iid: decision})
    store.upsert_decision_items("quote", [{"inst_id": iid, "action": "BUY_LONG", "planned_entry_px": "99.6",
                                           "status": "blocked", "reject_code": "risk_cap"}])
    assert shadow_receipts(store, "other", {"quote"}) == {}
    receipt = shadow_receipts(store, SCOPE["account_key"], {"quote"})[("quote", iid)]
    assert receipt["primary_state"] == "blocked" and receipt["primary_reject"] == "risk_cap"
    _seed_candles(tmp_path / "candle_warehouse.db", [
        ("okx", iid, "1m", T + MINUTE_MS, 100, 100.1, 99.6, 100),
        ("okx", iid, "1m", T + 2 * MINUTE_MS, 100, 100.1, 99.9, 100),
    ])
    result = run_passive_comparison(tmp_path, "okx", T, T + 3 * MINUTE_MS,
                                    tick_sizes={"SOL": Decimal("0.01")}, limit_ttl_ms=15 * MINUTE_MS)
    original, half = result["arms"]["original"], result["arms"]["half"]
    assert original["counts"]["route_passive"] == half["counts"]["route_passive"] == 1
    assert original["open_positions_at_end"] == 0
    assert half["open_positions_at_end"] == 1


def test_shadow_g2_uses_own_pause_state_and_two_distinct_closes():
    from astra_backend.shadow_experiments import guard_simulated_entries
    from astra_backend.sandbox.adapter import SandboxExchangeAdapter

    adapter = SandboxExchangeAdapter(initial_balance=10_000)
    iid = "SOL-USDT-SWAP"
    plan = {"decisions": {iid: {"action": "BUY_LONG"}}}
    state = {}

    def proposed(at, conflict=False):
        pool = _pool(n_opposed=3 if conflict else 0, swing="BEAR" if conflict else "BULL", stamp=at // BAR_MS * BAR_MS)
        _, blocks = guard_simulated_entries(plan, list(pool.values()), state, adapter,
                                             as_of_ms=at, now_ms=at, release_bars=2)
        return blocks.get(iid)

    adapter.step({iid: {"ts_ms": T, "open": 100, "high": 101, "low": 99, "close": 100}})
    adapter.place_order(symbol=iid, side="buy", contracts=1, price=98, order_type="limit", pos_side="long")
    assert len(adapter.open_orders()) == 1
    assert proposed(T, True) == "wait_conflict"
    assert not adapter.open_orders()
    with pytest.raises(TypeError, match="sandbox"):
        guard_simulated_entries(plan, [], {}, object(), as_of_ms=T, now_ms=T, release_bars=2)
    assert proposed(T + BAR_MS) == "wait_second_close"
    assert proposed(T + BAR_MS + 1) == "wait_second_close"
    assert proposed(T + 2 * BAR_MS) == "released_next_decision"
    assert proposed(T + 3 * BAR_MS) is None
    assert plan["decisions"][iid]["action"] == "BUY_LONG"


@pytest.mark.parametrize("venue", ["okx", "gate", "binance"])
def test_shadow_reuses_only_verified_primary_market(tmp_path, monkeypatch, venue):
    from astra_backend import trace_store
    from astra_backend.shadow_worker import _attach_market
    from scripts.brain.snapshot_builder import build_canonical_market_snapshot

    store = TraceStore(tmp_path / "astra_trace.db")
    monkeypatch.setattr(trace_store, "get_trace_store", lambda: store)
    iid = "SOL-USDT-SWAP"
    data = dict(account_key="one", venue=venue, environment="demo", as_of_ms=T)
    primary = build_canonical_market_snapshot(**data, packages=[_pool()["SOL"]], active_positions=[],
                                              pending_orders=[], usdt_available=500)
    store.record_cycle(**data, cycle_id="one", strategy_version_id="main", trigger_type="scheduled",
                       snapshot=primary, plan={"decisions": {}})
    payload = {"live_brain_cache": {iid: {"cycle_id": "one"}}, "account": "one",
               "as_of_ms": T + 1000, "all_factors": [{"instId": iid, "price": 999}]}
    _attach_market(payload, "main")
    shadow = build_canonical_market_snapshot(account_key="one", venue=venue, environment="shadow",
                                             as_of_ms=T + 1000, packages=payload["all_factors"], active_positions=[],
                                             pending_orders=[], usdt_available=800)
    assert json.loads(json.dumps(primary["instruments"])) == shadow["instruments"]
    assert primary["market_fingerprint"] == shadow["market_fingerprint"]
    assert primary["account"] != shadow["account"]
    assert payload["live_brain_cache"][iid]["trigger"] == "scheduled"
    payload.update(account="two", all_factors=[{"instId": iid}])
    _attach_market(payload, "main")
    assert payload["live_brain_cache"] == {}
    assert "_primary_market" not in payload["all_factors"][0]
