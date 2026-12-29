"""Tests for live V3 forward AI counterfactual attribution ledger and runtime diagnostics surfacing."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

from astra_backend import strategy_workbench
from astra_backend.attribution import live_forward
from astra_backend.trace.post_publish_chain import build_runtime_diagnostics
from astra_backend.trace_store import TraceStore


@dataclass
class _FakeCand:
    candidate_id: str
    inst_id: str
    direction: str
    playbook: str
    entry_price: float
    invalidation_price: float
    target_price: float
    hold_horizon_hours: float = 24.0


@dataclass
class _FakeBundle:
    candidates: list[_FakeCand]
    reevals: list


def test_live_v3_forward_ledger_records_settles_and_isolates_accounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    cfg = tmp_path / "data" / "trading_settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(live_forward, "ROOT", tmp_path)
    monkeypatch.setattr(live_forward, "config_path", lambda _r=None, **_kw: cfg)
    monkeypatch.setattr(strategy_workbench, "ROOT", tmp_path)
    monkeypatch.setattr(strategy_workbench, "config_path", lambda _r=None, **_kw: cfg)

    acct_a = "okx:live:acct-a"
    acct_b = "okx:live:acct-b"
    bundle = _FakeBundle(
        candidates=[
            _FakeCand("c1", "BTC-USDT-SWAP", "BUY_LONG", "S4_DONCHIAN_BREAKOUT", 100.0, 95.0, 112.0),
            _FakeCand("c2", "ETH-USDT-SWAP", "BUY_LONG", "S1_TREND_PULLBACK", 200.0, 190.0, 220.0),
        ],
        reevals=[],
    )
    veto_reviews = {
        "c1": {"verdict": "VETO", "summary_reason": "overextended"},
        "c2": {"verdict": "REDUCE", "summary_reason": "moderate risk"},
    }
    res = live_forward.record_live_v3_interventions(
        acct_a,
        strategy_version_id="v3-live",
        bundle=bundle,
        veto_reviews=veto_reviews,
        position_reviews=None,
        review_failed=False,
        model_name="deepseek-chat",
        tokens_in=2000,
        tokens_out=300,
        tokens_cached=0,
        equity_usdt=10_000.0,
        risk_ratio=0.015,
        now_ms=1_700_000_000_000,
    )
    assert res["recorded_events"] == 2

    # Record a fail-closed failure on another cycle — must NOT be counted as genuine VETO
    live_forward.record_live_v3_interventions(
        acct_a,
        strategy_version_id="v3-live",
        bundle=_FakeBundle(candidates=[bundle.candidates[0]], reevals=[]),
        veto_reviews=None,
        position_reviews=None,
        review_failed=True,
        model_name="deepseek-chat",
        tokens_in=0,
        tokens_out=0,
        tokens_cached=0,
        equity_usdt=10_000.0,
        risk_ratio=0.015,
        now_ms=1_700_003_600_000,
    )

    # Settle against real market tick: BTC drops to 94 (SL hit -> VETO avoided a loss!), ETH rises to 225 (TP hit -> REDUCE missed half profit)
    stepped = live_forward.step_live_forward_ledger(
        acct_a,
        all_factors=[
            {"instId": "BTC-USDT-SWAP", "price": 94.0, "high_15m": 99.0, "low_15m": 94.0},
            {"instId": "ETH-USDT-SWAP", "price": 225.0, "high_15m": 225.0, "low_15m": 201.0},
        ],
        now_ms=1_700_007_200_000,
    )
    assert stepped is not None
    assert stepped["newly_settled"] == 2
    assert stepped["open_tracks"] == 0

    summary_a = live_forward.get_live_forward_ai_attribution(acct_a)
    assert summary_a["evidence_type"] == "forward_live_zero_leakage"
    assert summary_a["settled_tracks_count"] == 2
    assert summary_a["veto_tp_avoided_loss_count"] == 1
    assert summary_a["veto_precision_pct"] == 100.0
    assert summary_a["fail_closed_error_count"] == 1
    assert Decimal(summary_a["actual_llm_cost_usd"]) > Decimal("0")

    # Account B stays completely isolated
    summary_b = live_forward.get_live_forward_ai_attribution(acct_b)
    assert summary_b["settled_tracks_count"] == 0
    assert summary_b["fail_closed_error_count"] == 0

    # Surfacing in post-publish runtime diagnostics
    store = TraceStore(tmp_path / "data" / "trace.db")
    diag = build_runtime_diagnostics(acct_a, trace_store=store)
    assert diag["live_forward_ai_attribution"]["settled_tracks_count"] == 2
    assert diag["live_forward_ai_attribution"]["evidence_type"] == "forward_live_zero_leakage"


def test_forward_position_actions_time_and_version_boundaries(tmp_path, monkeypatch):
    from scripts.factors.opportunity_bundle import OpportunityBundle, PositionReevalObject

    monkeypatch.setattr(live_forward, "_dir", lambda: tmp_path)
    account = "okx:demo:versions"
    iid = "BTC-USDT-SWAP"
    pos = PositionReevalObject(iid, "long", "trend", "trend", "range", True, False, 1, 2, "HOLD")
    params = dict(
        bundle=OpportunityBundle(100, reevals=[pos]), veto_reviews={}, review_failed=False,
        packages=[{"instId": iid, "price": "100"}],
        live_positions=[{"instId": iid, "amount": "4", "ct_val": "1", "initial_sl_px": "95"}],
        tokens_in=100, tokens_out=20, tokens_cached=0, equity_usdt=10000, risk_ratio=0.015,
    )
    for version, model, ts, verdict in [
        ("a", "m1", 100, "CLOSE_THESIS_INVALIDATED"),
        ("b", "m1", 101, "REDUCE_PARTIAL"),
        ("b", "m2", 102, "REDUCE_PARTIAL"),
    ]:
        live_forward.record_live_v3_interventions(
            account, strategy_version_id=version, model_name=model, now_ms=ts, **params,
            position_reviews={iid: {"verdict": verdict, "reduce_pct": "0.25"}},
        )
        summary = live_forward.get_live_forward_ai_attribution(account)
        assert summary["open_tracks_count"] == summary["cycles_observed"] == 1
    factors = [{"instId": iid, "price": 90}]
    for ts in (99, 100):
        assert live_forward.step_live_forward_ledger(account, all_factors=factors, now_ms=ts)["newly_settled"] == 0
    assert live_forward.step_live_forward_ledger(account, all_factors=factors, now_ms=103)["newly_settled"] == 3
    first = live_forward.get_live_forward_ai_attribution(account, strategy_version_id="a")
    assert first["settled_tracks_count"] == 1
    assert Decimal(first["gross_ai_impact_usdt"]) == Decimal("20.40")
    assert Decimal(live_forward.get_live_forward_ai_attribution(account)["gross_ai_impact_usdt"]) == Decimal("5.10")


def test_legacy_totals_remain_archived_on_new_cycles(tmp_path, monkeypatch):
    import json

    account = "okx:demo:legacy"
    monkeypatch.setattr(live_forward, "_dir", lambda: tmp_path)
    path = live_forward._account_file(account)
    old = live_forward._empty_store(account)
    old["strategy_version_id"] = "a"
    old["token_usage"]["estimated_cost_usd_str"] = "99"
    path.write_text(json.dumps(old))
    assert live_forward.get_live_forward_ai_attribution(account)["cycles_observed"] == 0
    for _ in range(2):
        live_forward.record_live_v3_interventions(
            account, strategy_version_id="a", model_name="deepseek-chat",
            bundle=_FakeBundle([], []), veto_reviews={}, position_reviews={}, review_failed=False,
            tokens_in=100, tokens_out=10, tokens_cached=0, equity_usdt=10000, risk_ratio=0.015, now_ms=1000,
        )
    assert json.loads(path.read_text())["legacy"] == old
    summary = live_forward.get_live_forward_ai_attribution(account)
    assert summary["cycles_observed"] == 1
    assert Decimal(summary["actual_llm_cost_usd"]) < 1
