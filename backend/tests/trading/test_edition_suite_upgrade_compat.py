"""Cross-edition (.astra) compatibility, entry_policy gating, and duplicate reuse tests (okx/gate/binance)."""
from __future__ import annotations

from pathlib import Path
import pytest

from astra_backend import editions, strategy_workbench
from astra_backend.strategy_hub import compat, importer
from astra_backend.strategy_hub.schema import ImportOptions, compute_canonical_sha256


def _sample_strategy_package(*, entry_policy: str = "original") -> dict:
    pkg = {
        "format": "astra-package",
        "spec_version": "1.0",
        "kind": "strategy",
        "package_id": "astra-test/dual-suite",
        "version": "1.0.0",
        "metadata": {
            "name": "Dual Trend Test Suite",
            "summary": "Cross-edition verification suite",
            "author": {"handle": "tester", "display_name": "Tester"},
            "style": "trend",
            "timeframe": "4h",
            "risk_tier": "balanced",
        },
        "compatibility": {
            "min_client_version": "1.7.0",
            "venues": ["okx", "gate", "binance"],
            "required_features": ["close_4h", "ema21_4h", "ema55_4h"],
            "required_playbooks": [],
            "requires_llm": False,
        },
        "payload": {
            "name": "Dual Trend Test Suite",
            "mode": "quant_pure",
            "veto_mode": "deterministic",
            "cadence_minutes": 60,
            "exit_policy": "chandelier",
            "entry_policy": entry_policy,
            "rules": {
                "long": [{"feature": "close_4h", "op": ">", "value": "ema21_4h"}],
                "short": [{"feature": "close_4h", "op": "<", "value": "ema21_4h"}],
                "stop_atr": 2.5,
                "trail_atr": 3.0,
            },
        },
        "integrity": {"canonical_sha256": ""},
    }
    pkg["integrity"]["canonical_sha256"] = compute_canonical_sha256(pkg)
    return pkg


@pytest.mark.parametrize("edition_venue", ["okx", "gate", "binance"])
def test_three_editions_import_and_duplicate_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edition_venue: str,
) -> None:
    cfg = tmp_path / "data" / "trading_settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(strategy_workbench, "ROOT", tmp_path)
    monkeypatch.setattr(strategy_workbench, "config_path", lambda _r=None, **_kw: cfg)
    monkeypatch.setattr(compat, "config_path", lambda _r=None, **_kw: cfg)
    monkeypatch.setattr(editions, "get_edition", lambda: editions.EDITIONS[edition_venue])
    monkeypatch.setattr(compat, "get_edition", lambda: editions.EDITIONS[edition_venue])
    monkeypatch.setattr(importer, "get_edition", lambda: editions.EDITIONS[edition_venue])
    monkeypatch.setattr(strategy_workbench, "account_key", lambda: f"{edition_venue}:demo:test")

    pkg = _sample_strategy_package(entry_policy="original")
    insp1 = compat.inspect_package(pkg)
    assert insp1["ok"] is True, insp1["errors"]
    assert insp1["compatibility"]["edition"] == edition_venue
    assert not insp1.get("duplicate_match")

    res1 = importer.import_package(pkg, options=ImportOptions(expected_canonical_sha256=insp1["canonical_sha256"]), actor="admin")
    assert res1["ok"] is True
    assert res1.get("reused_existing") is False

    # Re-inspecting detects duplicate match cleanly
    insp2 = compat.inspect_package(pkg)
    assert insp2["ok"] is True
    assert insp2["duplicate_match"] is not None
    assert insp2["duplicate_match"]["version_id"] == res1["imported_id"]

    # Re-importing with reuse_existing=True reuses same version ID with zero duplicate versions
    res2 = importer.import_package(
        pkg,
        options=ImportOptions(reuse_existing=True, expected_canonical_sha256=insp2["canonical_sha256"]),
        actor="admin",
    )
    assert res2["reused_existing"] is True
    assert res2["imported_id"] == res1["imported_id"]


def test_unsupported_entry_policy_rejected_fail_closed() -> None:
    bad_pkg = _sample_strategy_package(entry_policy="future_unknown_policy_v9")
    insp = compat.inspect_package(bad_pkg)
    assert insp["ok"] is False
    assert any("entry_policy" in err for err in insp["errors"])
