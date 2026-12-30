"""Tests for Task 10: Zero-leakage forward shadow Pure-AI counterfactual ledger & review gate integration."""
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
from astra_backend.policy.io import _atomic_write_json
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.shadow_runner import get_shadow_report, start_shadow_session, step_shadow_for_account
from astra_backend.strategy_models import ONLINE_STRATEGY_MODE, OnlineStrategyDraft
from astra_backend.strategy_replay import _ms
from astra_backend.strategy_review import strategy_review
from astra_backend.strategy_workbench import freeze_draft, save_version
from scripts import instrument_pool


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


def test_task10_forward_shadow_tracks_early_exit_reduce_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:fwd_shadow"
    other_account = f"{edition.venue}:demo:other_acct"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(OnlineStrategyDraft(name="Pure AI Forward Shadow", cadence_minutes=60)))
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    start_shadow_session(account, ver["id"], venue=edition.venue, initial_equity=10_000.0)

    t0 = _ms(date(2026, 6, 1))
    # Cycle 1: Pure-AI shadow LLM fails closed -> increments fail_closed_error_count
    def fail_llm(**_kw):
        raise TimeoutError("simulated upstream timeout")

    step_shadow_for_account(
        account,
        all_factors=[{"instId": symbol, "name": "BTC", "price": 100.0, "high": 101.0, "low": 99.0, "open": 100.0}],
        as_of_ms=t0,
        warehouse=wh,
        llm_call_fn=fail_llm,
    )
    rep1 = get_shadow_report(account)
    assert rep1 is not None
    assert rep1["forward_ai_attribution"]["evidence_type"] == "forward_shadow_zero_leakage"
    assert rep1["forward_ai_attribution"]["fail_closed_error_count"] == 1
    assert get_shadow_report(other_account) is None

    # Direct counterfactual ledger test for Pure-AI early_exit + reduce settlement
    ledger = empty_counterfactual_ledger()
    ledger = record_ai_interventions(
        ledger,
        [
            {"kind": "early_exit", "inst_id": symbol, "side": "long", "entry_price": 100.0, "sl_price": 95.0, "tp_price": 110.0, "reason": "exit"},
            {"kind": "reduce", "inst_id": symbol, "side": "short", "entry_price": 100.0, "sl_price": 105.0, "tp_price": 90.0, "reason": "trim"},
        ],
        equity_usdt=10_000.0, risk_ratio=0.015, now_ms=t0,
    )
    assert len(ledger["open_tracks"]) == 2

    # Price drops to 94: long early_exit avoided SL loss (+), short reduce missed drop (-)
    ledger = step_counterfactual_ledger(
        ledger,
        {"BTC": {"open": 99.0, "high": 100.0, "low": 89.0, "close": 90.0}},
        now_ms=t0 + 3_600_000,
    )
    summary = summarize_forward_counterfactual_ledger(ledger, {"estimated_cost_usd_str": "0.020000"})
    assert summary["settled_tracks_count"] == 2
    assert summary["early_exit_count"] == 1
    assert summary["reduce_count"] == 1
    assert Decimal(summary["early_exit_net_impact_usdt"]) > Decimal("0")

    # Read-only HTTP endpoint returns forward_ai_attribution cleanly
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_admin_header", lambda **_kw: {"username": "viewer", "role": "admin"})
    monkeypatch.setattr(wb_router, "account_key", lambda: account)
    client = TestClient(app_mod.app)
    resp = client.get("/api/v1/admin/strategy-workbench/shadow/ai-attribution")
    assert resp.status_code == 200
    body = resp.json()
    assert body["account_scope"] == account
    assert body["forward_ai_attribution"]["fail_closed_error_count"] == 1
    assert "api_key" not in str(body)


def test_task10_negative_forward_ai_attribution_triggers_review_gate_gap(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:neg_fwd"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    ver = save_version(freeze_draft(OnlineStrategyDraft(name="AI Negative Fwd", cadence_minutes=60)))
    assert ver["mode"] == ONLINE_STRATEGY_MODE
    ledger = empty_counterfactual_ledger()
    t0 = _ms(date(2026, 7, 1))
    for i in range(5):
        ts = t0 + i * 7_200_000
        ledger = record_ai_interventions(
            ledger,
            [{
                "kind": "early_exit", "inst_id": symbol, "side": "long",
                "entry_price": 100.0, "sl_price": 95.0, "tp_price": 110.0, "reason": "premature_exit",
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
    assert summary["early_exit_count"] == 5
    assert Decimal(summary["net_ai_value_usdt"]) < Decimal("0")
    assert summary["negative_ai_warning"] is True

    from astra_backend import shadow_runner as sr

    start_shadow_session(account, ver["id"], venue=edition.venue)
    path = sr._account_state_path(account)
    sess = sr._read_session(path)
    sess["cycles_evaluated"] = 10
    sess["last_step_at_ms"] = t0 + 50_000_000
    sess["ai_counterfactual_ledger"] = ledger
    sess["token_usage"]["estimated_cost_usd_str"] = "1.250000"
    _atomic_write_json(path, sess)

    rev = strategy_review(account, ver["id"], None)
    assert "forward_ai_negative_net_value" in rev["gaps"]
    assert rev["shadow"]["forward_ai_attribution"]["negative_ai_warning"] is True
    assert rev["shadow"]["forward_ai_attribution"]["evidence_type"] == "forward_shadow_zero_leakage"
