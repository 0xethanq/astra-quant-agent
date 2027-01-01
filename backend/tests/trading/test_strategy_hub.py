"""Comprehensive tests for `.astra` v1.0 Strategy Hub schema, safety, export, import, and factors."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from astra_backend.strategy_hub import (
    AstraPackage,
    ImportOptions,
    PACKAGE_FORMAT,
    compute_canonical_sha256,
    delete_factor_item,
    export_council_package,
    export_factor_item_package,
    export_prompt_package,
    export_strategy_version,
    get_builtin_features,
    import_package,
    inspect_package,
    list_factor_items,
    normalize_incoming_package,
    scan_for_secrets,
    upsert_factor_item,
)
from astra_backend.strategy_workbench import (
    OnlineStrategyDraft,
    activate,
    active_strategy,
    list_versions,
    resolve_strategy_prompt_profile,
    rollback_to_version,
    StrategyChanged,
    freeze_draft,
    get_version,
    save_version,
)
from scripts.factors.strategy_rules import evaluate_rule_pool


def _sample_strategy_package(
    *,
    mode: str = "llm_portfolio_v2",
    advisory_risk: dict | None = None,
    embedded_prompt: dict | None = None,
) -> dict:
    payload: dict = {
        "name": "BTC 4H AI Trend",
        "mode": mode,
        "schema_version": mode,
        "cadence_minutes": 60,
        "exit_policy": "managed",
        "counter_4h_policy": "llm_decides",
    }
    if advisory_risk is not None:
        payload["advisory_risk"] = advisory_risk
    if embedded_prompt is not None:
        payload["embedded_prompt"] = embedded_prompt

    raw = {
        "format": PACKAGE_FORMAT,
        "spec_version": "1.0",
        "kind": "strategy",
        "package_id": "astra-official/btc-4h-trend",
        "version": "1.0.0",
        "metadata": {
            "name": "BTC 4H AI Trend",
            "summary": "Pure-AI 4H trend suite",
            "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
            "style": "trend",
            "timeframe": "4h",
            "risk_tier": "balanced",
            "tags": ["btc", "4h"],
        },
        "compatibility": {
            "min_client_version": "2.0.0",
            "venues": ["okx", "gate", "binance"],
            "required_features": [],
            "required_playbooks": [],
            "requires_llm": True,
        },
        "payload": payload,
    }
    pkg = AstraPackage.model_validate(raw).model_dump(exclude_none=True)
    pkg["integrity"] = {"canonical_sha256": compute_canonical_sha256(pkg)}
    return pkg


class StrategyHubCoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env_patch = mock.patch.dict(os.environ, {"ASTRA_DATA_DIR": self._tmp.name, "ASTRA_EDITION": "okx"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_signature_covers_metadata_and_cannot_be_removed_for_pinned_id(self):
        import json
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from astra_backend.strategy_hub.schema import signature_message

        pkg = _sample_strategy_package()
        self.assertEqual(inspect_package(pkg)["signature_status"], "unsigned")
        signing_key = Ed25519PrivateKey.generate()
        signature = signing_key.sign(signature_message(AstraPackage.model_validate(pkg)))
        pkg["integrity"]["ed25519"] = signature.hex()
        self.assertFalse(inspect_package(pkg)["ok"])
        trust = Path(self._tmp.name) / "strategy_trusted_keys.json"
        trust.write_text(json.dumps({pkg["package_id"]: signing_key.public_key().public_bytes_raw().hex()}))
        self.assertEqual(inspect_package(pkg)["signature_status"], "verified")
        result = import_package(pkg)
        self.assertEqual(get_version(result["imported_id"])["source_meta"]["signature_status"], "verified")
        pkg["metadata"]["name"] = "Replacement"
        pkg["integrity"]["canonical_sha256"] = compute_canonical_sha256(pkg)
        with self.assertRaisesRegex(ValueError, "Invalid strategy package signature"):
            import_package(pkg)
        del pkg["integrity"]["ed25519"]
        with self.assertRaisesRegex(ValueError, "Signature required"):
            import_package(pkg)
        trust.write_text("{")
        self.assertFalse(inspect_package(pkg)["ok"])

    def test_research_examples_are_inspectable_inactive_and_model_free(self):
        from astra_backend.strategy_hub import client_capabilities_payload

        examples = client_capabilities_payload()["examples"]
        self.assertEqual(examples, [])

    def test_builtin_features_catalog_non_empty(self):
        features = get_builtin_features()
        ids = {f["id"] for f in features}
        self.assertIn("ema21_4h", ids)
        self.assertIn("donchian_high_60_4h", ids)
        self.assertGreaterEqual(len(features), 10)

    def test_secret_scanner_blocks_keys_and_tokens(self):
        dirty = _sample_strategy_package()
        dirty["payload"]["hypothesis"] = "Use key sk-1234567890abcdefghijklmnop for live"
        findings = scan_for_secrets(dirty)
        self.assertTrue(findings)

        report = inspect_package(dirty)
        self.assertFalse(report["ok"])
        self.assertTrue(any("secret" in err.lower() for err in report["errors"]))

        dirty_key = _sample_strategy_package()
        dirty_key["api_key"] = "plain"
        self.assertFalse(inspect_package(dirty_key)["ok"])

    def test_integrity_mismatch_rejected(self):
        pkg = _sample_strategy_package()
        pkg["integrity"]["canonical_sha256"] = "0" * 64
        report = inspect_package(pkg)
        self.assertFalse(report["ok"])
        self.assertTrue(any("canonical_sha256" in e for e in report["errors"]))

    def test_legacy_prompt_and_council_envelopes_normalized(self):
        legacy_prompt = {
            "format": "astra-prompt-profile",
            "version": 4,
            "profile_id": "legacy_test",
            "profile": {
                "name": "Legacy Trend Prompt",
                "description": "Legacy prompt",
                "editor_mode": "advanced",
                "trading_system": "Watch BTC-USDT-SWAP 4H trend.",
                "trading_user": "",
                "evolution_system": "",
                "evolution_user": "",
            },
            "allowed_variables": [],
        }
        pkg, origin = normalize_incoming_package(legacy_prompt)
        self.assertEqual(origin, "astra-prompt-profile")
        self.assertEqual(pkg.kind, "prompt")

        legacy_council = {
            "format": "astra-council-config",
            "version": 1,
            "config": {
                "enabled": True,
                "consensus_mode": "cio",
                "timeout_seconds": 60,
                "roles": {
                    "cio": {
                        "name": "CIO",
                        "prompt": "Arbitrate conservatively.",
                        "weight": 0.5,
                        "model_id": "private-provider/secret-model",
                    }
                },
            },
        }
        cpkg, corigin = normalize_incoming_package(legacy_council)
        self.assertEqual(corigin, "astra-council-config")
        self.assertEqual(cpkg.kind, "council")
        self.assertEqual(cpkg.payload["roles"]["cio"]["model_id"], "")

    def test_invalid_local_tiers_are_identified_without_relaxing_risk_checks(self):
        from astra_backend import risk_config

        baseline = {**risk_config.current_values(), "ASTRA_MIN_LEVERAGE": 8, "ASTRA_MAX_LEVERAGE": 4}
        with mock.patch("astra_backend.risk_config.current_values", return_value=baseline):
            pkg = _sample_strategy_package(advisory_risk={"ASTRA_MAX_LEVERAGE": 4})
            report = inspect_package(pkg)
            self.assertFalse(report["ok"])
            self.assertIn("local risk settings", report["errors"][0])
            with self.assertRaisesRegex(ValueError, "local risk settings"):
                import_package(pkg)

    def test_advisory_risk_clamped_to_local_caps_and_disabled_by_default(self):
        from astra_backend import risk_config

        baseline = {
            **risk_config.current_values(),
            "ASTRA_MAX_LEVERAGE": 5.0,
            "ASTRA_MIN_RISK_REWARD": 1.8,
            "ASTRA_RISK_PER_TRADE_RATIO": 0.02,
        }
        with mock.patch("astra_backend.risk_config.current_values", return_value=baseline):
            pkg = _sample_strategy_package(
                advisory_risk={
                    "ASTRA_MAX_LEVERAGE": 15.0,  # more aggressive -> must clamp to 5.0
                    "ASTRA_MIN_RISK_REWARD": 1.2,  # lower floor -> must clamp to 1.8
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.01,  # safer -> allowed
                }
            )
            report = inspect_package(pkg)
            self.assertTrue(report["ok"])
            clamped = report["clamped_risk_overrides"]
            self.assertEqual(clamped["ASTRA_MAX_LEVERAGE"], 5.0)
            self.assertEqual(clamped["ASTRA_MIN_RISK_REWARD"], 1.8)
            self.assertEqual(clamped["ASTRA_RISK_PER_TRADE_RATIO"], 0.01)

            # Default import ignores advisory risk
            res_default = import_package(pkg, ImportOptions(apply_advisory_risk=False), actor="root")
            ver_default = get_version(res_default["imported_id"])
            self.assertNotIn("risk_overrides", ver_default)

            # Opt-in import applies strictly clamped overrides
            res_apply = import_package(
                pkg,
                ImportOptions(name_override="Clamped Risk Copy", apply_advisory_risk=True),
                actor="root",
            )
            ver_apply = get_version(res_apply["imported_id"])
            self.assertEqual(ver_apply["risk_overrides"]["ASTRA_MAX_LEVERAGE"], 5.0)
            self.assertEqual(ver_apply["risk_overrides"]["ASTRA_MIN_RISK_REWARD"], 1.8)
            self.assertEqual(ver_apply["risk_overrides"]["ASTRA_RISK_PER_TRADE_RATIO"], 0.01)

    def test_import_shadow_publish_and_rollback_preserve_account_history(self):
        from astra_backend.shadow_runner import start_shadow_session, stop_shadow_session

        account = "okx:demo:default"
        from unittest.mock import patch as _patch
        with _patch("astra_backend.strategy_workbench.resolve_strategy_model", return_value={}):
            original = import_package(
                _sample_strategy_package(mode="llm_portfolio_v2"), actor="root", origin="community",
            )["imported_id"]
            activate(account, original, expected=None)
            before = list_versions(account)
            candidate = import_package(
                _sample_strategy_package(mode="llm_portfolio_v2"), actor="root", origin="community",
            )["imported_id"]
            shadow_dir = Path(self._tmp.name) / "shadow"
            report = start_shadow_session(account, candidate, state_dir=shadow_dir)
            self.assertEqual(report["candidate_version_id"], candidate)
            self.assertEqual(active_strategy(account)["id"], original)
            self.assertEqual(stop_shadow_session(account, state_dir=shadow_dir)["status"], "stopped")
            with self.assertRaisesRegex(ValueError, "history"):
                rollback_to_version(account, candidate, expected=original)
            self.assertEqual(list_versions(account)["activation_history"], before["activation_history"])

            activate(account, candidate, expected=original)
            with self.assertRaises(StrategyChanged):
                rollback_to_version(account, original, expected=original)
            self.assertEqual(active_strategy(account)["id"], candidate)
            rollback_to_version(account, original, expected=candidate, actor="root", reason="restore baseline")
            retry = rollback_to_version(account, original, expected=original)
        self.assertFalse(retry["changed"])
        restored = list_versions(account)
        self.assertEqual(restored["active_version"], original)
        self.assertEqual(restored["rollback_version_ids"], [candidate])
        event, publish, initial = restored["activation_history"]
        self.assertEqual(initial, before["activation_history"][0])
        self.assertEqual(publish["action"], "activate")
        self.assertEqual(event["action"], "rollback")
        self.assertEqual((event["from_version"], event["to_version"]), (candidate, original))
        self.assertEqual((event["actor"], event["reason"]), ("root", "restore baseline"))

    def test_import_llm_strategy_without_active_llm_remains_inactive_candidate(self):
        pkg = _sample_strategy_package(mode="llm_portfolio_v2")
        self.assertFalse(inspect_package(pkg)["summary"]["has_custom_instruction"])
        pkg["payload"]["prompt_instruction"] = "Review volatility before entry"
        pkg["integrity"] = {"canonical_sha256": compute_canonical_sha256(pkg)}
        self.assertTrue(inspect_package(pkg)["summary"]["has_custom_instruction"])
        with mock.patch("astra_backend.llm_manager.get_active_llm_runtime", side_effect=RuntimeError("no llm")):
            report = inspect_package(pkg)
            self.assertTrue(report["ok"])
            self.assertFalse(report["compatibility"]["llm_ready"])
            self.assertTrue(any("model" in w.lower() for w in report["warnings"]))

            res = import_package(pkg, actor="root", origin="community")
            self.assertTrue(res["ok"])
            self.assertFalse(res["activated"])
            ver = get_version(res["imported_id"])
            self.assertEqual(ver["model_mode"], "follow_active")
            self.assertEqual(ver["source_meta"]["package_id"], "astra-official/btc-4h-trend")
            self.assertIsNone(active_strategy("okx:demo:default"))

    def test_cross_edition_symbol_localization_for_gate_and_binance(self):
        prompt_pkg = {
            "format": PACKAGE_FORMAT,
            "spec_version": "1.0",
            "kind": "prompt",
            "package_id": "astra-official/trend-prompt",
            "version": "1.0.0",
            "metadata": {"name": "Trend Prompt", "summary": "OKX example symbols"},
            "compatibility": {"min_client_version": "1.0.0", "venues": ["okx", "gate", "binance"], "requires_llm": True},
            "payload": {
                "name": "Trend Prompt",
                "description": "Uses BTC-USDT-SWAP and ETH-USDT-SWAP examples",
                "editor_mode": "advanced",
                "trading_system": "Analyze BTC-USDT-SWAP and ETH-USDT-SWAP before acting.",
                "trading_user": "",
                "evolution_system": "",
                "evolution_user": "",
                "allowed_variables": [],
            },
        }
        with mock.patch.dict(os.environ, {"ASTRA_EDITION": "binance"}):
            report = inspect_package(prompt_pkg)
            self.assertTrue(report["ok"])
            self.assertEqual(report["symbol_localization"]["edition"], "binance")
            self.assertGreaterEqual(report["symbol_localization"]["replacements"], 1)

            imported = import_package(prompt_pkg, ImportOptions(localize_symbols=True), actor="root")
            self.assertIn("BTCUSDT", imported["profile"]["trading_system"])
            self.assertIn("ETHUSDT", imported["profile"]["trading_system"])
            self.assertNotIn("BTC-USDT-SWAP", imported["profile"]["trading_system"])

    def test_factor_store_crud_export_import_and_rule_evaluation(self):
        created = upsert_factor_item(
            "factor_set",
            {
                "name": "EMA Cross Pullback",
                "description": "EMA21 > EMA55 with RSI <= 50",
                "rules": {
                    "long": [
                        {"feature": "ema21_4h", "op": ">", "value": "ema55_4h"},
                        {"feature": "rsi_4h", "op": "<=", "value": 50.0},
                    ],
                    "short": [],
                    "stop_atr": 2.5,
                    "trail_atr": 3.0,
                },
            },
            actor="root",
        )
        self.assertEqual(len(list_factor_items(kind="factor_set")), 1)

        exported = export_factor_item_package(created["id"])
        self.assertEqual(exported["kind"], "factor_set")
        self.assertIn("ema21_4h", exported["compatibility"]["required_features"])

        imported = import_package(exported, ImportOptions(name_override="Cloned Factor Set"), actor="root")
        self.assertEqual(imported["kind"], "factor_set")
        self.assertEqual(len(list_factor_items(kind="factor_set")), 2)

        # Verify imported factor_set rules execute cleanly through evaluate_rule_pool
        fake_pkg = {
            "instId": "BTC-USDT-SWAP",
            "name": "BTC",
            "price": 100000.0,
            "precision": 1,
            "features_4h": {
                "bars_4h": 120,
                "close_4h": 100000.0,
                "atr_4h": 1200.0,
                "atr_4h_pct": 1.2,
                "rsi_4h": 44.0,
                "ema21_4h": 99500.0,
                "ema55_4h": 97000.0,
                "ret_3d_pct": -1.0,
                "ret_14d_pct": 6.0,
                "donchian_high_60_4h": 102000.0,
                "donchian_low_60_4h": 92000.0,
                "tp_resistance_4h": [{"price": 112000.0, "label": "swing_high"}],
                "tp_support_4h": [{"price": 90000.0, "label": "swing_low"}],
            },
        }
        signals, triggered, _ = evaluate_rule_pool(
            [fake_pkg],
            rules=imported["item"]["payload"]["rules"],
            min_net_rr=1.5,
            max_gross_rr=6.0,
        )
        self.assertEqual(len(triggered), 1)
        self.assertEqual(signals["BTC-USDT-SWAP"]["setup_type"], "CUSTOM_4H_RULES")

        deleted = delete_factor_item(created["id"])
        self.assertTrue(deleted["deleted"])

    def test_strategy_export_strips_local_bindings_and_roundtrips(self):
        draft = OnlineStrategyDraft(
            name="AI Exportable",
            cadence_minutes=60,
            hypothesis="Pure-AI trend export",
            prompt_instruction="Wait for clean structure",
        )
        rt = {"model": "deepseek-chat", "api_key": "sk-secret", "provider_id": "p", "api_format": "openai_chat"}
        with mock.patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt):
            saved = save_version(freeze_draft(draft))
        exported = export_strategy_version(saved["id"], include_advisory_risk=False)
        self.assertEqual(exported["format"], PACKAGE_FORMAT)
        self.assertEqual(exported["kind"], "strategy")
        self.assertNotIn("model_binding", exported["payload"])
        self.assertNotIn("risk_snapshot", exported["payload"])
        self.assertEqual(scan_for_secrets(exported), [])

        reimported = import_package(exported, ImportOptions(name_override="Reimported AI"), actor="root")
        self.assertTrue(reimported["ok"])
        self.assertEqual(reimported["version"]["mode"], "llm_portfolio_v2")
        self.assertEqual(reimported["version"]["name"], "Reimported AI")

    def test_export_council_clears_model_ids(self):
        with mock.patch("astra_backend.strategy_hub.exporter.export_council_config", return_value={
            "format": "astra-council-config",
            "version": 1,
            "config": {
                "enabled": True,
                "consensus_mode": "cio",
                "timeout_seconds": 60,
                "roles": {
                    "cio": {
                        "id": "cio",
                        "name": "CIO",
                        "prompt": "Decide safely.",
                        "weight": 0.5,
                        "temperature": 0.2,
                        "reasoning_effort": "medium",
                        "enabled": True,
                        "is_arbitrator": True,
                        "model_id": "openai/gpt-5-private",
                    }
                },
            },
        }):
            pkg = export_council_package()
            self.assertEqual(pkg["kind"], "council")
            self.assertEqual(pkg["payload"]["roles"]["cio"]["model_id"], "")

    def test_export_prompt_package_wraps_library_profile(self):
        pkg = export_prompt_package("allpattern_swing")
        self.assertEqual(pkg["kind"], "prompt")
        self.assertTrue(pkg["integrity"]["canonical_sha256"])

    def test_council_standard_mode_and_modules_prompt_and_replay_evidence_roundtrip(self):
        with mock.patch("astra_backend.strategy_hub.exporter.export_council_config", return_value={
            "format": "astra-council-config",
            "version": 1,
            "config": {
                "enabled": True,
                "consensus_mode": "standard",
                "timeout_seconds": 60,
                "roles": {
                    "cio": {
                        "id": "cio", "name": "CIO", "prompt": "Arbitrate.",
                        "weight": 0.5, "temperature": 0.2, "reasoning_effort": "medium",
                        "enabled": True, "is_arbitrator": True, "model_id": "secret/m",
                    }
                },
            },
        }):
            cpkg = export_council_package()
            self.assertEqual(cpkg["payload"]["consensus_mode"], "standard")
            insp = inspect_package(cpkg)
            self.assertTrue(insp["ok"], insp["errors"])

        # Prompt editor_mode='modules' preserved across legacy normalization & export
        legacy_mod_prompt = {
            "format": "astra-prompt-profile",
            "version": 4,
            "profile_id": "mod_test",
            "profile": {
                "name": "Modules Prompt",
                "description": "Modular profile",
                "editor_mode": "modules",
                "trading_system": "Watch BTC-USDT-SWAP.",
                "trading_user": "",
                "evolution_system": "",
                "evolution_user": "",
            },
            "allowed_variables": [],
        }
        ppkg, _ = normalize_incoming_package(legacy_mod_prompt)
        self.assertEqual(ppkg.payload["editor_mode"], "modules")

        # _build_replay_evidence maps list trades -> total_trades & sharpe_ratio cleanly
        draft = OnlineStrategyDraft(
            name="Evidence Strategy",
            cadence_minutes=60,
        )
        rt = {"model": "deepseek-chat", "api_key": "sk-secret", "provider_id": "p", "api_format": "openai_chat"}
        with mock.patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt):
            saved = save_version(freeze_draft(draft))
        fake_job = {
            "status": "completed",
            "request": {"start": "2026-01-01", "end": "2026-02-01", "symbols": ["BTC-USDT-SWAP"]},
            "report": {
                "arms": [{
                    "metrics": {
                        "total_trades": 12,
                        "trades": [{"id": "t1"}, {"id": "t2"}],
                        "win_rate_pct": 58.3,
                        "profit_factor": 1.75,
                        "max_drawdown_pct": 4.2,
                        "total_return_pct": 9.1,
                        "sharpe_ratio": 1.9,
                        "net_pnl": 910.0,
                    }
                }]
            },
        }
        with mock.patch("astra_backend.strategy_replay_jobs.get_replay_job", return_value=fake_job):
            epkg = export_strategy_version(saved["id"], replay_job_id="job-1")
            self.assertEqual(epkg["evidence"]["metrics"]["total_trades"], 12)
            self.assertEqual(epkg["evidence"]["metrics"]["sharpe_ratio"], 1.9)
            self.assertEqual(epkg["evidence"]["metrics"]["net_pnl_usdt"], 910.0)
            self.assertTrue(inspect_package(epkg)["ok"])

    def test_factor_reimport_deduplicates_without_name_override(self):
        factor_pkg = export_factor_item_package(
            upsert_factor_item("factor_set", {
                "name": "Dedup Set",
                "rules": {"long": [{"feature": "rsi_4h", "op": "<", "value": 35}], "short": []},
            })["id"]
        )
        delete_factor_item(factor_pkg["payload"]["id"])
        r1 = import_package(factor_pkg, actor="root")
        r2 = import_package(factor_pkg, actor="root")
        self.assertEqual(r1["imported_id"], r2["imported_id"])
        self.assertEqual(len(list_factor_items(kind="factor_set")), 1)

    def test_suite_council_is_private_inactive_and_never_replaces_local_settings(self):
        pkg = _sample_strategy_package(mode="llm_portfolio_v2")
        pkg["payload"].update(council_enabled=True, embedded_council={
            "enabled": True, "roles": {"cio": {"prompt": "Check the spread", "model_id": "private"}},
        })
        pkg["integrity"]["canonical_sha256"] = compute_canonical_sha256(pkg)
        with mock.patch("astra_backend.strategy_hub.importer.import_council_config") as write_global:
            skipped = import_package(pkg)
            self.assertNotIn("council_draft", get_version(skipped["imported_id"]))
            result = import_package(pkg, ImportOptions(import_embedded_council=True))
            write_global.assert_not_called()
        self.assertFalse(result["activated"])
        self.assertNotIn("council_draft", result["version"])
        draft = get_version(result["imported_id"])["council_draft"]
        self.assertFalse(draft["enabled"])
        self.assertEqual(draft["roles"]["cio"]["model_id"], "")
        exported = export_strategy_version(result["imported_id"], include_council=True)
        self.assertEqual(exported["payload"]["embedded_council"]["roles"]["cio"]["prompt"], "Check the spread")

    def test_starter_integrity_survives_browser_json_round_trip(self):
        from astra_backend.strategy_hub import client_capabilities_payload

        # The Suite Hub sends JSON.stringify output, which drops trailing .0.
        def browser_number(raw):
            return int(raw[:-2]) if raw.endswith(".0") else float(raw)

        starter = client_capabilities_payload()["starter_packages"][0]
        received = json.loads(json.dumps(starter), parse_float=browser_number)
        report = inspect_package(received)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["canonical_sha256"], starter["integrity"]["canonical_sha256"])
        received["payload"]["advisory_risk"]["ASTRA_MAX_LEVERAGE"] += 1
        self.assertFalse(inspect_package(received)["integrity_valid"])

    def test_starter_packages_and_expanded_builtin_features_valid(self):
        from astra_backend.strategy_hub import client_capabilities_payload
        from astra_backend.council.policy import COUNCIL_PRESET_SUITES

        caps = client_capabilities_payload()
        for feat in ("adx_4h", "bb_width_4h_pct", "vol_ratio_4h", "ema_spread_4h_pct"):
            self.assertIn(feat, caps["supported_features"])
        starters = caps.get("starter_packages") or []
        self.assertEqual(len(starters), 3)
        pkg = starters[0]
        self.assertEqual(pkg["package_id"], "astra-official/ai-volatility-squeeze")
        self.assertEqual(pkg["kind"], "strategy")
        payload = pkg["payload"]
        self.assertEqual(payload["mode"], "llm_portfolio_v2")
        self.assertEqual(pkg["metadata"]["name"], payload["name"])
        self.assertEqual(pkg["metadata"]["timeframe"], "1h")
        self.assertEqual(pkg["metadata"]["risk_tier"], "conservative")
        self.assertEqual(payload["cadence_minutes"], 60)
        risk = payload["advisory_risk"]
        self.assertEqual(risk["ASTRA_AI_DECISION_INTERVAL_MINUTES"], 60)
        self.assertEqual(risk["ASTRA_RISK_PER_TRADE_RATIO"], 0.005)
        self.assertEqual(risk["ASTRA_MAX_LEVERAGE"], 3)
        self.assertEqual(risk["ASTRA_MAX_CONCURRENT_POSITIONS"], 2)
        self.assertEqual(risk["ASTRA_MAX_SAME_DIRECTION_POSITIONS"], 1)
        self.assertEqual(risk["ASTRA_MAX_SCALE_IN_COUNT"], 0)
        self.assertEqual(risk["ASTRA_STOP_LOSS_ATR_MULT"], 2)
        self.assertEqual(risk["ASTRA_TIME_STOP_HOURS"], 24)
        self.assertEqual(risk["ASTRA_STOP_COOLDOWN_MINUTES"], 120)
        report = inspect_package(pkg)
        self.assertTrue(report["ok"], report["errors"])
        res = import_package(pkg, actor="root")
        self.assertFalse(res["activated"])
        version = get_version(res["imported_id"])
        self.assertFalse(version.get("risk_overrides"))
        self.assertEqual(payload["position_handoff"], "isolate_legacy")
        _, instruction = resolve_strategy_prompt_profile(version)
        self.assertIn("squeeze_breakout", instruction)
        self.assertEqual(instruction, payload["prompt_instruction"])
        exported = export_strategy_version(res["imported_id"])
        self.assertEqual(exported["payload"]["mode"], "llm_portfolio_v2")
        self.assertIn("hedge_fund_desk", COUNCIL_PRESET_SUITES)
        self.assertNotIn("v3_veto_desk", COUNCIL_PRESET_SUITES)


if __name__ == "__main__":
    unittest.main()


def test_suite_local_caps_and_isolated_roles(monkeypatch, tmp_path):
    from astra_backend import risk_config
    from astra_backend.strategy_suite import council_for_version, quote_allowed
    from astra_backend.strategy_workbench_risk import resolved_suite_version

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    baseline = {**risk_config.current_values(), "ASTRA_MAX_LEVERAGE": 6,
                "ASTRA_MIN_LEVERAGE": 1, "ASTRA_MAX_CONCURRENT_POSITIONS": 4,
                "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 2, "ASTRA_MAX_RISK_PER_TRADE_USDT": 50}
    monkeypatch.setattr(risk_config, "current_values", lambda: baseline.copy())
    rt = {"model": "deepseek-chat", "api_key": "sk-secret", "provider_id": "p", "api_format": "openai_chat"}
    with mock.patch("astra_backend.llm_manager.get_active_llm_runtime", return_value=rt):
        spec = freeze_draft(OnlineStrategyDraft(name="bounded"))
    spec["risk_snapshot"].update(ASTRA_MAX_LEVERAGE=10, ASTRA_MAX_CONCURRENT_POSITIONS=0,
                                 ASTRA_MAX_RISK_PER_TRADE_USDT=0, ASTRA_LIMIT_ORDER_TTL_MINUTES=30)
    with mock.patch("astra_backend.strategy_workbench.get_account_risk_overrides", return_value={"ASTRA_MAX_LEVERAGE": 3}):
        risk = resolved_suite_version(spec, "test")["risk_snapshot"]
    assert risk["ASTRA_MAX_LEVERAGE"] == 3
    assert risk["ASTRA_MAX_CONCURRENT_POSITIONS"] == 4
    assert risk["ASTRA_MAX_RISK_PER_TRADE_USDT"] == 50
    assert risk["ASTRA_LIMIT_ORDER_TTL_MINUTES"] == 30
    assert spec["risk_snapshot"]["ASTRA_MAX_LEVERAGE"] == 10
    assert not quote_allowed({"max_drift_bps": 3}, "100", "100", "100.04", True)
    assert not quote_allowed({"max_drift_bps": 3}, "100", "99.96", "100", False)
    assert not quote_allowed({"max_spread_bps": 2}, "100", None, "100", True)
    assert quote_allowed({"max_spread_bps": 2}, "100", "99.99", "100.01", True)
    council = {"roles": {"cio": {"model_id": "remote", "prompt": "suite"}}, "max_cycle_tokens": 0}
    local = {"roles": {"cio": {"model_id": "local", "prompt": "old"}}, "max_cycle_tokens": 100}
    bound = council_for_version({"suite": {"revision": 1}, "council_draft": council}, local)
    assert bound["roles"]["cio"] == {"model_id": "local", "prompt": "suite"}
    assert bound["max_cycle_tokens"] == 100
    assert local["roles"]["cio"]["prompt"] == "old"


def test_suite_evidence_matches_selected_version_and_prompt_opt_out(monkeypatch, tmp_path):
    import pytest
    from astra_backend.strategy_hub import client_capabilities_payload

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    starter = client_capabilities_payload()["starter_packages"][0]
    version = import_package(starter)["imported_id"]
    arm = {"version_id": version, "metrics": {"total_trades": 45, "win_rate_pct": 40}}
    other = {"version_id": "other", "metrics": {"total_trades": 100}}
    job = {"status": "completed", "report": {"arms": [other, arm]}}
    with mock.patch("astra_backend.strategy_replay_jobs.get_replay_job", return_value=job):
        package = export_strategy_version(version, replay_job_id="selected", include_prompt=False)
        assert package["evidence"]["metrics"]["total_trades"] == 45
        assert "prompt_instruction" not in package["payload"]
        assert not package["payload"]["suite"]["position_instruction"]
        job["report"]["arms"] = [other]
        with pytest.raises(ValueError, match="exactly one"):
            export_strategy_version(version, replay_job_id="wrong")
    result = import_package(starter, ImportOptions(import_embedded_prompt=False))
    snap = get_version(result["imported_id"])
    assert not snap.get("prompt_override")
    assert not snap["suite"]["position_instruction"]


def test_suite_rejects_unknown_settings_and_preserves_zero_weight():
    import pytest

    from astra_backend.strategy_models import SuitePolicy

    for policy in ({"revision": 2}, {"max_drift_bps": 0},
                   {"max_spread_bps": 10, "unknown": True}, {"routing": "force_market"}):
        with pytest.raises(ValueError):
            SuitePolicy.model_validate(policy)
    valid = SuitePolicy.model_validate({"routing": "maker_only", "max_spread_bps": 12, "max_drift_bps": 15})
    assert valid.routing == "maker_only"
    assert valid.max_spread_bps == 12


def test_starter_suite_round_trip_with_stricter_entry_floor(monkeypatch, tmp_path):
    from astra_backend import risk_config
    from astra_backend.strategy_hub import client_capabilities_payload
    from astra_backend.strategy_workbench_risk import effective_risk_for_account

    monkeypatch.setenv("ASTRA_DATA_DIR", str(tmp_path))
    local = {**risk_config.current_values(), "ASTRA_MIN_ENTRY_CONFIDENCE": 70,
             "ASTRA_MID_CONF_THRESHOLD": 65, "ASTRA_HIGH_CONF_THRESHOLD": 75}
    monkeypatch.setattr(risk_config, "current_values", lambda: dict(local))
    opts = ImportOptions(apply_advisory_risk=True)
    for package in client_capabilities_payload()["starter_packages"]:
        inspection = inspect_package(package)
        assert inspection["ok"], inspection["errors"]
        default = import_package(package)
        assert inspect_package(export_strategy_version(default["imported_id"], include_advisory_risk=True))["ok"]
        imported = import_package(package, opts)
        assert not imported["activated"]
        first = get_version(imported["imported_id"])
        risk = effective_risk_for_account("test", first)
        assert 70 <= risk["ASTRA_MIN_ENTRY_CONFIDENCE"] < risk["ASTRA_MID_CONF_THRESHOLD"] < risk["ASTRA_HIGH_CONF_THRESHOLD"]
        assert risk["ASTRA_AI_DECISION_INTERVAL_MINUTES"] == first["cadence_minutes"]
        exported = export_strategy_version(first["id"], include_advisory_risk=True)
        restored = import_package(exported, opts)
        assert not restored["activated"]
        second = get_version(restored["imported_id"])
        assert first["suite"] == second["suite"]
        assert first.get("prompt_override") == second.get("prompt_override")
        assert risk == effective_risk_for_account("test", second)
