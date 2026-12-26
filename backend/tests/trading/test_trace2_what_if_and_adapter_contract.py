"""Milestone 5 regression suite: TraceStore 2.0, What-If Exit Lab, Causal Evolution 2.0, Brain Decoupling & Execution Contract."""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3

import pytest


# ---------------------------------------------------------------------------
# 1. TraceStore 2.0 migrations, injected lessons, close metrics & taxonomy
# ---------------------------------------------------------------------------

def test_tracestore2_migration_injected_lessons_close_metrics_and_intent_kind(tmp_path):
    from astra_backend.trace_store import TraceStore

    db_path = tmp_path / "legacy_trace.db"
    # Simulate a pre-M5 legacy database lacking injected_lesson_ids_json and intent_kind
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE decision_cycles (
            cycle_id TEXT PRIMARY KEY,
            account_key TEXT NOT NULL,
            venue TEXT NOT NULL,
            environment TEXT NOT NULL,
            strategy_version_id TEXT,
            strategy_schema TEXT,
            trigger_type TEXT NOT NULL,
            as_of_ms INTEGER NOT NULL,
            snapshot_hash TEXT NOT NULL,
            snapshot_blob BLOB,
            model_call_id INTEGER,
            prompt_fingerprint TEXT,
            plan_json TEXT,
            macro_assessment TEXT,
            status TEXT NOT NULL,
            error TEXT,
            latency_ms INTEGER,
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            tokens_cached INTEGER NOT NULL DEFAULT 0,
            created_ms INTEGER NOT NULL
        );
        CREATE TABLE order_intents (
            client_order_id TEXT PRIMARY KEY,
            intent_id TEXT NOT NULL,
            cycle_id TEXT NOT NULL,
            account_key TEXT NOT NULL,
            venue TEXT NOT NULL,
            environment TEXT NOT NULL,
            strategy_version_id TEXT,
            inst_id TEXT NOT NULL,
            side TEXT NOT NULL,
            pos_side TEXT,
            order_type TEXT NOT NULL,
            venue_order_id TEXT,
            planned_px REAL,
            fill_px REAL,
            slippage_bps REAL,
            requested_sz REAL,
            filled_sz REAL NOT NULL DEFAULT 0,
            fee_usdt REAL NOT NULL DEFAULT 0,
            state TEXT NOT NULL,
            protection_state TEXT NOT NULL,
            protection_algo_ids_json TEXT,
            created_ms INTEGER NOT NULL,
            updated_ms INTEGER NOT NULL
        );
    """)
    conn.commit()
    conn.close()

    store = TraceStore(db_path=db_path)
    cid = store.record_cycle(
        account_key="acct1",
        venue="okx",
        environment="demo",
        trigger_type="scheduled",
        as_of_ms=1_700_000_000_000,
        injected_lesson_ids=["L-001", "L-002"],
    )
    cyc = store.get_cycle(cid, include_snapshot=False)
    assert cyc is not None
    assert cyc["injected_lesson_ids"] == ["L-001", "L-002"]

    store.upsert_order_intent(
        client_order_id="ord_open_1",
        intent_id="int_1",
        cycle_id=cid,
        account_key="acct1",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        intent_kind="entry",
        planned_px=100.0,
        fill_px=100.05,
        slippage_bps=5.0,
        state="filled",
    )
    store.upsert_order_intent(
        client_order_id="CL_close_1",
        intent_id="close_1",
        cycle_id=cid,
        account_key="acct1",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="sell",
        pos_side="long",
        order_type="market_close",
        intent_kind="close",
        state="filled",
    )
    uid = store.open_or_resolve_position(
        account_key="acct1",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=1_700_000_000_000,
        open_px=100.0,
        initial_sz=1.0,
        initial_sl_px=95.0,  # 1R = 5.0
        open_cycle_id=cid,
        open_client_order_id="ord_open_1",
        hwm=110.0,  # MFE = +2.0R
        lwm=98.0,   # MAE = -0.4R
    )
    store.close_position_lifecycle(
        uid,
        close_px=105.0,  # Realized = +1.0R -> give_back = 1.0R, efficiency = 50%
        close_cause="chandelier_trail",
        gross_pnl=5.0,
        open_fee=0.05,
        close_fee=0.05,
        net_pnl=4.9,
    )
    closed = store.query_closed_positions(account_key="acct1")
    assert len(closed) == 1
    row = closed[0]
    assert row["mfe_r"] == pytest.approx(2.0)
    assert row["mae_r"] == pytest.approx(-0.4)
    assert row["give_back_r"] == pytest.approx(1.0)
    assert row["exit_efficiency_pct"] == pytest.approx(50.0)
    assert row["entry_slippage_bps"] == pytest.approx(5.0)
    assert row["gross_pnl"] == pytest.approx(5.0)


def test_unified_exit_cause_taxonomy_across_canonical_exit_quality_and_lesson_health():
    from scripts.evolution.exit_quality import CAUSE_LABELS
    from scripts.evolution.lesson_health import _EXIT_WORDS
    from scripts.ledger.canonical import infer_exit_reason_code

    for cause in ("chandelier_trail", "structure_invalidation", "range_target", "risk_cut"):
        assert infer_exit_reason_code({"exit_cause": cause}) == cause
        assert cause in CAUSE_LABELS
        assert cause in _EXIT_WORDS.values()


# ---------------------------------------------------------------------------
# 2. What-If Exit Counterfactual Lab
# ---------------------------------------------------------------------------

def test_what_if_exit_lab_quantifies_policy_deltas(tmp_path):
    from astra_backend.evolution.what_if_exit import SUPPORTED_EXIT_POLICIES, run_what_if_exit_lab
    from astra_backend.trace_store import TraceStore

    store = TraceStore(db_path=tmp_path / "whatif.db")
    uid = store.open_or_resolve_position(
        account_key="acct1",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        pos_side="long",
        open_ts_ms=1_700_000_000_000,
        open_px=100.0,
        initial_sz=1.0,
        initial_sl_px=95.0,  # 1R = 5.0 -> 2R = 110.0, TP1(1.5R) = 107.5
        hwm=112.0,
        lwm=99.0,
    )
    # Actual trade gave everything back and stopped out at 95.0 (-1.0R)
    store.close_position_lifecycle(uid, close_px=95.0, close_cause="hard_stop", net_pnl=-5.0)

    bars = [
        {"ts_ms": 1_700_000_060_000, "high": 108.0, "low": 99.5, "close": 107.8},  # hits TP1 (107.5)
        {"ts_ms": 1_700_000_120_000, "high": 111.0, "low": 107.0, "close": 110.5},  # hits 2R (110.0)
        {"ts_ms": 1_700_000_180_000, "high": 109.0, "low": 94.0, "close": 95.0},   # crashes back
    ]
    report = run_what_if_exit_lab(
        trace_store=store,
        account_key="acct1",
        bars_by_uid={uid: bars},
    )
    assert report["evaluated_positions"] == 1
    assert report["actual_baseline"]["mean_r"] < 0
    by_pol = {p["policy"]: p for p in report["policies"]}
    assert set(by_pol.keys()) == set(SUPPORTED_EXIT_POLICIES)
    assert by_pol["fixed_rr_2r"]["mean_r"] > 1.8
    assert by_pol["fixed_rr_2r"]["delta_expectancy_r"] > 2.5
    assert by_pol["tp1_be_runner"]["mean_r"] > 0.5


# ---------------------------------------------------------------------------
# 3. Causal Self-Evolution 2.0 & Append-Only Proposal Gate
# ---------------------------------------------------------------------------

def test_causal_lesson_attribution_and_versioned_proposal_gate(tmp_path):
    from astra_backend.evolution.causal_lessons import evaluate_causal_lesson_impact
    from astra_backend.evolution.proposal_gate import (
        append_versioned_proposal,
        evaluate_proposal_gate,
        load_proposal_queue,
    )
    from astra_backend.trace_store import TraceStore
    from scripts.evolution.lesson_health import refresh_lesson_health

    store = TraceStore(db_path=tmp_path / "causal.db")
    # 5 treated wins with lesson L-GOOD, 5 control losses without L-GOOD
    for i in range(5):
        c_t = store.record_cycle(
            account_key="acct1", venue="okx", environment="demo",
            trigger_type="scheduled", as_of_ms=1_700_000_000_000 + i * 1000,
            injected_lesson_ids=["L-GOOD"],
        )
        u_t = store.open_or_resolve_position(
            account_key="acct1", venue="okx", environment="demo",
            inst_id=f"SYM{i}-USDT-SWAP", pos_side="long",
            open_ts_ms=1_700_000_000_000 + i * 1000, open_px=100.0,
            initial_sz=1.0, initial_sl_px=95.0, open_cycle_id=c_t,
        )
        store.close_position_lifecycle(u_t, close_px=110.0, net_pnl=10.0, close_cause="momentum_tp")

        c_c = store.record_cycle(
            account_key="acct1", venue="okx", environment="demo",
            trigger_type="scheduled", as_of_ms=1_700_001_000_000 + i * 1000,
            injected_lesson_ids=[],
        )
        u_c = store.open_or_resolve_position(
            account_key="acct1", venue="okx", environment="demo",
            inst_id=f"CTL{i}-USDT-SWAP", pos_side="long",
            open_ts_ms=1_700_001_000_000 + i * 1000, open_px=100.0,
            initial_sz=1.0, initial_sl_px=95.0, open_cycle_id=c_c,
        )
        store.close_position_lifecycle(u_c, close_px=95.0, net_pnl=-5.0, close_cause="hard_stop")

    impact = evaluate_causal_lesson_impact("L-GOOD", trace_store=store, min_samples_per_arm=5)
    assert impact["sufficient_evidence"] is True
    assert impact["win_rate_delta_pct"] == pytest.approx(100.0)
    assert impact["expectancy_delta_r"] == pytest.approx(3.0)

    updated, _changes = refresh_lesson_health(
        [{"id": "L-GOOD", "rule_text": "不要追空", "enabled": True}],
        closed_trades=[],
        min_sample=10,
        trace_store=store,
    )
    assert updated[0]["causal_impact"]["sufficient_evidence"] is True
    assert updated[0]["health_score"] >= 80.0

    # Proposal gate blocks negative / insufficient samples and approves robust positive R series
    bad_gate = evaluate_proposal_gate([0.2, -0.5, 0.1], min_samples=10)
    assert bad_gate["approved"] is False
    good_samples = [0.8, 1.2, -0.4, 0.9, 1.1, 0.7, -0.3, 1.0, 0.6, 0.9, 1.3, -0.2, 0.8, 1.1, 0.5]
    good_gate = evaluate_proposal_gate(good_samples, min_samples=15, max_drawdown_r=2.0)
    assert good_gate["approved"] is True and good_gate["bootstrap_ci_95"][0] > 0.0

    # Append-only versioned queue never overwrites v1 when appending v2
    e1 = append_versioned_proposal({"proposal_key": "exit_policy_x", "note": "v1"}, r_samples=good_samples, root=tmp_path)
    e2 = append_versioned_proposal({"proposal_key": "exit_policy_x", "note": "v2"}, r_samples=good_samples, root=tmp_path)
    assert e1["version"] == 1 and e2["version"] == 2
    assert e1["status"] == "ready_for_promotion"
    q = load_proposal_queue(root=tmp_path)
    assert len(q["proposals"]) == 2


# ---------------------------------------------------------------------------
# 4. Architecture Decoupling & Unified Adapter Execution Contract
# ---------------------------------------------------------------------------

def test_order_risk_first_import_keeps_calibration_available():
    import subprocess
    import sys

    # A warm module cache hides the order_risk -> calibration -> allocator cycle.
    subprocess.run(
        [sys.executable, "-c", """
import tests
import scripts.order_risk as risk
import astra_backend.brain.calibration as calibration
assert risk._net_expected_value_r is calibration.net_expected_value_r
"""],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=30,
    )


def test_brain_kernels_decoupled_and_zero_reverse_imports():
    import astra_backend.brain.calibration as ab_cal
    import astra_backend.brain.entry_watches as ab_ew
    import astra_backend.brain.portfolio_allocator as ab_pa
    import astra_backend.brain.portfolio_v2 as ab_p2
    import astra_backend.brain.veto as ab_veto
    import scripts.brain.calibration as sc_cal
    import scripts.brain.entry_watches as sc_ew
    import scripts.brain.portfolio_allocator as sc_pa
    import scripts.brain.portfolio_v2 as sc_p2
    import scripts.brain.veto as sc_veto

    # Module-identity shims ensure monkeypatches on either path hit the exact same module
    assert sc_pa is ab_pa
    assert sc_p2 is ab_p2
    assert sc_veto is ab_veto
    assert sc_ew is ab_ew
    assert sc_cal is ab_cal

    # Verify zero reverse imports of migrated kernels inside backend/astra_backend/
    backend_pkg = Path(__file__).resolve().parents[2] / "astra_backend"
    pattern = re.compile(r"from\s+scripts\.brain\.(portfolio_allocator|portfolio_v2|veto|entry_watches|calibration)\b")
    offenders = [
        str(p.relative_to(backend_pkg))
        for p in backend_pkg.rglob("*.py")
        if "__pycache__" not in p.parts and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_unified_execution_contract_and_hedge_leg_indexing():
    from astra_backend.exchanges.base import ExchangeCapabilityError
    from astra_backend.exchanges.execution_contract import (
        ExecutionContract,
        UnifiedExecutionClient,
        index_positions_by_leg,
    )

    class _StubAdapter:
        venue = "stub"

        def place_order(self, **kwargs):
            return {"ordId": "1", **kwargs}

        def amend_order(self, symbol, order_id, **kwargs):
            return {"ordId": order_id, "amended": True}

        def cancel_order(self, symbol, order_id):
            return {"ordId": order_id, "canceled": True}

        def fetch_order(self, order_id):
            return {"ordId": order_id, "state": "filled"}

        def open_orders(self, symbol=None):
            return [{"ordId": "2", "instId": symbol or "BTC-USDT-SWAP"}]

        def positions(self):
            return [
                {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "2"},
                {"instId": "BTC-USDT-SWAP", "posSide": "short", "pos": "1"},
            ]

        def account_snapshot(self):
            return {"available_usdt": 1000.0}

        def attach_protective_orders(self, symbol, pos_side, size, **kwargs):
            return {"algoId": "a1"}

        def amend_price_order(self, symbol, algo_id, new_stop_price):
            return {"algoId": algo_id, "sl": new_stop_price}

        def cancel_price_order(self, algo_id):
            return {"algoId": algo_id, "canceled": True}

        def fetch_position_close(self, symbol=None, limit=50):
            return [{"instId": symbol or "BTC-USDT-SWAP", "pnl": 10.0}]

    client = UnifiedExecutionClient(_StubAdapter())
    assert isinstance(client, ExecutionContract)
    assert client.place_order("BTC-USDT-SWAP", "buy", 1.0)["ordId"] == "1"
    assert client.order_details("BTC-USDT-SWAP", order_id="1")["state"] == "filled"
    assert client.balances()["available_usdt"] == 1000.0
    assert client.amend_sl("BTC-USDT-SWAP", "a1", 99.0)["sl"] == 99.0
    assert client.cancel_algo("BTC-USDT-SWAP", "a1")["canceled"] is True

    # Hedge-mode leg indexing isolates simultaneous long & short without collision
    legs = index_positions_by_leg(client.positions())
    assert set(legs.keys()) == {("BTC-USDT-SWAP", "long"), ("BTC-USDT-SWAP", "short")}

    # Fail-closed when adapter lacks capability
    bare = UnifiedExecutionClient(object())
    with pytest.raises(ExchangeCapabilityError):
        bare.place_order("BTC-USDT-SWAP", "buy", 1.0)


def test_workbench_m5_api_routes_shadow_arms_what_if_and_causal_lessons(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from astra_backend.routers.strategy import workbench as wb_api
    from astra_backend.trace_store import TraceStore

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(wb_api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(wb_api, "require_superadmin", lambda _: {"username": "tester"})
    monkeypatch.setattr(wb_api, "audit_record", lambda *_: None)
    monkeypatch.setattr(wb_api, "account_key", lambda: "okx:demo:acct_api")
    store = TraceStore(db_path=tmp_path / "trace_api.db")
    monkeypatch.setattr(wb_api, "get_trace_store", lambda: store)

    app = FastAPI()
    app.include_router(wb_api.router)
    client = TestClient(app)

    # Extra unknown field rejected (ConfigDict(extra="forbid"))
    r_extra = client.post(
        "/api/v1/admin/strategy-workbench/shadow/arms",
        json={"candidate_version_id": "v1", "unexpected": True},
    )
    assert r_extra.status_code == 422

    # Start & stop parallel shadow arm
    monkeypatch.setattr(
        wb_api,
        "start_shadow_arm",
        lambda acct, vid, **kw: {"arm_id": kw.get("arm_id") or "arm_1", "status": "active", "candidate_version_id": vid},
    )
    monkeypatch.setattr(
        wb_api,
        "stop_shadow_arm",
        lambda acct, arm_id: {"arm_id": arm_id, "status": "stopped"},
    )
    r_start = client.post(
        "/api/v1/admin/strategy-workbench/shadow/arms",
        json={"candidate_version_id": "ver_x", "arm_id": "arm_x"},
    )
    assert r_start.status_code == 200
    assert r_start.json()["arm"]["arm_id"] == "arm_x"

    r_stop = client.post("/api/v1/admin/strategy-workbench/shadow/arms/arm_x/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["arm"]["status"] == "stopped"

    # What-If Exits & Causal Lessons endpoints return structured JSON
    r_wi = client.get("/api/v1/admin/strategy-workbench/what-if-exits")
    assert r_wi.status_code == 200
    assert "policies" in r_wi.json() and len(r_wi.json()["policies"]) == 4

    r_cl = client.get("/api/v1/admin/strategy-workbench/causal-lessons")
    assert r_cl.status_code == 200
    assert "lessons" in r_cl.json() and "proposal_queue" in r_cl.json()
