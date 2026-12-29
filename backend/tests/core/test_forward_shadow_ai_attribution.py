"""Tests for Task 10: Zero-leakage forward shadow AI counterfactual ledger & review gate integration."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from astra_backend import app as app_mod
from astra_backend import llm_manager
from astra_backend import strategy_workbench as wb
from astra_backend.attribution.forward_shadow import (
    empty_counterfactual_ledger,
    record_ai_interventions,
    step_counterfactual_ledger,
    summarize_forward_counterfactual_ledger,
)
from astra_backend.editions import get_edition
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.shadow_runner import get_shadow_report, start_shadow_session, step_shadow_for_account
from astra_backend.strategy_replay import _ms
from astra_backend.strategy_review import strategy_review
from astra_backend.strategy_workbench import StrategyDraft, freeze_draft, save_version
from scripts import instrument_pool
from scripts.factors import strategy_rules
from scripts.factors.opportunity_bundle import OpportunityBundle, OpportunityCandidate


def _stub_offline_llm(monkeypatch) -> None:
    rt = {
        "model": "deepseek-chat",
        "api_key": "offline-secret",
        "provider_id": "offline",
        "base_url": "https://offline.invalid",
        "reasoning_effort": "low",
        "api_format": "openai_chat",
    }
    monkeypatch.setattr(llm_manager, "get_active_llm_runtime", lambda: dict(rt))
    monkeypatch.setattr(llm_manager, "resolve_model_runtime", lambda _m: dict(rt))


def test_task10_forward_shadow_tracks_tp_fp_fail_closed_and_persists_across_steps(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:fwd_shadow"
    other_account = f"{edition.venue}:demo:other_acct"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Forward Shadow", mode="candidate_portfolio_v3",
        cadence_minutes=60, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    start_shadow_session(account, ver["id"], venue=edition.venue, initial_equity=10_000.0)

    def emit_candidate(px: float, as_of_ms: int):
        def _fake_bundle(packages, **_kw):
            cand = OpportunityCandidate(
                candidate_id=f"cand-{as_of_ms}",
                inst_id=symbol,
                name="BTC",
                playbook="trend_breakout_4h",
                direction="LONG",
                timeframe="4H",
                structure_state="BREAKOUT",
                entry_price=px,
                invalidation_price=px * 0.95,
                target_price=px * 1.10,
                hold_horizon_hours=48,
                expected_gross_edge_bps=140.0,
                expected_net_edge_bps=120.0,
                net_rr_after_cost=2.0,
                confidence=84.0,
            )
            return OpportunityBundle(as_of_ms=as_of_ms, candidates=[cand], shadow_candidates=[], reevals=[], btc_ret_14d_pct=3.0)

        return _fake_bundle

    t0 = _ms(date(2026, 6, 1))
    # Cycle 1: AI vetoes candidate at 100 (SL=95, TP=110) -> opens 1 counterfactual track
    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool_bundle", emit_candidate(100.0, t0))
    step_shadow_for_account(
        account,
        all_factors=[{"instId": symbol, "name": "BTC", "price": 100.0, "high": 101.0, "low": 99.0, "open": 100.0}],
        as_of_ms=t0,
        warehouse=wh,
        llm_call_fn=lambda **_kw: (
            {"macro_assessment": "risky", "veto_reviews": {symbol: {"verdict": "VETO", "summary_reason": "trap"}}},
            {"prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580, "cost_usd": 0.01},
        ),
    )
    rep1 = get_shadow_report(account)
    fwd1 = rep1["forward_ai_attribution"]
    assert fwd1["evidence_type"] == "forward_shadow_zero_leakage"
    assert fwd1["open_tracks_count"] == 1
    assert fwd1["settled_tracks_count"] == 0
    assert rep1["open_positions"] == []  # Veto blocked entry; zero real/virtual position opened

    # Cycle 2 (reloaded from disk): price drops to 94 (hits SL=95) -> settles as TP avoided loss!
    # Meanwhile cycle 2 emits a new candidate at 94 which AI vetoes again (SL=89.3, TP=103.4)
    t1 = t0 + 3_600_000
    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool_bundle", emit_candidate(94.0, t1))
    step_shadow_for_account(
        account,
        all_factors=[{"instId": symbol, "name": "BTC", "price": 94.0, "high": 99.0, "low": 93.5, "open": 98.0}],
        as_of_ms=t1,
        warehouse=wh,
        llm_call_fn=lambda **_kw: (
            {"macro_assessment": "cautious", "veto_reviews": {symbol: {"verdict": "VETO", "summary_reason": "bear"}}},
            {"prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580, "cost_usd": 0.01},
        ),
    )
    rep2 = get_shadow_report(account)
    fwd2 = rep2["forward_ai_attribution"]
    assert fwd2["settled_tracks_count"] == 1
    assert fwd2["veto_tp_avoided_loss_count"] == 1
    assert Decimal(fwd2["veto_tp_avoided_loss_usdt"]) > Decimal("0")
    assert Decimal(fwd2["net_ai_value_usdt"]) > Decimal("0")
    assert fwd2["open_tracks_count"] == 1  # second veto track now open

    # Cycle 3: price surges to 105 (hits TP=103.4 of second veto) -> settles as FP missed profit!
    # Also simulate LLM TimeoutError on cycle 3 -> must record fail_closed_error, NOT veto!
    t2 = t1 + 3_600_000
    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool_bundle", emit_candidate(105.0, t2))

    def fail_llm(**_kw):
        raise TimeoutError("simulated upstream timeout")

    step_shadow_for_account(
        account,
        all_factors=[{"instId": symbol, "name": "BTC", "price": 105.0, "high": 106.0, "low": 95.0, "open": 95.0}],
        as_of_ms=t2,
        warehouse=wh,
        llm_call_fn=fail_llm,
    )
    rep3 = get_shadow_report(account)
    fwd3 = rep3["forward_ai_attribution"]
    assert fwd3["settled_tracks_count"] == 2
    assert fwd3["veto_tp_avoided_loss_count"] == 1
    assert fwd3["veto_fp_missed_profit_count"] == 1
    assert fwd3["veto_precision_pct"] == 50.0
    assert fwd3["fail_closed_error_count"] == 1
    assert fwd3["open_tracks_count"] == 0

    # Cross-account isolation: other account sees no shadow attribution from account A
    assert get_shadow_report(other_account) is None

    # Read-only HTTP endpoint returns forward_ai_attribution cleanly
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_admin_header", lambda **_kw: {"username": "viewer", "role": "admin"})
    monkeypatch.setattr(wb_router, "account_key", lambda: account)
    client = TestClient(app_mod.app)
    resp = client.get("/api/v1/admin/strategy-workbench/shadow/ai-attribution")
    assert resp.status_code == 200
    body = resp.json()
    assert body["account_scope"] == account
    assert body["forward_ai_attribution"]["veto_precision_pct"] == 50.0
    assert "api_key" not in str(body)


def test_task10_negative_forward_ai_attribution_triggers_review_gate_gap(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:neg_fwd"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Negative Fwd", mode="candidate_portfolio_v3",
        cadence_minutes=60, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    # Simulate 5 settled FP vetoes (AI repeatedly blocked winning trades)
    ledger = empty_counterfactual_ledger()
    t0 = _ms(date(2026, 7, 1))
    for i in range(5):
        ts = t0 + i * 7_200_000
        ledger = record_ai_interventions(
            ledger,
            [{
                "kind": "veto", "inst_id": symbol, "side": "long", "playbook": "S4",
                "entry_price": 100.0, "sl_price": 95.0, "tp_price": 110.0, "reason": "false_alarm",
            }],
            equity_usdt=10_000.0, risk_ratio=0.015, now_ms=ts,
        )
        ledger = step_counterfactual_ledger(
            ledger,
            {"BTC": {"open": 100.0, "high": 112.0, "low": 99.0, "close": 111.0}},
            now_ms=ts + 3_600_000,
        )
    summary = summarize_forward_counterfactual_ledger(ledger, {"estimated_cost_usd_str": "1.250000"})
    assert summary["settled_tracks_count"] == 5
    assert summary["veto_fp_missed_profit_count"] == 5
    assert Decimal(summary["net_ai_value_usdt"]) < Decimal("0")
    assert summary["negative_ai_warning"] is True

    # Persist into shadow session and verify strategy_review flags forward_ai_negative_net_value
    from astra_backend import shadow_runner as sr

    start_shadow_session(account, ver["id"], venue=edition.venue)
    path = sr._account_state_path(account)
    sess = sr._read_session(path)
    sess["cycles_evaluated"] = 10
    sess["last_step_at_ms"] = t0 + 50_000_000
    sess["ai_counterfactual_ledger"] = ledger
    sess["token_usage"]["estimated_cost_usd_str"] = "1.250000"
    from astra_backend.policy.io import _atomic_write_json

    _atomic_write_json(path, sess)

    rev = strategy_review(account, ver["id"], None)
    assert "forward_ai_negative_net_value" in rev["gaps"]
    assert rev["shadow"]["forward_ai_attribution"]["negative_ai_warning"] is True
    assert rev["shadow"]["forward_ai_attribution"]["evidence_type"] == "forward_shadow_zero_leakage"
