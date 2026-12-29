"""Tests for Task 04 (full server-side clone & effective settings view) and Task 05 (explainable review verdict)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from astra_backend import app as app_mod
from astra_backend import strategy_workbench as wb
from astra_backend.editions import get_edition
from astra_backend.strategy_clone import CloneCandidateRequest, build_effective_settings_view, clone_strategy_version
from astra_backend.strategy_hub import import_package
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.strategy_review import strategy_review
from astra_backend.strategy_workbench import get_version, set_account_risk_overrides
from scripts import instrument_pool


def test_task04_full_clone_preserves_suite_entry_policy_and_playbooks_without_dropping_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    edition = get_edition()
    account = f"{edition.venue}:demo:clone_test"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    # Import enhanced V3 starter suite (contains entry_policy=dual_enhanced_v1, playbook_overrides, suite policy)
    pkg = next(p for p in _starter_packages() if p["package_id"].endswith("/v3-dual-enhanced-4h"))
    imp = import_package(pkg)
    parent_id = imp["imported_id"]
    parent = get_version(parent_id)

    # Clone with ONLY name + hypothesis changed
    cloned_pub = clone_strategy_version(CloneCandidateRequest(
        parent_version_id=parent_id,
        name="Enhanced Clone Test",
        hypothesis="Only change name/hypothesis; preserve entry_policy and suite intact",
    ))
    cloned = get_version(cloned_pub["id"])
    assert cloned["id"] != parent_id
    assert cloned["parent_version_id"] == parent_id
    assert cloned["name"] == "Enhanced Clone Test"
    assert cloned["entry_policy"] == parent["entry_policy"]
    assert cloned.get("playbook_overrides") == parent.get("playbook_overrides")
    assert cloned.get("suite") == parent.get("suite")
    assert cloned["cadence_minutes"] == parent["cadence_minutes"]
    assert cloned["veto_mode"] == parent["veto_mode"]

    # Effective settings view reports local cap, account override, suite proposed, effective value & zero semantics
    set_account_risk_overrides(account, {"ASTRA_MAX_LEVERAGE": 2})
    eff = build_effective_settings_view(account, cloned["id"])
    assert eff["account_scope"] == account
    assert eff["is_suite"] is True
    assert eff["execution_profile"]["entry_policy"] == parent["entry_policy"]
    lev_row = next(r for r in eff["risk_rows"] if r["key"] == "ASTRA_MAX_LEVERAGE")
    assert lev_row["account_override"] == 2
    assert lev_row["effective_value"] == 2
    assert lev_row["source"] == "account_override"

    # HTTP route checks: extra="forbid" -> 422, clone -> 201, effective-settings -> 200
    from astra_backend.routers.strategy import workbench as wb_router

    monkeypatch.setattr(wb_router, "require_superadmin", lambda _tok: {"username": "root", "role": "superadmin"})
    monkeypatch.setattr(wb_router, "require_admin_header", lambda **_kw: {"username": "viewer", "role": "admin"})
    monkeypatch.setattr(wb_router, "account_key", lambda: account)
    client = TestClient(app_mod.app)

    bad = client.post(
        "/api/v1/admin/strategy-workbench/versions/clone",
        json={"parent_version_id": parent_id, "name": "Bad", "unknown_field": 1},
    )
    assert bad.status_code == 422

    ok_clone = client.post(
        "/api/v1/admin/strategy-workbench/versions/clone",
        json={"parent_version_id": parent_id, "name": "HTTP Cloned", "cadence_minutes": 60},
    )
    assert ok_clone.status_code == 201
    http_cloned = ok_clone.json()
    assert http_cloned["cadence_minutes"] == 60
    assert http_cloned["entry_policy"] == parent["entry_policy"]

    ok_eff = client.get(f"/api/v1/admin/strategy-workbench/versions/{http_cloned['id']}/effective-settings")
    assert ok_eff.status_code == 200
    assert ok_eff.json()["execution_profile"]["cadence_minutes"] == 60


def test_task05_review_returns_explainable_verdict_and_checklist(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    edition = get_edition()
    account = f"{edition.venue}:demo:verdict_test"
    symbol = edition.btc_symbol
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])

    pkg = next(p for p in _starter_packages() if p["package_id"].endswith("/v3-core-dual-engine"))
    vid = import_package(pkg)["imported_id"]

    # No replay & no shadow -> needs_evidence
    rev = strategy_review(account, vid, None)
    assert rev["verdict"]["status"] == "needs_evidence"
    assert "replay" in rev["verdict"]["evidence_gaps"]
    assert "shadow" in rev["verdict"]["evidence_gaps"]
    assert rev["verdict"]["blocking_gaps"] == []
    assert any(item["key"] == "forward_ai" and item["status"] == "missing" for item in rev["verdict"]["checklist"])
