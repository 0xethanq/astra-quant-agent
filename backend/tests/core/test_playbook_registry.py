"""Tests for v1.0.1 Playbook Lifecycle Registry, Scorecard, Promotion Gates & Workbench/Copilot Wiring."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from astra_backend import playbook_registry as pr
from astra_backend.trace_store import TraceStore


def test_playbook_catalog_defaults_and_version_effective_policy(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))

    reg = pr.load_playbook_registry(root=tmp_path)
    pb = reg["playbooks"]
    assert pb["S4_DONCHIAN_BREAKOUT"]["state"] == "ACTIVE"
    assert pb["S5_TREND_PULLBACK"]["state"] == "ACTIVE"
    assert pb["CUSTOM_4H_RULES"]["state"] == "ACTIVE"
    assert pb["shock_confirm_fade"]["state"] == "SHADOW_ONLY"
    assert pb["shock_continuation"]["state"] == "SHADOW_ONLY"
    assert pb["wide_range_repricing"]["state"] == "SHADOW_ONLY"

    pol_default = pr.effective_playbook_policy(root=tmp_path)
    assert pol_default["S4_DONCHIAN_BREAKOUT"]["shadow_only"] is False
    assert pol_default["S4_DONCHIAN_BREAKOUT"]["risk_multiplier"] == pytest.approx(1.0)
    assert pol_default["shock_confirm_fade"]["shadow_only"] is True
    assert pol_default["shock_confirm_fade"]["risk_multiplier"] == 0.0

    # Version toggles promote experimental/range playbooks cleanly to CANARY (0.5x) without touching disk
    pol_ver = pr.effective_playbook_policy(
        {
            "allow_experimental_playbooks": True,
            "include_range_repricing": True,
            "playbook_overrides": {"CUSTOM_4H_RULES": "disabled"},
        },
        root=tmp_path,
    )
    assert pol_ver["shock_confirm_fade"]["state"] == "CANARY"
    assert pol_ver["shock_confirm_fade"]["shadow_only"] is False
    assert pol_ver["shock_confirm_fade"]["risk_multiplier"] == pytest.approx(0.25)
    assert pol_ver["wide_range_repricing"]["state"] == "CANARY"
    assert pol_ver["CUSTOM_4H_RULES"]["disabled"] is True
    assert pol_ver["CUSTOM_4H_RULES"]["risk_multiplier"] == 0.0


def test_promotion_gate_blocks_unverified_jump_and_permits_after_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))

    # Experimental playbook starts SHADOW_ONLY: cannot jump directly to ACTIVE or CANARY without sample & positive expectancy
    gate_canary = pr.evaluate_playbook_promotion_gate("shock_confirm_fade", "CANARY", root=tmp_path)
    assert gate_canary["allowed"] is False
    assert gate_canary["blockers"]

    gate_active = pr.evaluate_playbook_promotion_gate("shock_confirm_fade", "ACTIVE", root=tmp_path)
    assert gate_active["allowed"] is False

    # Downgrade / Demote always allowed
    gate_demote = pr.evaluate_playbook_promotion_gate("S4_DONCHIAN_BREAKOUT", "DEMOTED", root=tmp_path)
    assert gate_demote["allowed"] is True

    # Feed >=25 positive shadow trades (with realistic notional & gross bps) -> CANARY promotion unlocks
    pos_shadow = [
        {
            "playbook": "shock_confirm_fade",
            "entry_price": 100.0,
            "contracts": 10.0,
            "ct_val": 1.0,
            "gross_pnl": 12.8,
            "net_pnl": 12.0,
            "fee": 0.8,
        }
        for _ in range(26)
    ]
    gate_canary_ok = pr.evaluate_playbook_promotion_gate(
        "shock_confirm_fade", "CANARY", root=tmp_path, shadow_trades=pos_shadow,
    )
    assert gate_canary_ok["allowed"] is True

    # Direct SHADOW_ONLY -> ACTIVE still blocked (must stage via CANARY first)
    gate_skip = pr.evaluate_playbook_promotion_gate(
        "shock_confirm_fade", "ACTIVE", root=tmp_path, shadow_trades=pos_shadow,
    )
    assert gate_skip["allowed"] is False
    assert any("CANARY" in b for b in gate_skip["blockers"])

    # Move to CANARY first, then verify scorecard shows live/shadow blend & Bayesian weight
    saved = pr.save_playbook_override("shock_confirm_fade", state="CANARY", weight=0.8, note="shadow pass", root=tmp_path)
    assert saved["state"] == "CANARY"
    assert saved["weight"] == pytest.approx(0.8)

    scorecard = pr.compute_playbook_scorecards(root=tmp_path, shadow_trades=pos_shadow)
    cards = {c["playbook"]: c for c in scorecard["playbooks"]}
    assert cards["shock_confirm_fade"]["shadow_trades"] == 26
    assert cards["shock_confirm_fade"]["bayesian_win_rate"] > 0.8
    assert cards["shock_confirm_fade"]["bayesian_weight"] > 0.7


def test_workbench_playbook_and_funnel_routes_and_copilot_tools(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from astra_backend.agent import proposals, tools_read, tools_write
    from astra_backend.agent.store import AgentStore
    from astra_backend.routers.strategy import workbench as api

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(api, "require_admin_header", lambda **_: None)
    monkeypatch.setattr(api, "require_superadmin", lambda _: {"username": "tester"})
    monkeypatch.setattr(api, "audit_record", lambda *_: None)
    monkeypatch.setattr(api, "account_key", lambda: "okx:demo:acct1")

    with patch.object(pr, "config_path", return_value=tmp_path / "trading_settings.json"):
        app = FastAPI()
        app.include_router(api.router)
        client = TestClient(app)

        # GET /playbooks
        r1 = client.get("/api/v1/admin/strategy-workbench/playbooks")
        assert r1.status_code == 200
        assert len(r1.json()["playbooks"]) == len(pr.PLAYBOOK_CATALOG)

        # Blocked promotion returns 400
        r_bad = client.post(
            "/api/v1/admin/strategy-workbench/playbooks/shock_confirm_fade/promote",
            json={"target_state": "CANARY"},
        )
        assert r_bad.status_code == 400

        # Valid weight update / force promotion works and records override
        r_ok = client.post(
            "/api/v1/admin/strategy-workbench/playbooks/S4_DONCHIAN_BREAKOUT/promote",
            json={"target_state": "ACTIVE", "weight": 1.15, "note": "boost"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["updated"]["weight"] == pytest.approx(1.15)

        # GET /opportunity-funnel
        r_empty = client.get("/api/v1/admin/strategy-workbench/opportunity-funnel")
        assert r_empty.status_code == 200
        assert r_empty.json()["has_report"] is False

        funnel_file = tmp_path / "opportunity_funnel_latest.json"
        funnel_file.write_text(json.dumps({
            "cycle_id": "cyc_1",
            "strategy_mode": "candidate_portfolio_v3",
            "tokens_saved": True,
            "funnel": [{"candidate_id": "c1", "playbook": "S4_DONCHIAN_BREAKOUT", "selected": True}],
        }), encoding="utf-8")

        with patch("astra_backend.trading_settings.config_path", return_value=tmp_path / "trading_settings.json"):
            r_full = client.get("/api/v1/admin/strategy-workbench/opportunity-funnel")
            assert r_full.status_code == 200
            assert r_full.json()["has_report"] is True
            assert r_full.json()["cycle_id"] == "cyc_1"

        # Copilot tools: inspect_opportunity_funnel, inspect_playbook_scorecard, propose_playbook_state
        schema_names = {s["name"] for s in tools_read.READ_TOOL_SCHEMAS}
        assert "inspect_opportunity_funnel" in schema_names
        assert "inspect_playbook_scorecard" in schema_names

        with patch.object(tools_read, "_read_data_json", return_value={"cycle_id": "cyc_9", "funnel": []}):
            res_f = tools_read.execute_read_tool("inspect_opportunity_funnel", {})
            assert res_f["ok"] is True and res_f["cycle_id"] == "cyc_9"

        res_pb = tools_read.execute_read_tool("inspect_playbook_scorecard", {})
        assert res_pb["ok"] is True
        assert any(p["playbook"] == "S4_DONCHIAN_BREAKOUT" for p in res_pb["playbooks"])

        item = tools_write.build_proposal_item("propose_playbook_state", {
            "playbook": "S4_DONCHIAN_BREAKOUT",
            "target_state": "CANARY",
            "weight": 0.75,
            "note": "trim risk",
        })
        assert item["action"] == "set_playbook_state"
        assert item["domain"] == "strategy"

        applied = proposals._apply_single_item(item, "tester")
        assert applied["ok"] is True
        assert pr.load_playbook_registry(root=tmp_path)["playbooks"]["S4_DONCHIAN_BREAKOUT"]["state"] == "CANARY"
