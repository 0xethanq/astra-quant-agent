"""Tests for Task 02 (unified Workbench & Agent review/activation) and Task 03 (duplicate import detection & reuse)."""
from __future__ import annotations

import copy
import pytest

from astra_backend import llm_manager
from astra_backend import policy_snapshot
from astra_backend import strategy_workbench as wb
from astra_backend.agent import change_control as control
from astra_backend.agent import proposal_apply, proposals, tools_write
from astra_backend.agent.store import AgentStore
from astra_backend.editions import get_edition
from astra_backend.strategy_hub import ImportOptions, import_package, inspect_package
from astra_backend.strategy_hub.exporter import _starter_packages
from astra_backend.strategy_hub.schema import compute_canonical_sha256
from astra_backend.strategy_review import strategy_review
from astra_backend.strategy_workbench import StrategyDraft, freeze_draft, save_version, set_account_risk_overrides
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


def _stub_proposal_snapshots(monkeypatch) -> None:
    monkeypatch.setattr(policy_snapshot, "archive_current_policy", lambda **_kw: {"policy_hash": "stubhash"})
    monkeypatch.setattr(proposals, "_capture_extra_pre_state", lambda: {
        "strategy_workbench": {
            "account_scope": wb.account_key(),
            "active_version": wb.list_versions(wb.account_key()).get("active_version"),
        },
    })


def test_task02_agent_activation_uses_shared_review_and_rejects_stale_review(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    _stub_proposal_snapshots(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:unified_rev"
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(tools_write, "account_key", lambda: account)

    v1 = save_version(freeze_draft(StrategyDraft(
        name="V1 Base", mode="candidate_portfolio_v3", cadence_minutes=60, exit_policy="chandelier", veto_mode="deterministic",
    )))
    v2 = save_version(freeze_draft(StrategyDraft(
        name="V2 Cand", mode="candidate_portfolio_v3", cadence_minutes=240, exit_policy="chandelier", veto_mode="deterministic",
    )))
    wb.activate(account, v1["id"], expected=None, actor="init")

    # Proposal binds the exact same review_id as workbench strategy_review()
    expected_review = strategy_review(account, v2["id"], None)
    item = tools_write.build_proposal_item("propose_strategy_activation", {
        "version_id": v2["id"], "reason": "Unified review test",
    })
    assert item["payload"]["review_id"] == expected_review["review_id"]
    assert item["payload"]["review_revision"] == expected_review["revision"]
    assert item["review"]["review_id"] == expected_review["review_id"]

    store = AgentStore(tmp_path / "agent.db")
    sess = store.create_session("rev-check")
    prop = store.create_proposal(sess["id"], "activate v2", [item], summary="")

    # Mutate account risk overrides AFTER proposal creation -> review_id becomes stale -> must fail!
    set_account_risk_overrides(account, {"ASTRA_MAX_LEVERAGE": 2})
    with pytest.raises(control.Conflict, match="Review expired"):
        proposal_apply._apply_single_item(item, "superadmin")
    res_stale = proposals.apply_proposal(store, prop["id"], actor="superadmin")
    assert res_stale["ok"] is False
    assert all(not r.get("ok") for r in res_stale["results"])
    assert wb.list_versions(account)["active_version"] == v1["id"]

    # Fresh proposal under new risk overrides succeeds and writes unified review record to activation_history
    fresh_item = tools_write.build_proposal_item("propose_strategy_activation", {
        "version_id": v2["id"], "reason": "Fresh review after risk update",
    })
    assert fresh_item["payload"]["review_id"] != expected_review["review_id"]
    prop2 = store.create_proposal(sess["id"], "activate v2 fresh", [fresh_item], summary="")
    res = proposals.apply_proposal(store, prop2["id"], actor="superadmin")
    assert res["proposal"]["status"] == "applied"
    listing = wb.list_versions(account)
    assert listing["active_version"] == v2["id"]
    assert listing["activation_history"][0]["review"]["review_id"] == fresh_item["payload"]["review_id"]

    # Proposal rollback restores v1 via rollback_to_version with rollback action history
    undone = proposals.rollback_proposal(store, prop2["id"], actor="superadmin")
    assert undone["ok"] is True
    listing_after = wb.list_versions(account)
    assert listing_after["active_version"] == v1["id"]
    assert listing_after["activation_history"][0]["action"] == "rollback"


def test_task02_agent_activation_rejects_missing_review_id_and_first_publish_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    _stub_offline_llm(monkeypatch)
    _stub_proposal_snapshots(monkeypatch)
    edition = get_edition()
    account = f"{edition.venue}:demo:first_pub"
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    monkeypatch.setattr(wb, "account_key", lambda: account)
    monkeypatch.setattr(tools_write, "account_key", lambda: account)

    v1 = save_version(freeze_draft(StrategyDraft(
        name="First V3", mode="candidate_portfolio_v3", cadence_minutes=60, exit_policy="chandelier", veto_mode="deterministic",
    )))
    store = AgentStore(tmp_path / "agent_first.db")
    sess = store.create_session("first-pub")

    # Missing review_id in legacy/forged payload is rejected fail-closed at apply layer
    forged_item = {
        "id": "item_forged01",
        "domain": "strategy",
        "action": "activate_version",
        "title": "Forged",
        "payload": {"account_scope": account, "version_id": v1["id"], "expected_version": None},
    }
    with pytest.raises(control.Conflict, match="统一评审凭证"):
        proposal_apply._apply_single_item(forged_item, "superadmin")

    # Valid first-time activation (no baseline) succeeds; rolling it back explains manual recovery guidance
    first_item = tools_write.build_proposal_item("propose_strategy_activation", {"version_id": v1["id"], "reason": "First enable"})
    p_first = store.create_proposal(sess["id"], "first", [first_item], summary="")
    proposals.apply_proposal(store, p_first["id"], actor="superadmin")
    assert wb.list_versions(account)["active_version"] == v1["id"]
    with pytest.raises(ValueError, match="首次发布无先前生效版本"):
        proposals.rollback_proposal(store, p_first["id"], actor="superadmin")


def test_task03_duplicate_import_detection_opt_in_reuse_and_toctou_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    edition = get_edition()
    account = f"{edition.venue}:demo:dup_import"
    symbol = edition.btc_symbol
    monkeypatch.setattr(instrument_pool, "load_instruments", lambda: [{"instId": symbol}])
    monkeypatch.setattr(wb, "account_key", lambda: account)

    pkg = next(p for p in _starter_packages() if p["package_id"].endswith("/v3-core-dual-engine"))

    # First inspect: no duplicate exists yet
    insp1 = inspect_package(pkg)
    assert insp1["ok"] is True
    assert insp1["duplicate_match"] is None

    # First import creates version A (never auto-activated)
    imp1 = import_package(pkg, actor="alice", origin="file")
    assert imp1["activated"] is False
    assert imp1["reused_existing"] is False
    ver_id = imp1["imported_id"]
    assert wb.list_versions(account)["active_version"] is None

    # Second inspect detects the exact duplicate match
    insp2 = inspect_package(pkg)
    assert insp2["ok"] is True
    assert insp2["duplicate_match"] is not None
    assert insp2["duplicate_match"]["version_id"] == ver_id

    # Re-import with reuse_existing=True reuses exact same version ID and records provenance audit
    imp2 = import_package(
        pkg,
        ImportOptions(reuse_existing=True, expected_canonical_sha256=insp2["canonical_sha256"]),
        actor="bob",
        origin="community",
    )
    assert imp2["reused_existing"] is True
    assert imp2["imported_id"] == ver_id
    assert imp2["activated"] is False
    assert len(imp2["source_meta"]["reimport_history"]) == 1
    assert imp2["source_meta"]["reimport_history"][0]["imported_by"] == "bob"
    assert imp2["source_meta"]["reimport_history"][0]["origin"] == "community"

    # Changing import options (e.g. apply_advisory_risk=True) invalidates duplicate match -> creates distinct version
    insp_diff_opts = inspect_package(pkg, ImportOptions(apply_advisory_risk=True))
    assert insp_diff_opts["duplicate_match"] is None
    imp_diff = import_package(pkg, ImportOptions(apply_advisory_risk=True, reuse_existing=True), actor="bob")
    assert imp_diff["reused_existing"] is False
    assert imp_diff["imported_id"] != ver_id

    # TOCTOU guard: if remote package content changed to a new valid digest after inspection, expected_canonical_sha256 rejects import!
    mutated = copy.deepcopy(pkg)
    mutated["metadata"]["summary"] = "Mutated after inspect"
    mutated.setdefault("integrity", {})["canonical_sha256"] = compute_canonical_sha256(mutated)
    with pytest.raises(ValueError, match="changed since inspection"):
        import_package(
            mutated,
            ImportOptions(reuse_existing=True, expected_canonical_sha256=insp2["canonical_sha256"]),
            actor="bob",
        )
