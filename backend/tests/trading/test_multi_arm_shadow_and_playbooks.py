"""Milestone 4 regression suite: Multi-arm Shadow Runner, Playbook dynamic weights/DSR scoping, cross-venue funding & V3 pending cancels."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# 1. Multi-arm parallel Shadow Runner
# ---------------------------------------------------------------------------

def test_multi_arm_shadow_runner_steps_concurrent_arms_and_enforces_cap(tmp_path):
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
    from astra_backend.shadow_runner import (
        MAX_CONCURRENT_SHADOW_ARMS,
        get_shadow_arm_report,
        get_shadow_report,
        list_shadow_arms,
        start_shadow_arm,
        step_shadow_for_account,
        stop_shadow_arm,
    )

    state_dir = tmp_path / "shadow_runs"
    wh = MarketReplayWarehouse(tmp_path / "wh.db")
    v_a = {"id": "ver_a", "name": "Arm A Pure", "mode": "quant_pure", "cadence_minutes": 15}
    v_b = {"id": "ver_b", "name": "Arm B V3 Det", "mode": "candidate_portfolio_v3", "veto_mode": "deterministic", "cadence_minutes": 15}

    rep_a = start_shadow_arm("acct_multi", "ver_a", arm_id="arm_a", candidate_version=v_a, state_dir=state_dir)
    rep_b = start_shadow_arm("acct_multi", "ver_b", arm_id="arm_b", candidate_version=v_b, state_dir=state_dir)
    assert rep_a["arm_id"] == "arm_a" and rep_b["arm_id"] == "arm_b"

    factors = [{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 60000.0, "open": 59900.0, "high": 60100.0, "low": 59800.0}]
    step_out = step_shadow_for_account(
        "acct_multi",
        all_factors=factors,
        live_brain_cache={"BTC-USDT-SWAP": {"decision": {"action": "WAIT"}}},
        live_equity_usdt=10_000.0,
        as_of_ms=1_700_000_000_000,
        state_dir=state_dir,
        warehouse=wh,
    )
    assert step_out is not None
    assert len(step_out["arms"]) == 2
    assert {a["arm_id"] for a in step_out["arms"]} == {"arm_a", "arm_b"}
    assert all(a["cycles_evaluated"] == 1 for a in step_out["arms"])

    full_rep = get_shadow_report("acct_multi", state_dir=state_dir)
    assert full_rep is not None and len(full_rep["arms"]) == 2
    assert get_shadow_arm_report("acct_multi", "arm_a", state_dir=state_dir)["cycles_evaluated"] == 1

    # Enforce MAX_CONCURRENT_SHADOW_ARMS cap
    for idx in range(2, MAX_CONCURRENT_SHADOW_ARMS):
        start_shadow_arm("acct_multi", f"ver_{idx}", arm_id=f"arm_{idx}", candidate_version=v_a, state_dir=state_dir)
    with pytest.raises(ValueError, match="max concurrent shadow arms"):
        start_shadow_arm("acct_multi", "ver_over", arm_id="arm_over", candidate_version=v_a, state_dir=state_dir)

    stopped = stop_shadow_arm("acct_multi", "arm_b", state_dir=state_dir)
    assert stopped is not None and stopped["status"] == "stopped"
    arms = list_shadow_arms("acct_multi", state_dir=state_dir)
    assert any(a["arm_id"] == "arm_b" and a["status"] == "stopped" for a in arms)


# ---------------------------------------------------------------------------
# 2. Playbook per-playbook DSR/PBO scoping, gross_bps sign & dynamic weights
# ---------------------------------------------------------------------------

def test_playbook_registry_scoped_robustness_gross_sign_and_dynamic_weights(tmp_path):
    from astra_backend.playbook_registry import compute_playbook_scorecards, effective_playbook_policy

    # Layout expected by config_path(root, use_data_dir=False).parent -> root / "data"
    cfg_dir = tmp_path / "data"
    replays_dir = cfg_dir / "strategy_replays"
    replays_dir.mkdir(parents=True)
    replays_dir.joinpath("job1.json").write_text(json.dumps({
        "account_scope": "acct1",
        "status": "completed",
        "report": {
            "arms": [{
                "robustness": {"dsr": 0.20, "pbo": 0.70},  # poor global arm
                "by_playbook_robustness": {
                    "S4_DONCHIAN_BREAKOUT": {"trades": 20, "dsr": 0.88, "pbo": 0.12},
                    "S5_TREND_PULLBACK": {"trades": 15, "dsr": 0.30, "pbo": 0.65},
                },
            }]
        },
    }), encoding="utf-8")

    # Multi-arm shadow trade should also be picked up automatically by _load_shadow_trades
    arm_dir = cfg_dir / "shadow_runs" / "acct_slug" / "arms"
    arm_dir.mkdir(parents=True)
    arm_dir.joinpath("arm1.json").write_text(json.dumps({
        "account_key": "acct1",
        "adapter_state": {
            "trades": [{
                "playbook": "S4_DONCHIAN_BREAKOUT",
                "entry_price": 100.0,
                "contracts": 1.0,
                "ct_val": 1.0,
                "gross_pnl": 5.0,
                "net_pnl": 4.5,
            }]
        },
    }), encoding="utf-8")

    # Live trade with gross_pnl > 0 (+2.0) but net_pnl < 0 (-0.5 after fees) MUST yield positive gross_bps!
    live_rows = [{
        "inst_id": "BTC-USDT-SWAP",
        "entry_setup_type": "S4_DONCHIAN_BREAKOUT",
        "open_px": 100.0,
        "close_px": 102.0,
        "gross_pnl": 2.0,
        "net_pnl": -0.5,
    }]
    res = compute_playbook_scorecards(account_key="acct1", root=tmp_path, live_positions=live_rows)
    by_pb = {c["playbook"]: c for c in res["playbooks"]}
    assert by_pb["S4_DONCHIAN_BREAKOUT"]["latest_replay_dsr"] == pytest.approx(0.88)
    assert by_pb["S4_DONCHIAN_BREAKOUT"]["latest_replay_pbo"] == pytest.approx(0.12)
    assert by_pb["S5_TREND_PULLBACK"]["latest_replay_dsr"] == pytest.approx(0.30)
    other = compute_playbook_scorecards(account_key="acct2", root=tmp_path, live_positions=[])
    assert all(card["latest_replay_dsr"] is None for card in other["playbooks"])
    assert by_pb["S4_DONCHIAN_BREAKOUT"]["shadow_trades"] == 1
    assert by_pb["S4_DONCHIAN_BREAKOUT"]["mean_gross_bps"] > 0

    # Opt-in dynamic_weight_enabled scales risk_multiplier bounded in [0.5, 1.5]
    pol_static = effective_playbook_policy({"dynamic_weight_enabled": False}, root=tmp_path, dynamic_weights={"S4_DONCHIAN_BREAKOUT": 1.3})
    pol_dyn = effective_playbook_policy({"dynamic_weight_enabled": True}, root=tmp_path, dynamic_weights={"S4_DONCHIAN_BREAKOUT": 1.3})
    assert pol_static["S4_DONCHIAN_BREAKOUT"]["dynamic_weight_applied"] is False
    assert pol_dyn["S4_DONCHIAN_BREAKOUT"]["dynamic_weight_applied"] is True
    assert pol_dyn["S4_DONCHIAN_BREAKOUT"]["risk_multiplier"] > pol_static["S4_DONCHIAN_BREAKOUT"]["risk_multiplier"]


# ---------------------------------------------------------------------------
# 3. Cross-venue funding scheduler & snapshot persistence
# ---------------------------------------------------------------------------

def test_cross_venue_funding_job_registered_and_persists_snapshot(tmp_path):
    from astra_gateway.scheduler import JOBS
    from scripts.factors.cross_venue_funding import load_cross_venue_funding_map, refresh_cross_venue_funding_snapshot

    job = next((j for j in JOBS if j.name == "cross_venue_funding"), None)
    assert job is not None
    assert job.interval_seconds == 300
    assert job.script == "factors/cross_venue_funding.py"

    out_file = tmp_path / "cross_venue_funding.json"
    fake_payload = {
        "updated_utc": "2026-12-21T00:00:00Z",
        "symbols": {"BTC": {"spread_8h_bps": 2.5, "annualized_spread_pct": 27.38}},
        "errors": {},
    }
    with (
        patch("scripts.instrument_pool.load_instruments", return_value=[{"instId": "BTC-USDT-SWAP"}]),
        patch("scripts.factors.cross_venue_funding.collect_cross_venue_funding", return_value=fake_payload),
    ):
        refresh_cross_venue_funding_snapshot(output_path=out_file)
    loaded = load_cross_venue_funding_map(out_file)
    assert "BTC" in loaded and loaded["BTC"]["spread_8h_bps"] == pytest.approx(2.5)


# ---------------------------------------------------------------------------
# 4. V3 proactive pending order cancellation
# ---------------------------------------------------------------------------

def test_v3_pending_cancels_on_stale_closing_and_opposite_candidate():
    from astra_backend.execution.smart_amend import evaluate_v3_pending_cancels
    from scripts.factors.opportunity_bundle import OpportunityCandidate

    now_ms = 1_700_000_000_000
    cadence_ms = 3_600_000  # 1h => stale > 2h

    opp_cand = OpportunityCandidate(
        candidate_id="c_short",
        inst_id="ETH-USDT-SWAP",
        name="ETH",
        playbook="S4_DONCHIAN_BREAKOUT",
        direction="SELL_SHORT",
        timeframe="4H",
        structure_state="bear_break",
        entry_price=3000.0,
        invalidation_price=3100.0,
        target_price=2700.0,
        hold_horizon_hours=24.0,
        expected_gross_edge_bps=1000.0,
        expected_net_edge_bps=980.0,
        confidence=84.0,
    )
    pending = [
        {"instId": "BTC-USDT-SWAP", "ordId": "o_closing", "side": "buy", "cTime": str(now_ms - 60_000)},
        {"instId": "SOL-USDT-SWAP", "ordId": "o_stale", "side": "buy", "cTime": str(now_ms - 3 * cadence_ms)},
        {"instId": "ETH-USDT-SWAP", "ordId": "o_opp", "side": "buy", "cTime": str(now_ms - 60_000)},
        {"instId": "DOGE-USDT-SWAP", "ordId": "o_reduce", "side": "sell", "reduceOnly": "true", "cTime": str(now_ms - 5 * cadence_ms)},
        {"instId": "XRP-USDT-SWAP", "ordId": "o_fresh", "side": "buy", "cTime": str(now_ms - 60_000)},
    ]
    cancels = evaluate_v3_pending_cancels(
        pending_orders=pending,
        candidates=[opp_cand],
        closing_insts={"BTC-USDT-SWAP"},
        closing_bases={"BTC"},
        timestamp_ms=now_ms,
        cadence_ms=cadence_ms,
    )
    by_oid = {c["ordId"]: c for c in cancels}
    assert set(by_oid.keys()) == {"o_closing", "o_stale", "o_opp"}
    assert by_oid["o_closing"]["reason"] == "v3_symbol_closing_thesis_invalidated"
    assert by_oid["o_stale"]["reason"] == "v3_pending_order_stale_beyond_2x_cadence"
    assert by_oid["o_opp"]["reason"] == "v3_opposite_direction_candidate_active"
