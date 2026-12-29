"""Tests for Task 08 (blind anonymizer, cutoff split, repeat stability, council replay) and Task 09 (placebo, waterfall, factorial AI lab)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

from fastapi.testclient import TestClient
import pytest

from astra_backend import app as app_mod
from astra_backend import council_manager, llm_manager
from astra_backend import strategy_replay_jobs as jobs
from astra_backend import strategy_workbench as wb
from astra_backend.attribution import AIAttributionLabRequest, compute_ai_attribution, run_ai_attribution_lab
from astra_backend.editions import get_edition
from astra_backend.replay.anonymizer import AnonymizationContext, classify_cutoff_exposure
from astra_backend.replay.loader import ReplayRequest
from astra_backend.replay.report import run_strategy_replay
from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
from astra_backend.strategy_replay import BAR_MS, FOUR_HOURS_MS, _ms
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


def _seed_trending_candles(warehouse: MarketReplayWarehouse, venue: str, symbol: str, start: date, end: date) -> None:
    start_ms = _ms(start)
    end_ms = _ms(end)
    for interval, step, warmup in (("15m", BAR_MS, 0), ("4h", FOUR_HOURS_MS, 100)):
        bars = []
        for idx, ts in enumerate(range(start_ms - warmup * step, end_ms, step)):
            # Oscillating wave that triggers stops/profits deterministically
            phase = idx % 16
            px = 100.0 + (phase * 1.2 if phase < 8 else (16 - phase) * 1.2)
            bars.append([ts, px, px + 2.5, px - 2.5, px + 0.3, 1_500.0])
        warehouse.ingest_candles(venue, symbol, interval, bars)


def _install_synthetic_v3_candidates(monkeypatch, symbol: str) -> None:
    def fake_bundle(packages, **kwargs):
        px = float(packages[0]["price"])
        cand = OpportunityCandidate(
            candidate_id=f"c-{kwargs.get('as_of_ms')}",
            inst_id=symbol,
            name="BTC",
            playbook="trend_breakout_4h",
            direction="BUY_LONG",
            timeframe="4H",
            structure_state="BREAKOUT",
            entry_price=px,
            invalidation_price=px * 0.97,
            target_price=px * 1.075,
            hold_horizon_hours=48,
            expected_gross_edge_bps=120.0,
            expected_net_edge_bps=100.0,
            net_rr_after_cost=2.5,
            confidence=82.0,
        )
        return OpportunityBundle(
            as_of_ms=int(kwargs.get("as_of_ms") or 0),
            candidates=[cand],
            shadow_candidates=[],
            reevals=[],
            btc_ret_14d_pct=4.5,
        )

    monkeypatch.setattr(strategy_rules, "evaluate_rule_pool_bundle", fake_bundle)


def test_task08_blind_anonymizer_preserves_rr_and_strips_identity():
    start_ms = _ms(date(2025, 1, 1))
    as_of_ms = start_ms + 8 * 3_600_000
    ctx = AnonymizationContext(
        ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
        start_ms=start_ms,
        initial_prices={"BTC-USDT-SWAP": 95_000.0, "ETH-USDT-SWAP": 3_400.0},
        seed=42,
    )
    raw_payload = {
        "as_of": str(as_of_ms),
        "btc_14d_pct": 6.2,
        "active_sides": {"BTC-USDT-SWAP": "long"},
        "market": {
            "BTC-USDT-SWAP": {
                "price": 96_900.0, "close_4h": 96_900.0, "ema21_4h": 95_000.0,
                "rsi_4h": 58.0, "funding_pct": 0.01, "oiUsd": 12_000_000_000,
            },
        },
        "candidates": [{
            "review_key": "BTC-USDT-SWAP",
            "instId": "BTC-USDT-SWAP",
            "playbook": "trend_breakout_4h",
            "direction": "LONG",
            "entry_price": 96_900.0,
            "invalidation_price": 94_000.0,
            "target_price": 104_150.0,
            "net_rr_after_cost": 2.5,
            "evidence": {
                "closed_at_ms": as_of_ms,
                "ema21_4h": 95_000.0,
                "summary_reason": "BTC-USDT-SWAP broke out on 2025-01-01",
            },
        }],
        "positions": [{"inst_id": "BTC-USDT-SWAP", "pos_side": "long", "reason": "BTC trend intact"}],
    }
    masked_str = ctx.anonymize_v3_user_prompt(json.dumps(raw_payload), as_of_ms=as_of_ms)
    assert "BTC" not in masked_str
    assert "96900" not in masked_str
    assert "2025-01-01" not in masked_str
    assert str(as_of_ms) not in masked_str
    assert "oiUsd" not in masked_str
    assert "closed_at_ms" not in masked_str

    masked = json.loads(masked_str)
    assert masked["as_of"].startswith("T+8.00h")
    assert masked["lead_asset_14d_pct"] == 6.2
    c = masked["candidates"][0]
    alias = c["instId"]
    assert alias.startswith("ASSET_")
    # R:R ratio must be mathematically invariant under linear price rebasing!
    raw_rr = (104_150.0 - 96_900.0) / (96_900.0 - 94_000.0)
    masked_rr = (c["target_price"] - c["entry_price"]) / (c["entry_price"] - c["invalidation_price"])
    assert masked_rr == pytest.approx(raw_rr, rel=1e-5)

    restored = ctx.de_anonymize_v3_response({
        "macro_assessment": "clean",
        "veto_reviews": {alias: {"verdict": "APPROVE", "summary_reason": "ok"}},
        "position_reviews": {alias: {"verdict": "HOLD", "reason": "intact"}},
    })
    assert "BTC-USDT-SWAP" in restored["veto_reviews"]
    assert "BTC-USDT-SWAP" in restored["position_reviews"]


def test_task08_cutoff_exposure_classification():
    post = classify_cutoff_exposure(date(2025, 6, 1), date(2025, 7, 1), model_name="deepseek-chat")
    assert post["status"] == "post_cutoff_clean" and post["in_cutoff_pct"] == 0.0

    pre = classify_cutoff_exposure(date(2024, 1, 1), date(2024, 6, 1), model_name="deepseek-chat")
    assert pre["status"] == "in_cutoff_contamination_risk" and pre["in_cutoff_pct"] == 100.0

    mixed = classify_cutoff_exposure(date(2024, 6, 1), date(2024, 8, 1), model_name="deepseek-chat")
    assert mixed["status"] == "mixed_cutoff" and 0.0 < mixed["in_cutoff_pct"] < 100.0

    unknown = classify_cutoff_exposure(date(2025, 1, 1), date(2025, 2, 1), model_name="custom-local-model")
    assert unknown["status"] == "cutoff_unknown"


def test_task08_paired_blind_audit_and_repeat_stability(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:blind_audit"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    _install_synthetic_v3_candidates(monkeypatch, symbol)

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Blind Test", mode="candidate_portfolio_v3",
        cadence_minutes=240, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    start, end = date(2026, 5, 1), date(2026, 5, 3)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_trending_candles(wh, edition.venue, symbol, start, end)

    # Simulated "contaminated" model: approves when real BTC symbol is visible, vetoes in blind mode
    def leaky_model(*, messages, **_kw):
        usr = json.loads(messages[-1]["content"])
        is_blind = usr.get("blind_mode") == "masked_price_normalized_v1"
        cands = usr.get("candidates") or []
        reviews = {
            c["review_key"]: {"verdict": "VETO" if is_blind else "APPROVE", "summary_reason": "test"}
            for c in cands
        }
        return {"macro_assessment": "ok", "veto_reviews": reviews, "position_reviews": {}}, {
            "prompt_tokens": 300, "completion_tokens": 60, "total_tokens": 360,
        }

    req_audit = ReplayRequest(
        version_ids=[ver["id"]], symbols=[symbol], start=start, end=end,
        use_calibrated_costs=False, anonymization_mode="paired_audit", cache_policy="bypass_read",
    )
    rep_audit = run_strategy_replay(
        req_audit, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=leaky_model, warehouse=wh, account_scope=account,
    )
    ba = rep_audit["arms"][0]["blind_audit"]
    assert ba["compared_reviews"] >= 1
    assert ba["verdict_flip_rate_pct"] == 100.0
    assert ba["contamination_warning"] is True

    # Repeat stability across 3 independent trials with a flaky/drifting stub
    call_num = {"n": 0}

    def drifting_model(*, messages, **_kw):
        call_num["n"] += 1
        usr = json.loads(messages[-1]["content"])
        cands = usr.get("candidates") or []
        verdict = "VETO" if (call_num["n"] % 3 == 0) else "APPROVE"
        reviews = {c["review_key"]: {"verdict": verdict, "summary_reason": "drift"} for c in cands}
        return {"macro_assessment": "ok", "veto_reviews": reviews, "position_reviews": {}}, {
            "prompt_tokens": 250, "completion_tokens": 50, "total_tokens": 300,
        }

    req_rep = ReplayRequest(
        version_ids=[ver["id"]], symbols=[symbol], start=start, end=end,
        use_calibrated_costs=False, repeat_trials=3, cache_policy="bypass_read",
    )
    rep_stab = run_strategy_replay(
        req_rep, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=drifting_model, warehouse=wh, account_scope=account,
    )
    stab = rep_stab["arms"][0]["repeat_stability"]
    assert stab["trials"] == 3
    assert stab["sufficient_trials"] is True
    assert stab["compared_reviews"] >= 1
    assert 0.0 <= stab["exact_agreement_pct"] <= 100.0
    assert stab["return_pct_distribution"]["median"] is not None


def test_task08_council_veto_replay_invokes_seats_and_caches_per_seat(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:council_replay"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    _install_synthetic_v3_candidates(monkeypatch, symbol)

    monkeypatch.setattr(council_manager, "load_council_config", lambda: {
        "enabled": True,
        "consensus_mode": "standard",
        "roles": {
            "trader_a": {"name": "Trend Seat", "enabled": True, "weight": 1.0, "model_id": "deepseek-chat", "prompt": "Be conservative"},
            "trader_b": {"name": "Breakout Seat", "enabled": True, "weight": 1.0, "model_id": "deepseek-chat", "prompt": "Watch momentum"},
            "cio": {"name": "CIO", "enabled": True, "weight": 1.0, "model_id": "deepseek-chat", "prompt": "Arbitrate"},
        },
    })

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Council Replay", mode="candidate_portfolio_v3",
        cadence_minutes=240, exit_policy="chandelier", veto_mode="council_veto", council_enabled=True,
    )))
    start, end = date(2026, 5, 1), date(2026, 5, 2)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_trending_candles(wh, edition.venue, symbol, start, end)

    calls = {"n": 0}

    def council_stub(*, messages, **_kw):
        calls["n"] += 1
        sys_txt = messages[0]["content"]
        verdict = "REDUCE" if "Trend Seat" in sys_txt else "APPROVE"
        return {"macro_assessment": "council", "veto_reviews": {symbol: {"verdict": verdict, "summary_reason": "seat"}}, "position_reviews": {}}, {
            "prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240,
        }

    req = ReplayRequest(version_ids=[ver["id"]], symbols=[symbol], start=start, end=end, use_calibrated_costs=False)
    rep1 = run_strategy_replay(
        req, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=council_stub, warehouse=wh, account_scope=account,
    )
    health = rep1["arms"][0]["inference_health"]
    assert health["council_replayed"] is True
    assert health["council_requested_but_single_model"] is False
    assert health["council_windows"] >= 1
    assert health["council_avg_seat_agreement_pct"] == 0.0  # Trend Seat=REDUCE vs Breakout Seat=APPROVE
    first_calls = calls["n"]
    assert first_calls >= 3  # 2 trader seats + 1 CIO per eligible window

    # Second identical run hits per-seat cache with zero additional LLM calls!
    rep2 = run_strategy_replay(
        req, venue=edition.venue, risk=jobs._risk_snapshot(), progress=lambda _: None,
        llm_call_fn=council_stub, warehouse=wh, account_scope=account,
    )
    assert calls["n"] == first_calls
    assert rep2["arms"][0]["token_usage"]["cache_hits"] == first_calls


def test_task09_conservation_waterfall_confusion_matrix_and_break_even_equity():
    base_ts = _ms(date(2026, 5, 1))
    day_ms = 86_400_000
    base_trades = [
        # Trade 1: losing trade (-200) -> AI VETOED -> TP avoided loss +200
        {"opened_ts_ms": base_ts, "ts_ms": base_ts + day_ms, "symbol": "BTCUSDT", "side": "long", "playbook": "S4", "entry_regime": "RANGE", "net_pnl": -200.0},
        # Trade 2: winning trade (+80) -> AI VETOED -> FP missed profit -80
        {"opened_ts_ms": base_ts + 2 * day_ms, "ts_ms": base_ts + 3 * day_ms, "symbol": "BTCUSDT", "side": "long", "playbook": "S4", "entry_regime": "BULL_TREND", "net_pnl": 80.0},
        # Trade 3: losing trade (-100) -> AI REDUCED 50% (-50) -> reduce avoided loss +50
        {"opened_ts_ms": base_ts + 5 * day_ms, "ts_ms": base_ts + 6 * day_ms, "symbol": "ETHUSDT", "side": "short", "playbook": "S5", "entry_regime": "BEAR_TREND", "net_pnl": -100.0},
    ]
    ai_trades = [
        # Trade 3 reduced by 50% -> -50
        {"opened_ts_ms": base_ts + 5 * day_ms, "ts_ms": base_ts + 6 * day_ms, "symbol": "ETHUSDT", "side": "short", "playbook": "S5", "entry_regime": "BEAR_TREND", "net_pnl": -50.0},
        # Trade 4 new shifted trade enabled by freed slot -> +30
        {"opened_ts_ms": base_ts + 8 * day_ms, "ts_ms": base_ts + 9 * day_ms, "symbol": "SOLUSDT", "side": "long", "playbook": "S4", "entry_regime": "BULL_TREND", "net_pnl": 30.0},
    ]
    # Baseline net = -220, AI net = -20 -> delta_portfolio = +200.00
    # Veto direct = +200 - 80 = +120; Reduce direct = +50; Slot cascade = +30 -> 120 + 50 + 30 = +200 exact!
    base_arm = {
        "metrics": {"final_equity": 9_780.0, "equity_curve": [{"equity": 10_000.0}, {"equity": 9_780.0}]},
        "_full_trades": base_trades,
    }
    ai_arm = {
        "metrics": {"final_equity": 9_980.0, "equity_curve": [{"equity": 10_000.0}, {"equity": 9_980.0}]},
        "_full_trades": ai_trades,
        "_full_decision_trace": [
            {"ts_ms": base_ts, "veto_reviews": {"BTCUSDT": {"verdict": "VETO", "source": "llm_live"}}},
            {"ts_ms": base_ts + 2 * day_ms, "veto_reviews": {"BTCUSDT": {"verdict": "VETO", "source": "llm_live"}}},
            {"ts_ms": base_ts + 5 * day_ms, "veto_reviews": {"ETHUSDT": {"verdict": "REDUCE", "source": "llm_live"}}},
        ],
        "token_usage": {"estimated_cost_usd_str": "2.000000", "estimated_cost_usd": 2.0},
    }

    attr = compute_ai_attribution(
        baseline_arm=base_arm, ai_arm=ai_arm, initial_equity=Decimal("10000"), span_days=30, family_trials=5,
    )
    wf = attr["waterfall"]
    assert wf["conservation_residual_usdt"] == "0.0000"
    assert wf["veto_direct_usdt"] == "120.00"
    assert wf["reduce_direct_usdt"] == "50.00"
    assert wf["slot_equity_cascade_usdt"] == "30.00"
    assert attr["gross_ai_delta_usdt"] == "200.00"
    assert attr["net_ai_value_usdt"] == "198.00"
    assert attr["veto_confusion_matrix"]["veto_precision_pct"] == 50.0
    # Break-even equity: $2 cost / (2% gross alpha) = $100.00!
    assert attr["break_even_equity_usdt"] == "100.00"
    assert attr["statistical_rigor"]["family_trials"] == 5
    assert "S4" in attr["slices"]["by_playbook"]
    assert "RANGE" in attr["slices"]["by_regime"]


def test_task09_factorial_ai_lab_with_placebo_and_http_route(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:ai_lab"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    _install_synthetic_v3_candidates(monkeypatch, symbol)

    ver = save_version(freeze_draft(StrategyDraft(
        name="V3 Factorial Lab", mode="candidate_portfolio_v3",
        cadence_minutes=240, exit_policy="chandelier", veto_mode="llm_veto",
    )))
    start, end = date(2026, 5, 1), date(2026, 5, 4)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_trending_candles(wh, edition.venue, symbol, start, end)

    llm_calls = {"n": 0}

    def lab_llm(*, messages, **_kw):
        llm_calls["n"] += 1
        usr = json.loads(messages[-1]["content"])
        cands = usr.get("candidates") or []
        verdict = "VETO" if (llm_calls["n"] % 2 == 0) else "APPROVE"
        return {
            "macro_assessment": "lab",
            "veto_reviews": {c["review_key"]: {"verdict": verdict, "summary_reason": "test"} for c in cands},
            "position_reviews": {},
        }, {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350}

    req = AIAttributionLabRequest(
        version_id=ver["id"],
        symbols=[symbol],
        start=start,
        end=end,
        use_calibrated_costs=False,
        modes=["quant_baseline", "ai_entry_only", "ai_full", "blind_audit"],
        run_placebo=True,
        placebo_trials=6,
        family_trials=3,
    )
    lab = run_ai_attribution_lab(
        req, venue=edition.venue, risk=jobs._risk_snapshot(),
        llm_call_fn=lab_llm, warehouse=wh, account_scope=account,
    )
    assert set(lab["arms"].keys()) == {"quant_baseline", "ai_entry_only", "ai_full", "blind_audit"}
    assert "ai_full" in lab["attributions"]
    full_attr = lab["attributions"]["ai_full"]
    assert full_attr["waterfall"]["conservation_residual_usdt"] == "0.0000"
    assert full_attr["placebo"]["trials"] == 6
    assert full_attr["placebo"]["p_veto"] > 0.0
    assert lab["blind_audit"] is not None
    assert len(lab["cost_efficiency_frontier"]) == 3

    # HTTP route checks: extra="forbid" -> 422, superadmin auth enforced
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_superadmin", lambda _tok: {"username": "root", "role": "superadmin"})
    client = TestClient(app_mod.app)
    bad = client.post(
        "/api/v1/admin/strategy-workbench/ai-attribution/run",
        json={**req.model_dump(mode="json"), "rogue_field": True},
    )
    assert bad.status_code == 422


@pytest.fixture
def offline_lab(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    edition = get_edition()
    account = f"{edition.venue}:demo:lab"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    _install_synthetic_v3_candidates(monkeypatch, symbol)
    ver = save_version(freeze_draft(StrategyDraft(
        name="Review probe", mode="candidate_portfolio_v3", cadence_minutes=240,
        exit_policy="managed", veto_mode="deterministic",
    )))
    start, end = date(2026, 5, 1), date(2026, 5, 4)
    wh = MarketReplayWarehouse(tmp_path / DEFAULT_DB_PATH.name)
    _seed_trending_candles(wh, edition.venue, symbol, start, end)

    def run(fn, **opts):
        req = AIAttributionLabRequest(
            version_id=ver["id"], symbols=[symbol], start=start, end=end,
            use_calibrated_costs=False, run_placebo=False, cache_policy="no_write", **opts,
        )
        return run_ai_attribution_lab(
            req, venue=edition.venue, risk=jobs._risk_snapshot(), llm_call_fn=fn,
            warehouse=wh, account_scope=account,
        )
    return run, account, ver["id"]


def _answer(messages, verdict):
    candidates = json.loads(messages[-1]["content"])["candidates"]
    return (
        {"veto_reviews": {c["review_key"]: {"verdict": verdict} for c in candidates}},
        {"prompt_tokens": 100, "completion_tokens": 30, "cost_usd": "0.02"},
    )


def test_attribution_matches_actual_fills_and_candidate_decisions(offline_lab):
    run, _, _ = offline_lab
    report = run(lambda messages, **kw: _answer(messages, "VETO"))
    baseline = report["arms"]["quant_baseline"]["metrics"]
    assert baseline["total_trades"] > 0
    assert "UNKNOWN" not in report["arms"]["quant_baseline"]["by_symbol_breakdown"]
    assert report["arms"]["ai_full"]["metrics"]["total_trades"] == 0
    attr = report["attributions"]["ai_full"]
    matrix = attr["veto_confusion_matrix"]
    assert matrix["tp_avoided_loss_count"] + matrix["fp_missed_profit_count"] == baseline["total_trades"]
    assert Decimal(attr["waterfall"]["veto_direct_usdt"]) > 0
    assert attr["waterfall"]["slot_equity_cascade_usdt"] == "0.00"
    assert attr["waterfall"]["unmatched_baseline_usdt"] == "0.00"
    assert all(t["decision_id"] for t in baseline["trades"])


def test_omitted_decisions_cannot_earn_ai_credit(offline_lab):
    run, _, _ = offline_lab
    report = run(lambda **kw: {"macro_assessment": "OK", "veto_reviews": {}})
    health = report["arms"]["ai_full"]["inference_health"]
    assert report["attributions"]["ai_full"]["usable"] is False
    assert health["succeeded_batches"] == 0
    assert health["failed_batches"] == health["attempted_batches"]
    assert health["inference_coverage_pct"] == 0
    assert health["fail_closed_candidates"] == health["eligible_candidates_total"] > 0
    assert health["genuine_veto"] == 0
    assert report["attributions"]["ai_full"]["veto_confusion_matrix"]["fail_closed_dropped_count"] > 0


@pytest.mark.parametrize("timeout", [True, False])
def test_one_shared_attempt_limit_across_modes_and_replicates(offline_lab, timeout):
    run, _, _ = offline_lab
    attempts = []

    def call(messages, **kw):
        attempts.append(1)
        if timeout:
            raise TimeoutError("offline")
        return _answer(messages, "VETO")

    report = run(call, max_llm_calls=1, modes=["ai_entry_only", "ai_full", "blind_audit"], repeat_trials=2)
    assert len(attempts) == 1
    assert report["budget_usage"]["attempts"] == 1
    assert report["budget_usage"]["budget_halted"]


def test_rejected_review_does_not_mutate_active_or_history(offline_lab, monkeypatch):
    from astra_backend import strategy_review as sr

    _, account, vid = offline_lab
    jid = "a" * 32
    jobs._dir().mkdir(exist_ok=True)
    (jobs._dir() / f"{jid}.json").write_text(json.dumps({
        "account_scope": account, "id": jid, "status": "completed",
        "report": {"venue": get_edition().venue, "arms": [{"version_id": "other"}]},
    }))
    review = sr.strategy_review(account, vid, jid)
    assert review["verdict"]["status"] == "reject"
    with pytest.raises(wb.StrategyChanged):
        sr.activate_reviewed(account, vid, expected=None, actor="test", reason="probe",
                             job_id=jid, review_id=review["review_id"])
    from astra_backend.routers.strategy import workbench as router

    monkeypatch.setattr(router, "require_superadmin", lambda _tok: {"username": "root"})
    monkeypatch.setattr(router, "account_key", lambda: account)
    client = TestClient(app_mod.app)
    response = client.post("/api/v1/admin/strategy-workbench/activation", json={
        "account_scope": account, "job_id": jid, "version_id": vid,
        "review_id": review["review_id"], "expected_version": None,
    })
    assert response.status_code == 409
    from astra_backend.agent import change_control, proposal_apply

    item = {"domain": "strategy", "action": "activate_version", "payload": {
        "version_id": vid, "account_scope": account, "review_id": review["review_id"], "job_id": jid,
    }}
    with pytest.raises(change_control.Conflict, match="Review rejected"):
        proposal_apply._apply_single_item(item, "superadmin")
    assert not wb.active_strategy(account)
    assert not wb.list_versions(account)["activation_history"]


def test_review_binds_real_negative_lab_result(offline_lab):
    from astra_backend import strategy_review as sr
    from astra_backend.attribution import jobs as lab_jobs

    run, account, vid = offline_lab
    report = run(lambda messages, **kw: _answer(messages, "APPROVE"))
    jid = "b" * 32
    lab_jobs._dir().mkdir(exist_ok=True)
    (lab_jobs._dir() / f"{jid}.json").write_text(json.dumps({
        "account_scope": account, "id": jid, "status": "completed", "report": report,
    }))
    review = sr.strategy_review(account, vid, None, lab_job_id=jid)
    attr = report["attributions"]["ai_full"]
    assert review["ai_lab"]["net_ai_value_usdt"] == attr["net_ai_value_usdt"]
    assert review["ai_lab"]["actual_llm_cost_usd"] == attr["actual_llm_cost_usd"]
    assert "ai_lab_negative_net_value" in review["gaps"]


def test_budget_confirmation_binds_modes_repeats_account_and_limits(offline_lab, monkeypatch, tmp_path):
    from astra_backend import strategy_replay
    from astra_backend.routers.strategy import workbench as router

    _, account, vid = offline_lab
    monkeypatch.setattr(strategy_replay, "config_path", lambda *_: tmp_path / "config.json")
    monkeypatch.setattr(strategy_replay, "resolve_strategy_model", lambda *_: {"model": "deepseek-chat"})
    monkeypatch.setattr(router, "require_superadmin", lambda _tok: {"username": "root"})
    monkeypatch.setattr(router, "account_key", lambda: account)
    client = TestClient(app_mod.app)
    root = "/api/v1/admin/strategy-workbench/ai-attribution"
    payload = dict(version_id=vid, start="2026-05-01", end="2026-05-04",
                   symbols=[get_edition().btc_symbol], use_calibrated_costs=False,
                   modes=["ai_full", "blind_audit"], repeat_trials=2)
    estimate = client.post(root + "/preflight", json=payload)
    assert estimate.status_code == 200, estimate.text
    result = estimate.json()
    assert result["account_scope"] == account
    assert result["ready"] and len(result["arms"]) == 2
    assert result["total_estimated_calls"] == 2 * result["arms"][0]["estimated_calls_upper"] > 0
    once = client.post(root + "/preflight", json={**payload, "repeat_trials": 1}).json()
    assert once["total_estimated_calls"] * 2 == result["total_estimated_calls"]
    excessive = client.post(root + "/preflight", json={**payload, "max_llm_calls": 1}).json()
    assert not excessive["ready"]
    for route in ("/jobs", "/run"):
        assert client.post(root + route, json=payload).status_code == 422
        stale = {**payload, "budget_confirmation": once["budget_confirmation"]}
        assert client.post(root + route, json=stale).status_code == 400
    from astra_backend.attribution.jobs import confirm_ai_lab
    assert confirm_ai_lab(AIAttributionLabRequest(**payload), result["budget_confirmation"]) == account


def test_blind_no_comparable_answers_and_invalid_duplicate_veto():
    from astra_backend.brain.veto import parse_v3_veto_response
    from astra_backend.replay.anonymizer import compute_blind_audit

    cand = {"inst_id": "BTC-USDT-SWAP", "candidate_id": "c1"}
    for raw in ({"c1": {"verdict": "INVALID"}}, {"c1": {"verdict": "VETO"}, "BTC": {"verdict": "APPROVE"}}):
        parsed = parse_v3_veto_response({"veto_reviews": raw}, [cand])
        assert parsed["veto_reviews"]["BTC-USDT-SWAP"]["decision_source"] == "fail_closed_error"
    assert compute_blind_audit({}, {})["verdict_flip_rate_pct"] is None


@pytest.mark.parametrize("status", [400, 503])
def test_replay_transport_does_not_retry_underneath_budget(monkeypatch, status):
    from io import BytesIO
    from urllib.error import HTTPError

    from astra_backend.llm import call, transport

    requests = []

    def reject(req, **kwargs):
        requests.append(json.loads(req.data))
        raise HTTPError(req.full_url, status, "offline", {}, BytesIO(b"invalid parameter temperature"))

    monkeypatch.setattr(transport, "safe_llm_urlopen", reject)
    monkeypatch.setattr(transport, "validate_llm_url", lambda *a, **kw: None)
    monkeypatch.setattr(call, "record_runtime_outcome", lambda *a, **kw: None)
    runtime = {"model": "deepseek-chat", "request_attempts": 3, "api_format": "openai_chat",
               "base_url": "https://offline.invalid", "fallback_model_ids": ["other"]}
    with pytest.raises(RuntimeError):
        call.execute_llm_request(lambda: runtime, lambda _: runtime, lambda _: None,
                                 [{"role": "user", "content": "probe"}], replay_output_limit=512)
    assert len(requests) == 1
    assert requests[0].get("max_tokens", requests[0].get("max_completion_tokens")) == 512


def test_cached_answers_keep_economic_cost_and_future_reviews_cannot_match():
    ts = _ms(date(2026, 1, 1))
    baseline = {"metrics": {"final_equity": "9999", "trades": [
        {"base": "BTC", "pos_side": "long", "opened_ts_ms": ts, "net_pnl": "-1.00"},
    ]}}
    ai = {"metrics": {"final_equity": "10000"}, "token_usage": {"cached_cost_usd": "0.25"},
          "decision_trace": [{"as_of": ts + BAR_MS, "veto_reviews": {"BTC-USDT-SWAP": {"verdict": "VETO"}}}]}
    attr = compute_ai_attribution(baseline_arm=baseline, ai_arm=ai, initial_equity=Decimal("10000"), span_days=1)
    assert attr["waterfall"]["veto_direct_usdt"] == "0.00"
    assert attr["waterfall"]["conservation_residual_usdt"] == "1.0000"
    assert attr["actual_llm_cost_usd"] == "0.000000"
    assert attr["net_ai_value_usdt"] == "0.75"


def test_confirmed_async_job_round_trip_to_review(offline_lab, monkeypatch, tmp_path):
    import time

    from astra_backend import strategy_replay
    from astra_backend.routers.strategy import workbench as router

    _, account, vid = offline_lab
    client = TestClient(app_mod.app)
    root = "/api/v1/admin/strategy-workbench"
    payload = dict(version_id=vid, start="2026-05-01", end="2026-05-04", run_placebo=False,
                   symbols=[get_edition().btc_symbol], use_calibrated_costs=False)
    assert client.post(root + "/ai-attribution/preflight", json=payload).status_code in {401, 403}
    monkeypatch.setenv("ASTRA_LAB_INPROCESS", "1")
    monkeypatch.setattr(strategy_replay, "config_path", lambda *_: tmp_path / "config.json")
    monkeypatch.setattr(strategy_replay, "resolve_strategy_model", lambda *_: {
        "model": "deepseek-chat", "api_key": "offline", "base_url": "https://offline.invalid",
    })
    monkeypatch.setattr(router, "require_superadmin", lambda _tok: {"username": "root"})
    monkeypatch.setattr(router, "require_admin_header", lambda **kw: None)
    monkeypatch.setattr(router, "audit_record", lambda *args, **kwargs: None)
    monkeypatch.setattr(router, "account_key", lambda: account)
    calls = []

    def answer(messages, **kwargs):
        calls.append(1)
        obj, usage = _answer(messages, "APPROVE")
        return json.dumps(obj), "", usage, 10

    monkeypatch.setattr(llm_manager, "execute_llm_request", answer)
    check = client.post(root + "/ai-attribution/preflight", json=payload)
    assert check.status_code == 200 and check.json()["ready"]
    assert not calls
    payload["budget_confirmation"] = check.json()["budget_confirmation"]
    job = client.post(root + "/ai-attribution/jobs", json=payload)
    assert job.status_code == 202, job.text
    jid = job.json()["id"]
    deadline = time.monotonic() + 10
    while True:
        result = client.get(root + "/ai-attribution/jobs/" + jid)
        assert result.status_code == 200, result.text
        detail = result.json()
        if detail["status"] != "running" or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    assert detail["status"] == "completed", detail.get("error")
    assert detail["progress"]["pct"] == 100
    assert detail["report"]["budget_usage"]["attempts"] == len(calls) > 0
    review = client.get(root + "/review", params={"candidate": vid, "lab_job_id": jid})
    assert review.status_code == 200, review.text
    assert review.json()["ai_lab"]["usable"]
    assert "ai_lab_negative_net_value" in review.json()["gaps"]
