"""Regression tests for AstraQuant 2.0.0 Pure-AI unification, attribution, diagnostics, and handoff preview."""
from __future__ import annotations

from decimal import Decimal
import time
import pytest
from pydantic import ValidationError

from astra_backend import version as app_version
from astra_backend.attribution.ai_eval import compute_pure_ai_attribution
from astra_backend.attribution.live_forward import (
    get_live_forward_ai_attribution,
    record_live_ai_interventions,
    step_live_forward_ledger,
)
from astra_backend.strategy_clone import build_effective_settings_view
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.strategy_models import ONLINE_STRATEGY_MODE, OnlineStrategyDraft, StrategyDraft
from astra_backend.strategy_review import build_handoff_preview
from astra_backend.trace.post_publish_chain import (
    PURE_AI_DIAGNOSTIC_STAGES,
    classify_pure_ai_stage,
)


def test_version_200_ssot():
    assert app_version.__version__ == "2.0.0"
    assert app_version.APP_VERSION == "v2.0.0"
    assert app_version.APP_EPOCH == 2


def test_pure_ai_single_engine_draft_and_permissive_archive_read():
    draft = OnlineStrategyDraft(name="Pure AI Core", cadence_minutes=60)
    assert draft.mode == ONLINE_STRATEGY_MODE

    with pytest.raises(ValidationError):
        OnlineStrategyDraft(name="Legacy V3", mode="candidate_portfolio_v3")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        OnlineStrategyDraft(name="Legacy Quant", mode="quant_pure")  # type: ignore[arg-type]

    # Historical archived disk records remain readable without crashing startup
    archived = StrategyDraft(name="Old V3 Archive", mode="candidate_portfolio_v3")
    assert archived.mode == "candidate_portfolio_v3"


def test_starter_packages_are_pure_ai_only():
    starters = _starter_packages()
    assert len(starters) == 3
    for starter in starters:
        assert starter["payload"]["mode"] == ONLINE_STRATEGY_MODE
        assert starter["compatibility"]["requires_llm"] is True
        assert starter["compatibility"]["min_client_version"] == "2.0.0"
    assert starters[0]["package_id"] == "astra-official/ai-volatility-squeeze"


def test_compute_pure_ai_attribution_comparative_and_cutoff():
    trades_ai = [
        {"opened_at_ms": 1735689600000, "closed_at_ms": 1735776000000, "net_pnl_usdt": "120.00"},  # 2025-01-01
        {"opened_at_ms": 1736294400000, "closed_at_ms": 1736380800000, "net_pnl_usdt": "180.00"},  # 2025-01-08
        {"opened_at_ms": 1736899200000, "closed_at_ms": 1736985600000, "net_pnl_usdt": "210.00"},  # 2025-01-15
    ]
    trades_base = [
        {"opened_at_ms": 1735689600000, "closed_at_ms": 1735776000000, "net_pnl_usdt": "20.00"},
        {"opened_at_ms": 1736294400000, "closed_at_ms": 1736380800000, "net_pnl_usdt": "30.00"},
        {"opened_at_ms": 1736899200000, "closed_at_ms": 1736985600000, "net_pnl_usdt": "60.00"},
    ]
    ai_arm = {
        "final_equity": 10510.0,
        "total_trades": 3,
        "sharpe_ratio": 1.8,
        "token_usage": {"estimated_cost_usd_str": "2.500000"},
        "_trades": trades_ai,
    }
    base_arm = {
        "final_equity": 10110.0,
        "total_trades": 3,
        "token_usage": {"estimated_cost_usd_str": "1.000000"},
        "_trades": trades_base,
    }
    res = compute_pure_ai_attribution(
        ai_arm=ai_arm,
        baseline_arm=base_arm,
        initial_equity=Decimal("10000"),
        span_days=21,
        family_trials=2,
        model_cutoff_date="2025-01-10",
    )
    assert res["evaluation_mode"] == "pure_ai_comparative"
    assert res["gross_ai_delta_usdt"] == "400.00"
    assert res["actual_llm_cost_usd"] == "2.500000"
    assert res["net_ai_value_usdt"] == "397.50"
    assert res["break_even_equity_usdt"] == "62.50"
    assert res["roi_verdict"] == "positive_net_value"
    assert res["statistical_rigor"]["paired_weekly_bootstrap_utc_95ci"]["weeks"] == 3
    assert res["statistical_rigor"]["paired_weekly_bootstrap_utc_95ci"]["significant"] is True
    assert res["cutoff_exposure"]["in_cutoff"]["trades"] == 2
    assert res["cutoff_exposure"]["post_cutoff"]["trades"] == 1


def test_live_forward_pure_ai_counterfactual_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr("astra_backend.attribution.live_forward._dir", lambda: tmp_path / "live_ai_attr")
    acct = "okx:demo:test-v200"
    now_ms = 1_750_000_000_000

    rec = record_live_ai_interventions(
        acct,
        strategy_version_id="ver-ai-1",
        position_management=[
            {"inst_id": "BTC-USDT-SWAP", "action": "CLOSE_MARKET", "pos_side": "long", "reason": "structure break"},
            {"inst_id": "ETH-USDT-SWAP", "action": "REDUCE_PARTIAL", "pos_side": "short", "reduce_pct": 0.5, "reason": "trim"},
        ],
        packages=[
            {"instId": "BTC-USDT-SWAP", "price": 100000.0},
            {"instId": "ETH-USDT-SWAP", "price": 3000.0},
        ],
        live_positions={
            "BTC": {"instId": "BTC-USDT-SWAP", "notionalUsd": 2000.0, "stop_loss_price": 98000.0, "take_profit_price": 104000.0},
            "ETH": {"instId": "ETH-USDT-SWAP", "notionalUsd": 1000.0, "stop_loss_price": 3100.0, "take_profit_price": 2800.0},
        },
        model_name="deepseek-chat",
        tokens_in=1500,
        tokens_out=300,
        equity_usdt=10000.0,
        now_ms=now_ms,
    )
    assert rec["recorded_events"] == 2

    # Price drops to BTC SL (97500 -> AI early exit avoided loss!) and ETH drops to TP (2750 -> AI reduce missed profit)
    step = step_live_forward_ledger(
        acct,
        all_factors=[
            {"instId": "BTC-USDT-SWAP", "price": 97500.0, "high": 100100.0, "low": 97400.0, "ts_ms": now_ms + 900_000},
            {"instId": "ETH-USDT-SWAP", "price": 2750.0, "high": 3010.0, "low": 2740.0, "ts_ms": now_ms + 900_000},
        ],
        now_ms=now_ms + 900_000,
    )
    assert step is not None
    assert step["newly_settled"] == 2
    assert step["open_tracks"] == 0

    summary = get_live_forward_ai_attribution(acct, strategy_version_id="ver-ai-1")
    assert summary["evidence_type"] == "forward_live_zero_leakage"
    assert summary["early_exit_count"] == 1
    assert summary["reduce_count"] == 1
    assert Decimal(summary["early_exit_net_impact_usdt"]) > Decimal("0")
    assert Decimal(summary["reduce_net_impact_usdt"]) < Decimal("0")


def test_eight_stage_pure_ai_first_divergence_taxonomy():
    assert len(PURE_AI_DIAGNOSTIC_STAGES) == 8
    assert classify_pure_ai_stage({"reject_code": "missing_btc_candle"}, []) == "data_unavailable"
    assert classify_pure_ai_stage({"reject_code": "llm_error_timeout"}, []) == "ai_fail_closed"
    assert classify_pure_ai_stage({"action": "WAIT", "status": "wait"}, []) == "ai_wait"
    assert classify_pure_ai_stage({"reject_code": "invalid_sl_geometry"}, []) == "geometry_invalid"
    assert classify_pure_ai_stage({"status": "blocked", "reject_code": "max_positions_cap"}, []) == "capital_guard_rejected"
    assert classify_pure_ai_stage({"reject_code": "spread_too_wide"}, []) == "execution_quote_rejected"
    assert classify_pure_ai_stage({"action": "BUY_LONG"}, [{"state": "submit_ambiguous"}]) == "order_unfilled_or_ambiguous"
    assert classify_pure_ai_stage({"action": "BUY_LONG"}, [{"state": "filled"}]) == "filled"


def _set_dashboard_snapshot(monkeypatch, account, **payload):
    import astra_backend.dashboard_cache as dash

    cache = {"timestamp": time.time(), "environment": account.split(":")[1],
             "data_health": {"status": "LIVE"}, **payload}
    monkeypatch.setattr(dash, "CACHE_DATA", cache)
    monkeypatch.setattr(dash, "_POSITION_SOURCE", (cache, account))
    return cache


def test_build_handoff_preview_and_effective_settings_enforcement(monkeypatch):
    _set_dashboard_snapshot(monkeypatch, "okx:live:acct-1", positions=[
        {"venue": "okx", "instId": "BTC-USDT-SWAP", "posSide": "long", "notionalUsd": 1500, "slTriggerPx": "95000"},
        {"venue": "okx", "instId": "SOL-USDT-SWAP", "posSide": "short", "notionalUsd": 800},
    ])
    preview = build_handoff_preview(
        "okx:live:acct-1",
        {"id": "cand-1", "position_handoff": "isolate_legacy"},
        baseline_version_id=None,
    )
    assert preview["open_positions_count"] == 2
    assert preview["unprotected_positions_count"] == 1
    assert preview["is_first_activation"] is True
    assert preview["rollback_target"] == "default(builtin)"
    assert preview["auto_close_disabled"] is True
    assert "isolate_legacy" in preview["behavior_summary"]

    monkeypatch.setattr(
        "astra_backend.strategy_clone.get_version",
        lambda _vid: {
            "id": "cand-1",
            "name": "Pure AI Core",
            "mode": ONLINE_STRATEGY_MODE,
            "cadence_minutes": 60,
            "exit_policy": "managed",
            "position_handoff": "isolate_legacy",
        },
    )
    eff = build_effective_settings_view("okx:demo:acct-1", "cand-1")
    assert eff["summary"]["enforced_count"] > 0
    assert eff["summary"]["advisory_count"] > 0
    assert all(r["enforcement"] in ("enforced", "advisory") for r in eff["risk_rows"])


def test_council_replay_multi_seat_agreement_and_cost_aggregation(tmp_path):
    from collections import Counter

    from astra_backend.replay.council_replay import (
        resolve_replay_council_config,
        run_ai_council_replay_decision,
    )
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse

    assert resolve_replay_council_config({"council_enabled": False}) is None
    cfg = {
        "roles": {
            "trader_trend": {"enabled": True, "prompt": "Focus on 4H trend", "model_id": "deepseek-chat"},
            "trader_quant": {"enabled": True, "prompt": "Check funding & OI", "model_id": "deepseek-chat"},
            "cio": {"enabled": True, "is_arbitrator": True, "prompt": "Arbitrate cleanly", "model_id": "deepseek-chat"},
        }
    }
    wh = MarketReplayWarehouse(tmp_path / "wh.db")
    usage: dict = {}
    counts: Counter = Counter()
    calls: list[str] = []

    def _seat_llm(messages, **_kw):
        sys_msg = messages[0]["content"]
        calls.append(sys_msg)
        return (
            {"macro_assessment": "aligned", "decisions": {"BTC-USDT-SWAP": {"action": "WAIT", "confidence": 60}}},
            {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
        )

    raw, meta = run_ai_council_replay_decision(
        council_cfg=cfg,
        base_system="System",
        user_payload="{}",
        inst_ids=["BTC-USDT-SWAP"],
        schema_version="llm_portfolio_v2",
        response_format={"type": "json_object"},
        fallback_runtime={"model": "deepseek-chat"},
        warehouse=wh,
        llm_call_fn=_seat_llm,
        usage_tracker=usage,
        decisions_counter=counts,
        max_total_tokens=100_000,
        max_cost_usd=5.0,
        max_llm_calls=20,
        cache_policy="reuse",
        anonymization_mode="off",
        trial_index=0,
    )
    assert meta["council_replayed"] is True
    assert meta["seats_invoked"] == 3
    assert meta["seat_failures"] == 0
    assert meta["seat_agreement_pct"] == 100.0
    assert len(calls) == 3
    assert raw["decisions"]["BTC-USDT-SWAP"]["action"] == "WAIT"
    assert usage["total_tokens"] == 420


def test_handoff_consumes_dashboard_coverage_and_distinguishes_unknown(monkeypatch):
    from astra_backend import dashboard_cache as dash
    from astra_backend.dashboard_payload.algo_protection import collect_algo_protection

    account = "okx:demo:a"

    def preview():
        return build_handoff_preview(account, {})

    row = {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos_sz": 10, "venue": "okx"}
    leg = {"slTriggerPx": "95", "tpTriggerPx": "110", "sz": "10"}
    cache = _set_dashboard_snapshot(monkeypatch, account, positions=[row])
    assert build_handoff_preview("okx:demo:b", {})["open_positions_count"] is None
    for size, uncovered in (("10", 0), ("2", 1), (None, None)):
        leg["sz"] = size
        collect_algo_protection([row], [], lambda *_: (True, [leg], ""), dash.enrich_position_risk_fields, {})
        result = preview()
        assert result["open_positions_count"] == 1
        assert result["unprotected_positions_count"] == uncovered
        assert result["open_positions"][0]["has_cloud_sl"] is True
        assert result["open_positions"][0]["has_cloud_tp"] is True

    collect_algo_protection([row], [], lambda *_: (False, [], "timeout"), dash.enrich_position_risk_fields, {})
    assert preview()["unprotected_positions_count"] is None
    assert preview()["open_positions"][0]["has_cloud_sl"] is None
    short = {"venue": "okx", "instId": "ETH-USDT-SWAP", "posSide": "short", "pos": "-10"}
    leg.update(sz="10", tpTriggerPx=None)
    collect_algo_protection([short], [], lambda *_: (True, [leg], ""), dash.enrich_position_risk_fields, {})
    assert short["stopCoverageVerified"] is True
    cache["positions"].append(short)
    assert preview()["unknown_protection_count"] == 1
    leg["sz"] = "9.989"
    collect_algo_protection([short], [], lambda *_: (True, [leg], ""), dash.enrich_position_risk_fields, {})
    assert short["stopCoverageVerified"] is False
    assert preview()["unprotected_positions_count"] == 1
    assert preview()["unknown_protection_count"] == 1
    cache["positions"] = []
    assert preview()["open_positions_count"] == 0
    for bad in ({}, {"positions": None}, {"positions": [], "is_stale": True},
                {"positions": [row], "environment": "live"}, {"positions": [row], "timestamp": "2000-01-01T00:00:00Z"}):
        _set_dashboard_snapshot(monkeypatch, account, **bad)
        result = preview()
        assert result["open_positions_count"] is None
        assert result["unprotected_positions_count"] is None
        assert not result["open_positions"]


def test_forward_does_not_guess_missing_or_ambiguous_position_side():
    from astra_backend.attribution.live_forward import _extract_ai_events

    sym = "BTC-USDT-SWAP"
    plan = {"instId": sym, "action": "CLOSE_MARKET"}
    row = {"instId": sym, "notionalUsd": "250"}

    def events(positions):
        return _extract_ai_events(
            position_management=[plan], live_positions=positions, packages=[{"instId": sym, "price": "100"}],
        )

    assert not events([])
    assert not events([row])
    assert not events([{**row, "side": "long"}, {**row, "side": "short"}])
    assert events([{**row, "posSide": "net", "pos": "-1"}])[0]["side"] == "short"
