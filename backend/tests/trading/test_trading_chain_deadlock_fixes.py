"""Regression tests for the AI trading chain deadlock fixes:

1. Risk-budget confidence calibration band spans all configured tiers (ZH & EN).
2. Payoff-aware Beta-Binomial calibration + regime/playbook aliasing + evidence join.
3. Cancel-order Trace sync & reconcile priority queue preventing stale unresolved starvation.
4. Execution-layer blocks/submissions mirrored into TraceStore ``decision_items``.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.trace_store import TraceStore
from scripts.brain import calibration, risk_budget
from scripts.ledger import evidence_join
from scripts.okx_runtime import OKXEnvironment
from scripts.trader import close_evidence, entry_outcomes, order_lifecycle


def test_risk_budget_confidence_band_covers_tiers_zh_and_en(monkeypatch):
    import scripts.risk_constants as rc

    sample_tiers = [
        {"tier": "low", "confidence_range": [55.0, 65.0], "leverage_range": [2, 4], "risk_scale_r": 0.45,
         "max_hold_hours": 4.8, "chop_hold_hours": 3.6, "time_stop_mult": 0.6, "execution_bias": "post_only_maker"},
        {"tier": "mid", "confidence_range": [65.0, 75.0], "leverage_range": [5, 5], "risk_scale_r": 0.725,
         "max_hold_hours": 8.0, "chop_hold_hours": 6.0, "time_stop_mult": 1.0, "execution_bias": "pullback_limit"},
        {"tier": "high", "confidence_range": [75.0, 100.0], "leverage_range": [7, 8], "risk_scale_r": 1.0,
         "max_hold_hours": 12.0, "chop_hold_hours": 9.0, "time_stop_mult": 1.5, "execution_bias": "smart"},
    ]
    monkeypatch.setattr(rc, "MIN_ENTRY_CONFIDENCE", 55.0)
    monkeypatch.setattr("scripts.trader.confidence_sizing.confidence_tier_plan", lambda *a, **k: sample_tiers)
    monkeypatch.setattr("scripts.prompt_library.active_ai_locale", lambda: "zh-CN")
    zh_budget = risk_budget.build_risk_budget_text(1000.0)
    assert "55% ~ 63%" not in zh_budget
    assert "置信度标定带: 55% ~ 85%" in zh_budget
    assert "试探 55~65%" in zh_budget
    assert "常规 65~75%" in zh_budget
    assert "主攻 ≥75%" in zh_budget

    monkeypatch.setattr("scripts.prompt_library.active_ai_locale", lambda: "en-US")
    en_budget = risk_budget.build_risk_budget_text(1000.0)
    assert "55%~63%" not in en_budget
    assert "calibration band 55%~85%; probe 55~65% / standard 65~75% / high >=75%" in en_budget
    assert "tier>=0%" not in en_budget
    assert "low: 55-65%" in en_budget
    assert "mid: 65-75%" in en_budget
    assert "high: 75-100%" in en_budget

    # Tier-disabled fallback uses wider +15pp band instead of legacy +8pp cap.
    monkeypatch.setattr("scripts.trader.confidence_sizing.confidence_tier_plan", lambda *a, **k: [])
    monkeypatch.setattr("scripts.prompt_library.active_ai_locale", lambda: "zh-CN")
    assert "置信度标定带: 55% ~ 70%" in risk_budget.build_risk_budget_text(1000.0)


def test_calibration_payoff_aware_and_regime_alias():
    # Healthy high-RR account (~50% WR, avgW=18, avgL=10 -> PF=1.8 > 1.0):
    # global fallback must NOT push raw confidence (62%) below 55% gate.
    profitable_rows = [
        {"status": "closed", "pnl": 18.0 if i % 2 == 0 else -10.0, "close_time": f"2026-12-20 10:{i:02d}:00"}
        for i in range(40)
    ]
    cal_profit = calibration.calibrate_confidence(
        62.0, setup_type="trend_continuation", symbol="ETH-USDT-SWAP",
        regime="TREND_EXPANSION", ledger_rows=profitable_rows,
    )
    assert cal_profit >= 62.0

    # One lucky outlier must not mask steady losses under winsorization (3 * median).
    outlier_rows = [{"status": "closed", "pnl": -10.0} for _ in range(19)]
    outlier_rows.append({"status": "closed", "pnl": 500.0})
    cal_outlier = calibration.calibrate_confidence(70.0, ledger_rows=outlier_rows)
    assert cal_outlier < 65.0

    # Old 3-state regime (BULL_TREND) and playbook match new 4-state TREND_EXPANSION.
    aliased_rows = [
        {
            "status": "closed",
            "inst": "BTC",
            "playbook": "trend_continuation",
            "market_regime": "BULL_TREND",
            "pnl": -20.0,
        }
        for _ in range(10)
    ]
    cal_exact = calibration.calibrate_confidence(
        85.0,
        setup_type="trend_continuation",
        symbol="BTC-USDT-SWAP",
        regime="TREND_EXPANSION",
        ledger_rows=aliased_rows,
    )
    assert cal_exact < 60.0

    # Legacy CHOP matches CHOP_MEAN_REVERSION while not matching SQUEEZE_BREAKOUT.
    assert calibration._match_row(
        {"status": "closed", "market_regime": "CHOP"},
        setup_type=None, symbol=None, regime="CHOP_MEAN_REVERSION",
    )
    assert not calibration._match_row(
        {"status": "closed", "market_regime": "CHOP"},
        setup_type=None, symbol=None, regime="SQUEEZE_BREAKOUT",
    )

    # GENERAL placeholder should be treated as empty setup filter.
    assert calibration.calibrate_confidence(80.0, setup_type="GENERAL", ledger_rows=aliased_rows) == 70.0

    # close_evidence + evidence_join preserve playbook, setup_type, and strategy_version.
    ev = close_evidence.build_close_evidence(
        tracker={
            "instId": "BTC-USDT-SWAP",
            "name": "BTC",
            "side": "long",
            "entryTime": "2026-12-20 10:00:00",
            "entryPx": 90000.0,
            "initialStopPx": 88000.0,
            "entry_playbook": "trend_continuation",
            "strategy_version": "v2.1",
            "market_regime": "TREND_EXPANSION",
        },
        position_key="BTC-USDT-SWAP_long",
        exit_cause="硬止损",
        closed_at="2026-12-20 12:00:00",
        venue="okx",
    )
    assert ev["playbook"] == "trend_continuation"
    assert ev["setup_type"] == "trend_continuation"
    assert ev["strategy_version"] == "v2.1"

    enriched, stats = evidence_join.enrich_closed_rows_with_evidence(
        trades=[{
            "inst": "BTC",
            "side": "多",
            "open_time": "2026-12-20 10:00:00",
            "close_time": "2026-12-20 12:00:00",
            "status": "closed",
            "venue": "okx",
        }],
        evidence=[ev],
    )
    assert stats["matched"] == 1
    assert enriched[0]["playbook"] == "trend_continuation"
    assert enriched[0]["setup_type"] == "trend_continuation"
    assert enriched[0]["strategy_version"] == "v2.1"


def test_order_lifecycle_cancel_updates_trace_and_prioritizes_live(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: store)

    now_ms = int(time.time() * 1000)
    stale_ms = now_ms - 72 * 3600 * 1000

    # 1) Expired pending limit order cancel updates TraceStore directly to canceled.
    store.upsert_order_intent(
        client_order_id="t-aq-expired",
        intent_id="intent-exp",
        cycle_id="c1",
        account_key="gate-live",
        venue="gate",
        environment="live",
        inst_id="DOGE_USDT",
        side="buy",
        order_type="post_only",
        state="live",
        venue_order_id="9001",
        requested_sz=10,
        created_ms=now_ms - 120 * 60_000,
    )
    canceled_ids = []

    class FakeRest:
        def pending_orders(self):
            return [{
                "instId": "DOGE_USDT",
                "ordId": "9001",
                "clOrdId": "t-aq-expired",
                "side": "buy",
                "state": "live",
                "ordType": "post_only",
                "cTime": str(now_ms - 120 * 60_000),
                "px": "0.10",
            }]

        def cancel_order(self, inst_id, ord_id):
            canceled_ids.append((inst_id, ord_id))

    cancelled = order_lifecycle.cancel_expired_or_drifted_limit_orders(
        all_factors=[], okx_rest=FakeRest(), now_ms=now_ms, ttl_minutes=60, drift_atr=0,
    )
    assert len(cancelled) == 1
    assert canceled_ids == [("DOGE_USDT", "9001")]
    rows = store.find_order_executions(
        account_key="gate-live", venue="gate", environment="live", client_order_ids={"t-aq-expired"},
    )
    assert rows[0]["state"] == "canceled"

    # 2) _reconcile_missing_orders prioritizes non-unresolved live orders and skips >48h unresolved.
    known = {}
    for i in range(10):
        cid = f"stale-{i}"
        store.upsert_order_intent(
            client_order_id=cid, intent_id=f"is-{i}", cycle_id="c0",
            account_key="gate-live", venue="gate", environment="live",
            inst_id="ETH_USDT", side="buy", order_type="post_only",
            state="unresolved", venue_order_id=f"100{i}", requested_sz=1,
            created_ms=stale_ms,
        )
        known[cid] = {
            "client_order_id": cid, "inst_id": "ETH_USDT", "side": "buy",
            "state": "unresolved", "venue_order_id": f"100{i}",
            "created_ms": stale_ms, "updated_ms": stale_ms,
        }
    known["fresh-unres"] = {
        "client_order_id": "fresh-unres", "inst_id": "ETH_USDT", "side": "buy",
        "state": "unresolved", "venue_order_id": "2001",
        "created_ms": now_ms - 3600_000, "updated_ms": now_ms - 3600_000,
    }
    store.upsert_order_intent(
        client_order_id="fresh-unres", intent_id="if-1", cycle_id="c1",
        account_key="gate-live", venue="gate", environment="live",
        inst_id="ETH_USDT", side="buy", order_type="post_only",
        state="unresolved", venue_order_id="2001", requested_sz=1,
        created_ms=now_ms - 3600_000,
    )
    known["active-live"] = {
        "client_order_id": "active-live", "inst_id": "SOL_USDT", "side": "buy",
        "state": "live", "venue_order_id": "3001",
        "created_ms": now_ms - 600_000, "updated_ms": now_ms,
    }
    store.upsert_order_intent(
        client_order_id="active-live", intent_id="ia-1", cycle_id="c1",
        account_key="gate-live", venue="gate", environment="live",
        inst_id="SOL_USDT", side="buy", order_type="post_only",
        state="live", venue_order_id="3001", requested_sz=1,
        created_ms=now_ms - 600_000,
    )

    queried = []

    class ReconcileRest:
        def orders_history(self, inst_id=None, limit=100):
            return []

        def order_details(self, inst_id, ord_id):
            queried.append((inst_id, ord_id))
            if ord_id == "3001":
                return {"instId": "SOL_USDT", "ordId": "3001", "clOrdId": "active-live", "side": "buy", "state": "canceled"}
            return None

    kept = set()
    order_lifecycle._reconcile_missing_orders(known, set(), store, ReconcileRest(), kept, now_ms=now_ms)
    assert queried == [("SOL_USDT", "3001"), ("ETH_USDT", "2001")]


def test_entry_outcomes_syncs_execution_blocks_to_trace_store(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: store)

    cycle_id = "cycle-abc"
    store.record_cycle(
        cycle_id=cycle_id,
        account_key="demo-key",
        venue="okx",
        environment="demo",
        trigger_type="scheduled",
        as_of_ms=int(time.time() * 1000),
    )
    blocked_id = TraceStore.make_intent_id(cycle_id, "ETH-USDT-SWAP", "entry", "BUY_LONG")
    submitted_id = TraceStore.make_intent_id(cycle_id, "SOL-USDT-SWAP", "entry", "BUY_LONG")
    store.upsert_decision_items(cycle_id, [
        {"intent_id": blocked_id, "inst_id": "ETH-USDT-SWAP", "item_kind": "entry", "action": "BUY_LONG", "status": "selected"},
        {"intent_id": submitted_id, "inst_id": "SOL-USDT-SWAP", "item_kind": "entry", "action": "BUY_LONG", "status": "selected"},
    ])

    env = OKXEnvironment("demo", "demo-key", "", "")
    entry_outcomes.record_entry_outcomes(
        tmp_path,
        decisions={
            "ETH-USDT-SWAP": {
                "time_str": "2026-12-20 20:00:00",
                "policy_hash": "ph1",
                "name": "ETH",
                "decision": {"action": "BUY_LONG", "confidence": 62.0, "decision_intent_id": blocked_id},
            },
            "SOL-USDT-SWAP": {
                "time_str": "2026-12-20 20:00:00",
                "policy_hash": "ph1",
                "name": "SOL",
                "decision": {"action": "BUY_LONG", "confidence": 72.0, "decision_intent_id": submitted_id},
            },
        },
        outcomes={
            "ETH-USDT-SWAP": {"status": "blocked", "reason_code": "confidence_gate", "reason": "校准置信度 52% < 55%"},
            "SOL-USDT-SWAP": {"status": "submitted", "order_id": "777"},
        },
        cancellations=[],
        env=env,
        write_json=lambda path, data: Path(path).write_text(json.dumps(data), encoding="utf-8"),
    )

    detail = store.trace_by_cycle(cycle_id)
    by_id = {item["intent_id"]: item for item in detail["items"]}
    assert by_id[blocked_id]["status"] == "blocked"
    assert by_id[blocked_id]["reject_stage"] == "execution"
    assert by_id[blocked_id]["reject_code"] == "confidence_gate"
    assert "校准置信度" in by_id[blocked_id]["reject_detail"]
    assert by_id[submitted_id]["status"] == "submitted"
