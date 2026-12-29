"""Phase 2A verification tests: CanonicalMarketSnapshot, PortfolioPlanV2, transport hardening, and dispatch."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from astra_backend import council_manager, file_locks
from astra_backend.llm import model_health
from astra_backend.llm.transport import (
    _attempt_llm_call,
    _parse_llm_response,
    build_request_spec,
)
from astra_backend.trace_store import TraceStore
from scripts.brain import cycle_parts, decisions as decisions_mod, dispatch
from scripts.brain.portfolio_v2 import (
    PLAYBOOKS,
    PORTFOLIO_PLAN_V2_JSON_SCHEMA,
    PORTFOLIO_V2_SCHEMA_VERSION,
    build_portfolio_v2_json_schema,
    build_v2_system_addendum,
    build_validation_repair_prompt,
    compute_net_rr_and_edge_multiple,
    derive_compliant_leverage_and_margin,
    estimate_round_trip_cost_pct,
    validate_and_normalize_portfolio_plan_v2,
)
from scripts.brain.snapshot_builder import (
    SCHEMA_VERSION as SNAPSHOT_SCHEMA_VERSION,
    build_canonical_market_snapshot,
    compute_thesis_drift,
    render_snapshot_delta_section,
)
from scripts.evolution.review_context import parse_review_json, repair_json_object


def _make_pkg(inst_id: str = "BTC-USDT-SWAP", **over) -> dict:
    base = {
        "instId": inst_id,
        "name": inst_id.split("-")[0],
        "type": "crypto",
        "tier": "core",
        "price": 100.0,
        "bidPx": 99.98,
        "askPx": 100.02,
        "chg24h": 1.25,
        "atr_15m": 0.4,
        "atr_1h": 1.0,
        "atr_4h": 2.2,
        "rsi_15m": 54.0,
        "rsi_1h": 56.0,
        "adx_1h": 28.0,
        "macro_4h": "BULL",
        "structure_1h": "BULL",
        "market_regime": "TREND",
        "market_regime_4state": "BULL_TREND",
        "composite_alpha_score": 0.72,
        "data_quality": "valid",
        "quant_factors": {
            "smart_money_derivatives": {"available": True},
            "volume_money_flow": {"available": True, "cvd_1h_usd": 120000.0},
            "microstructure": {"spread_bps": 4.0},
            "options_structure": {"available": False},
        },
    }
    base.update(over)
    return base


class CanonicalSnapshotTests(unittest.TestCase):
    def test_snapshot_hash_determinism_and_macro_beta_metrics(self):
        pkgs = [
            _make_pkg("BTC-USDT-SWAP", macro_4h="BULL", structure_1h="BULL"),
            _make_pkg("ETH-USDT-SWAP", macro_4h="BEAR", structure_1h="BULL", price=200.0, bidPx=0.0),
        ]
        positions = [
            {
                "position_uid": "pos_btc_1",
                "instId": "BTC-USDT-SWAP",
                "posSide": "net",
                "side": "long",
                "notionalUsd": 2000.0,
                "entryPx": 100.0,
                "initialStopPx": 95.0,
                "markPx": 102.0,
                "highWaterMark": 110.0,
                "lowWaterMark": 99.0,
                "entry_regime": "TREND",
                "current_regime": "RANGE",
            }
        ]
        snap1 = build_canonical_market_snapshot(
            account_key="acct_a",
            venue="okx",
            environment="simulated",
            as_of_ms=1_700_000_000_000,
            packages=pkgs,
            active_positions=positions,
            usdt_available=5000.0,
            strategy_version_id="strat_v2",
        )
        snap2 = build_canonical_market_snapshot(
            account_key="acct_a",
            venue="okx",
            environment="simulated",
            as_of_ms=1_700_000_000_000,
            packages=pkgs,
            active_positions=positions,
            usdt_available=5000.0,
            strategy_version_id="strat_v2",
        )
        self.assertEqual(snap1["schema_version"], SNAPSHOT_SCHEMA_VERSION)
        self.assertEqual(snap1["snapshot_hash"], snap2["snapshot_hash"])
        self.assertEqual(snap1["macro_overlay"]["btc_4h_regime"], "BULL")
        self.assertEqual(snap1["macro_overlay"]["pool_bull_pct"], 50.0)
        self.assertEqual(snap1["macro_overlay"]["macro_risk_tone"], "BALANCED")
        self.assertGreater(snap1["account"]["net_btc_beta_usdt"], 0.0)
        self.assertTrue(snap1["instruments"][0]["data_availability"]["bbo"])
        self.assertFalse(snap1["instruments"][1]["data_availability"]["bbo"])
        self.assertEqual(snap1["positions"][0]["pos_side"], "net")
        self.assertEqual(snap1["positions"][0]["thesis_drift"]["drift_severity"], "WARNING")

    def test_thesis_drift_none_warning_and_invalidated_classifications(self):
        pkg_bull = _make_pkg(
            structure_1h="BULL",
            quant_factors={"volume_money_flow": {"cvd_1h_usd": 50000.0}},
        )
        aligned = compute_thesis_drift(
            {
                "side": "long",
                "entryPx": 100.0,
                "initialStopPx": 95.0,
                "markPx": 104.0,
                "highWaterMark": 104.0,
                "entry_regime": "TREND",
                "current_regime": "TREND",
            },
            pkg_bull,
            as_of_ms=1_700_000_000_000,
        )
        self.assertEqual(aligned["drift_severity"], "NONE")

        giveback_warn = compute_thesis_drift(
            {
                "side": "long",
                "entryPx": 100.0,
                "initialStopPx": 95.0,
                "markPx": 101.0,
                "highWaterMark": 110.0,
            },
            pkg_bull,
        )
        self.assertEqual(giveback_warn["drift_severity"], "WARNING")
        self.assertGreaterEqual(giveback_warn["give_back_r"], 0.65)

        pkg_flipped = _make_pkg(
            structure_1h="BEAR",
            quant_factors={"volume_money_flow": {"cvd_1h_usd": -25000.0}},
        )
        invalidated = compute_thesis_drift(
            {"side": "long", "entryPx": 100.0, "initialStopPx": 95.0, "markPx": 99.0},
            pkg_flipped,
        )
        self.assertEqual(invalidated["drift_severity"], "INVALIDATED")

        rendered = render_snapshot_delta_section({
            "positions": [{"instId": "BTC-USDT-SWAP", "thesis_drift": invalidated}],
            "instruments": [{"name": "ETH", "data_availability": {"candles": True, "bbo": False, "derivatives": True, "orderflow": True}}],
        })
        self.assertIn("[INVALIDATED] BTC-USDT-SWAP", rendered)
        self.assertIn("ETH:缺bbo", rendered)


class PortfolioPlanV2ContractTests(unittest.TestCase):
    def test_cost_rr_and_compliant_leverage_helpers(self):
        c_maker = estimate_round_trip_cost_pct("post_only_maker", spread_bps=4.0)
        c_ioc = estimate_round_trip_cost_pct("market_ioc", spread_bps=4.0)
        self.assertLess(c_maker, c_ioc)

        net_rr, edge_mult = compute_net_rr_and_edge_multiple("BUY_LONG", 100.0, 96.0, 112.0, c_ioc)
        self.assertGreater(net_rr, 2.0)
        self.assertGreater(edge_mult, 4.0)

        lev, margin = derive_compliant_leverage_and_margin(
            entry_px=100.0,
            sl_px=95.0,
            usdt_available=10000.0,
            risk_weight_r=1.0,
            min_leverage=2,
            max_leverage=5,
        )
        self.assertGreaterEqual(lev, 2)
        self.assertLessEqual(lev, 5)
        self.assertGreater(margin, 0.0)
        self.assertLessEqual(margin, 2000.0)

    def test_strict_validation_flags_and_normalizes_v2_constraints(self):
        pkgs = [
            _make_pkg("BTC-USDT-SWAP", macro_4h="BULL", structure_1h="BEAR"),
            _make_pkg("ETH-USDT-SWAP", macro_4h="RANGE", structure_1h="RANGE"),
        ]
        bad_raw = {
            "macro_assessment": "震荡分化",
            "position_management": [{"instId": "BTC-USDT-SWAP", "action": "REDUCE_PARTIAL", "reduce_pct": 0.0}],
            "decisions": {
                "BTC-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "playbook": "unknown_playbook",
                    "confidence": 80,
                    "entry_price": 100.0,
                    "stop_loss_price": 99.0,
                    "take_profit_price": 100.2,
                },
                "ETH-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "playbook": "wide_range_repricing",
                    "execution_style": "market_ioc",
                    "confidence": 82,
                    "entry_price": 100.0,
                    "stop_loss_price": 95.0,
                    "take_profit_price": 115.0,
                },
            },
        }
        norm, errs = validate_and_normalize_portfolio_plan_v2(
            bad_raw, packages=pkgs, usdt_available=5000.0, strict_v2=True
        )
        joined = " | ".join(errs)
        self.assertIn("regime_conflicts", joined)
        self.assertIn("reduce_pct", joined)
        self.assertIn("missing valid playbook", joined)

        self.assertEqual(norm["schema_version"], PORTFOLIO_V2_SCHEMA_VERSION)
        self.assertEqual(norm["position_management"][0]["reduce_pct"], 0.5)
        # AI's chosen execution_style is preserved without host downgrade; leverage/margin are derived
        eth = norm["decisions"]["ETH-USDT-SWAP"]
        self.assertEqual(eth["action"], "BUY_LONG")
        self.assertEqual(eth["execution_style"], "market_ioc")
        self.assertGreaterEqual(eth["edge_cost_multiple"], 4.0)
        self.assertGreaterEqual(eth["leverage"], 2)
        self.assertGreater(eth["margin_usdt"], 0.0)

        # Low-edge valid geometry is preserved for AI autonomy (costs are still reported as telemetry)
        low_edge_raw = {
            "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
            "macro_assessment": "Range",
            "regime_conflicts": [],
            "position_management": [],
            "pending_orders_management": [],
            "decisions": {
                "ETH-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "playbook": "wide_range_repricing",
                    "execution_style": "pullback_limit",
                    "confidence": 80,
                    "entry_price": 100.0,
                    "stop_loss_price": 99.8,
                    "take_profit_price": 100.2,
                }
            },
        }
        norm_low, errs_low = validate_and_normalize_portfolio_plan_v2(low_edge_raw, packages=pkgs, strict_v2=True)
        self.assertEqual(errs_low, [])
        self.assertEqual(norm_low["decisions"]["ETH-USDT-SWAP"]["action"], "BUY_LONG")
        self.assertIn("edge_cost_multiple", norm_low["decisions"]["ETH-USDT-SWAP"])
        self.assertIn("PortfolioPlanV2", build_v2_system_addendum())
        self.assertIn("bad-snippet", build_validation_repair_prompt(["err1"], "bad-snippet"))
        dec_schema = PORTFOLIO_PLAN_V2_JSON_SCHEMA["properties"]["decisions"]["additionalProperties"]
        self.assertEqual(
            dec_schema["required"],
            ["action", "confidence", "entry_price", "stop_loss_price", "take_profit_price", "summary_reason"],
        )

        # Dynamic per-pool schema enumerates every active instId and forbids hallucinated keys
        dyn_schema = build_portfolio_v2_json_schema(["BTC-USDT-SWAP", "ETH-USDT-SWAP", "BTC-USDT-SWAP"])
        dyn_dec = dyn_schema["properties"]["decisions"]
        self.assertEqual(dyn_dec["required"], ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
        self.assertEqual(sorted(dyn_dec["properties"].keys()), ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
        self.assertIs(dyn_dec["additionalProperties"], False)

        # Opt-in omission detector catches empty decisions, hallucinated keys, and missing summary_reason
        _, omit_errs = validate_and_normalize_portfolio_plan_v2(
            {
                "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                "macro_assessment": "Range",
                "regime_conflicts": [],
                "position_management": [],
                "pending_orders_management": [],
                "decisions": {"note": {"action": "WAIT", "confidence": 0}},
            },
            packages=pkgs,
            strict_v2=True,
            report_omitted_decisions_error=True,
        )
        self.assertTrue(any("decisions missing pool instruments" in e for e in omit_errs), omit_errs)

        _, blank_reason_errs = validate_and_normalize_portfolio_plan_v2(
            {
                "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                "macro_assessment": "Range",
                "regime_conflicts": [],
                "position_management": [],
                "pending_orders_management": [],
                "decisions": {
                    "BTC-USDT-SWAP": {"action": "WAIT", "confidence": 55, "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0},
                    "ETH-USDT-SWAP": {"action": "WAIT", "confidence": 55, "entry_price": 0, "stop_loss_price": 0, "take_profit_price": 0, "summary_reason": "震荡观望"},
                },
            },
            packages=pkgs,
            strict_v2=True,
            report_omitted_decisions_error=True,
        )
        self.assertTrue(any("decisions missing summary_reason" in e and "BTC-USDT-SWAP" in e for e in blank_reason_errs), blank_reason_errs)


class TransportReviewHealthHardeningTests(unittest.TestCase):
    def test_claude_and_responses_json_schema_and_truncation_markers(self):
        schema_rf = {
            "type": "json_schema",
            "json_schema": {"name": "portfolio_plan_v2", "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA},
        }
        _, _, pl_no_think = build_request_spec(
            "claude-3-7-sonnet",
            [{"role": "user", "content": "hi"}],
            "https://api.anthropic.com",
            api_format="claude_messages",
            reasoning_effort="none",
            max_tokens=2048,
            response_format=schema_rf,
        )
        self.assertGreaterEqual(pl_no_think["max_tokens"], 8192)
        self.assertEqual(pl_no_think["tool_choice"], {"type": "tool", "name": "portfolio_plan_v2"})
        self.assertEqual(pl_no_think["tools"][0]["name"], "portfolio_plan_v2")

        _, _, pl_think = build_request_spec(
            "claude-3-7-sonnet",
            [{"role": "user", "content": "hi"}],
            "https://api.anthropic.com",
            api_format="claude_messages",
            reasoning_effort="low",
            max_tokens=2048,
            response_format=schema_rf,
        )
        self.assertEqual(
            pl_think["max_tokens"],
            pl_think["thinking"]["budget_tokens"] + 8192,
        )
        self.assertEqual(pl_think["tool_choice"], {"type": "auto"})

        content, _, usage = _parse_llm_response(
            "claude_messages",
            {
                "stop_reason": "max_tokens",
                "content": [{"type": "tool_use", "name": "portfolio_plan_v2", "input": {"schema_version": "llm_portfolio_v2"}}],
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        )
        self.assertEqual(json.loads(content)["schema_version"], "llm_portfolio_v2")
        self.assertTrue(usage["truncated"])

        _, _, pl_resp = build_request_spec(
            "gpt-5",
            [{"role": "user", "content": "hi"}],
            "https://api.openai.com/v1",
            api_format="openai_responses",
            response_format=schema_rf,
        )
        self.assertEqual(pl_resp["text"]["format"]["type"], "json_schema")
        self.assertEqual(pl_resp["text"]["format"]["name"], "portfolio_plan_v2")

    @patch("urllib.request.urlopen")
    def test_openai_chat_400_json_schema_downgrades_to_json_object(self, mock_urlopen):
        err_400 = urllib.error.HTTPError(
            "http://test.api",
            400,
            "Bad Request",
            {},
            None,
        )
        err_400.read = lambda size=None: b"Unsupported response_format json_schema"[:size]
        ok_resp = MagicMock()
        ok_resp.getcode.return_value = 200
        ok_resp.read.return_value = json.dumps({
            "choices": [{"message": {"content": '{"decisions":{}}'}}],
            "usage": {"total_tokens": 9},
        }).encode("utf-8")
        ok_resp.__enter__ = lambda s: s
        ok_resp.__exit__ = lambda *a: False
        mock_urlopen.side_effect = [err_400, ok_resp]

        cand = {"model": "m-chat", "base_url": "https://api.openai.com/v1", "api_format": "openai_chat"}
        content, _, _, _ = _attempt_llm_call(
            cand,
            [{"role": "user", "content": "go"}],
            0.2,
            {"type": "json_schema", "json_schema": {"name": "plan_v2", "schema": {"type": "object"}}},
            5.0,
        )
        self.assertEqual(content, '{"decisions":{}}')
        second_req = mock_urlopen.call_args_list[1][0][0]
        sent_payload = json.loads(second_req.data.decode("utf-8"))
        self.assertEqual(sent_payload["response_format"], {"type": "json_object"})

    def test_repair_json_object_rejects_non_dict_while_review_json_keeps_empty_dict(self):
        with self.assertRaises(ValueError):
            repair_json_object(content="[1, 2, 3]")
        _, review_parsed = parse_review_json(content="[1, 2, 3]")
        self.assertEqual(review_parsed, {})

    def test_model_health_circuit_breaker_persists_across_restart_via_sqlite(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "gateway.db"
            with patch.dict(os.environ, {"ASTRA_GATEWAY_DB": str(db_file)}):
                self.addCleanup(model_health.reset_runtime_circuits)
                model_health.reset_runtime_circuits()
                for t in (1000.0, 1005.0, 1010.0):
                    model_health.record_runtime_outcome(
                        "m-unstable", ok=False, threshold=3, cooldown_s=180.0, now=t
                    )
                self.assertTrue(model_health.is_model_circuit_open("m-unstable", now=1050.0))

                # Clear in-memory caches to simulate gateway process restart
                model_health._CIRCUIT_WINDOWS.clear()
                model_health._CIRCUIT_OPEN_UNTIL.clear()
                self.assertTrue(model_health.is_model_circuit_open("m-unstable", now=1060.0))
                self.assertFalse(model_health.is_model_circuit_open("m-unstable", now=1200.0))

                model_health.reset_runtime_circuits()
                conn = sqlite3.connect(str(db_file))
                try:
                    cnt = conn.execute("SELECT COUNT(*) FROM model_health").fetchone()[0]
                finally:
                    conn.close()
                self.assertEqual(cnt, 0)


class CyclePartsDecisionsAndDispatchV2Tests(unittest.TestCase):
    def test_cycle_parts_v2_actions_and_legacy_7key_preservation(self):
        items = [
            {
                "instId": "BTC-USDT-SWAP",
                "action": "REDUCE_PARTIAL",
                "reduce_pct": 0.9,
                "invalidation_triggered": True,
                "reason": "structure broke",
            },
            {
                "instId": "ETH-USDT-SWAP",
                "action": "CLOSE_MARKET",
                "reversal_watch": True,
                "reason": "stop & flip watch",
            },
            {
                "instId": "SOL-USDT-SWAP",
                "action": "HOLD",
                "confidence": 75.0,
                "reason": "stay put",
            },
        ]
        norm = cycle_parts.normalize_position_management(
            items, {"BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"}, safe_float=lambda v: float(v or 0.0)
        )
        by_id = {x["instId"]: x for x in norm}
        self.assertEqual(by_id["BTC-USDT-SWAP"]["action"], "REDUCE_PARTIAL")
        self.assertEqual(by_id["BTC-USDT-SWAP"]["reduce_pct"], 0.75)
        self.assertTrue(by_id["BTC-USDT-SWAP"]["invalidation_triggered"])
        self.assertTrue(by_id["ETH-USDT-SWAP"]["reversal_watch"])
        self.assertEqual(
            set(by_id["SOL-USDT-SWAP"].keys()),
            {"instId", "action", "suggested_sl_price", "suggested_tp1_price", "suggested_tp2_price", "confidence", "reason"},
        )

    def test_decisions_cache_propagates_v2_fields_without_breaking_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = _make_pkg("BTC-USDT-SWAP")
            v2_dec = {
                "action": "BUY_LONG",
                "confidence": 80,
                "entry_price": 100.0,
                "take_profit_price": 115.0,
                "stop_loss_price": 95.0,
                "leverage": 3,
                "margin_usdt": 300.0,
                "playbook": "squeeze_breakout",
                "portfolio_rank": 1,
                "risk_weight_r": 0.85,
                "execution_style": "pullback_limit",
                "net_rr_after_cost": 2.8,
                "edge_cost_multiple": 8.5,
                "evidence_refs": ["4h_adx", "cvd_1h"],
                "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                "cycle_id": "cyc_unit_1",
            }
            cache = decisions_mod.assemble_decision_cache(
                [pkg],
                {"BTC-USDT-SWAP": v2_dec},
                set(),
                {},
                "2026-12-06 10:00:00",
                "bull",
                policy_snapshot={"policy_version": "v2", "policy_hash": "h2"},
                data_dir=td,
                max_leverage=5.0,
                min_leverage=2.0,
                safe_float=lambda v, d=0.0: float(v if v not in (None, "") else d),
                get_system_version_tag=lambda: "2.0.0",
                validate=lambda p, d_item, ids, sides: ("BUY_LONG", "", 3.0),
            )
            d_out = cache["BTC-USDT-SWAP"]["decision"]
            for field in ("playbook", "portfolio_rank", "risk_weight_r", "execution_style",
                          "net_rr_after_cost", "edge_cost_multiple", "evidence_refs", "schema_version", "cycle_id"):
                self.assertEqual(d_out[field], v2_dec[field])

            # Legacy omission check
            legacy_cache = decisions_mod.assemble_decision_cache(
                [pkg],
                {"BTC-USDT-SWAP": {"action": "WAIT", "confidence": 50}},
                set(),
                {},
                "2026-12-06 10:00:00",
                "flat",
                policy_snapshot={"policy_version": "v1", "policy_hash": "h1"},
                data_dir=td,
                max_leverage=5.0,
                min_leverage=2.0,
                safe_float=lambda v, d=0.0: float(v if v not in (None, "") else d),
                get_system_version_tag=lambda: "1.0.0",
                validate=lambda p, d_item, ids, sides: ("WAIT", "", 0.0),
            )
            self.assertNotIn("playbook", legacy_cache["BTC-USDT-SWAP"]["decision"])

    def _run_dispatch(self, tmpdir: str, *, strategy: dict, llm_fn, council_cfg: dict, council_fn=None):
        cache_p = Path(tmpdir) / "cache.json"
        hist_p = Path(tmpdir) / "history.json"
        pos_p = Path(tmpdir) / "pos.json"
        pkgs = [
            _make_pkg("BTC-USDT-SWAP", macro_4h="BULL", structure_1h="BEAR"),
            _make_pkg("ETH-USDT-SWAP", macro_4h="BULL", structure_1h="BULL"),
        ]
        health = []
        tele = types.SimpleNamespace(finish=lambda *a, **k: None)

        def _write(path, payload):
            Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        def _assemble(**k):
            return decisions_mod.assemble_decision_cache(
                k["packages"],
                k["decisions_dict"],
                k["active_inst_ids"],
                k["active_position_sides"],
                k["time_str"],
                k["macro_summary"],
                policy_snapshot=k["policy_snapshot"],
                council_status=k["council_status"],
                data_dir=tmpdir,
                max_leverage=5.0,
                min_leverage=2.0,
                safe_float=lambda v, d=0.0: float(v if v not in (None, "") else d),
                get_system_version_tag=lambda: "2.0.0",
                validate=lambda p, d_item, ids, sides: (
                    str(d_item.get("action") or "WAIT"),
                    "",
                    float(d_item.get("net_rr_after_cost") or 2.5),
                ),
            )

        with (
            patch.object(council_manager, "load_council_config", lambda: dict(council_cfg)),
            patch.object(council_manager, "execute_council_debate", council_fn or (lambda **k: (None, {}))),
            patch.object(file_locks, "file_lock", lambda p: contextlib.nullcontext()),
        ):
            res = dispatch.dispatch_llm_and_persist_decisions(
                AI_DECISION_CACHE_FILE=str(cache_p),
                AI_DECISION_HISTORY_FILE=str(hist_p),
                AI_POSITION_MANAGEMENT_FILE=str(pos_p),
                Any=object,
                Dict=dict,
                _build_effective_prompt_text=lambda **k: f"{k['effective_system_prompt']}\n{k['prompt']}",
                _build_history_record=lambda **k: {"macro_assessment": k["macro_summary"], "pos": k["pos_mgmt_list"]},
                _normalize_position_management=cycle_parts.normalize_position_management,
                _record_cycle_health=lambda *a: health.append(a),
                active_inst_ids={"BTC-USDT-SWAP"},
                active_position_sides={"BTC-USDT-SWAP": "long"},
                api_format="openai_chat",
                api_key="SECRET",
                assemble_decision_cache=_assemble,
                atomic_write_json=_write,
                base_url="https://api.example.com/v1",
                effective_system_prompt="SYS",
                effort="medium",
                execute_brain_pending_cancels=lambda lst: None,
                execute_llm_request=llm_fn,
                json=json,
                model_name="m-v2",
                os=os,
                packages=pkgs,
                policy_hash="H2",
                policy_snapshot={"policy_version": "V2", "policy_hash": "H2"},
                policy_summary="PS",
                policy_version="V2",
                prompt="USER",
                repair_json_object=repair_json_object,
                runtime_context={"account_key": "acct_v2", "venue": "okx", "environment": "simulated", "usdt_available": 5000.0},
                safe_float=lambda v: float(v or 0.0),
                telemetry=tele,
                thinking_timeout=30.0,
                time=time,
                time_str="2026-12-06 10:00:00",
                urllib=__import__("urllib"),
                strategy=strategy,
            )
        return res, cache_p, hist_p, pos_p, health

    def test_dispatch_v2_schema_repair_retry_and_tracestore_attribution(self):
        with tempfile.TemporaryDirectory() as td:
            trace_db = Path(td) / "trace.db"
            calls = []
            bad_v2 = {
                "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                "macro_assessment": "Conflict",
                "decisions": {
                    "ETH-USDT-SWAP": {
                        "action": "BUY_LONG",
                        "playbook": "not_valid",
                        "confidence": 80,
                        "entry_price": 100.0,
                        "stop_loss_price": 95.0,
                        "take_profit_price": 115.0,
                    }
                },
            }
            good_v2 = {
                "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                "macro_assessment": "Selective Long",
                "regime_conflicts": [{
                    "instId": "BTC-USDT-SWAP",
                    "continuation_case": "4H bull holds",
                    "reversal_case": "1H bear expands",
                    "decisive_evidence": "1H close",
                    "flip_trigger": "break 95",
                }],
                "position_management": [{
                    "instId": "BTC-USDT-SWAP",
                    "action": "REDUCE_PARTIAL",
                    "reduce_pct": 0.5,
                    "invalidation_triggered": True,
                    "reason": "conflict trim",
                }],
                "pending_orders_management": [],
                "decisions": {
                    "ETH-USDT-SWAP": {
                        "action": "BUY_LONG",
                        "playbook": PLAYBOOKS[0],
                        "portfolio_rank": 1,
                        "risk_weight_r": 0.8,
                        "execution_style": "pullback_limit",
                        "confidence": 84,
                        "entry_price": 100.0,
                        "stop_loss_price": 95.0,
                        "take_profit_price": 115.0,
                        "evidence_refs": ["macro_4h", "cvd"],
                    }
                },
            }

            def _llm(**kwargs):
                calls.append(kwargs)
                payload = bad_v2 if len(calls) == 1 else good_v2
                return json.dumps(payload, ensure_ascii=False), "", {"prompt_tokens": 10, "completion_tokens": 20}, None

            strat = {
                "id": "strat_v2",
                "mode": "llm_portfolio_v2",
                "schema_version": "llm_portfolio_v2",
                "exit_policy": "v2",
                "council_enabled": False,
            }
            with patch.dict(os.environ, {"ASTRA_TRACE_DB": str(trace_db)}):
                res, cache_p, hist_p, pos_p, health = self._run_dispatch(
                    td, strategy=strat, llm_fn=_llm, council_cfg={"enabled": True}
                )

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["response_format"]["type"], "json_schema")
            self.assertIn("PortfolioPlanV2", calls[0]["messages"][0]["content"])
            self.assertEqual(health, [("ok",)])
            self.assertIsNotNone(res)

            cid = res["ETH-USDT-SWAP"]["decision"]["cycle_id"]
            self.assertTrue(cid.startswith("cyc_"))
            self.assertEqual(json.loads(pos_p.read_text(encoding="utf-8"))["cycle_id"], cid)
            hist = json.loads(hist_p.read_text(encoding="utf-8"))
            self.assertEqual(hist[0]["cycle_id"], cid)
            self.assertEqual(len(hist[0]["regime_conflicts"]), 1)

            store = TraceStore(db_path=trace_db)
            cyc = store.get_cycle(cid, include_snapshot=True)
            self.assertIsNotNone(cyc)
            self.assertEqual(cyc["strategy_version_id"], "strat_v2")
            self.assertEqual(cyc["tokens_in"], 20)
            self.assertEqual(cyc["tokens_out"], 40)
            conn = store._connect()
            try:
                rows = [dict(r) for r in conn.execute("SELECT * FROM decision_items WHERE cycle_id = ?", (cid,)).fetchall()]
            finally:
                conn.close()
            by_kind_inst = {(r["item_kind"], r["inst_id"]): r for r in rows}
            self.assertEqual(by_kind_inst[("entry", "ETH-USDT-SWAP")]["setup_type"], PLAYBOOKS[0])
            self.assertEqual(by_kind_inst[("position_mgmt", "BTC-USDT-SWAP")]["action"], "REDUCE_PARTIAL")

    def test_dispatch_v2_council_runs_inside_strategy_and_garbage_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            trace_db = Path(td) / "trace.db"
            debate_calls = []

            def _council_debate(**kwargs):
                debate_calls.append(kwargs)
                return {
                    "schema_version": PORTFOLIO_V2_SCHEMA_VERSION,
                    "macro_assessment": "Council ok",
                    "regime_conflicts": [],
                    "position_management": [],
                    "pending_orders_management": [],
                    "decisions": {
                        "ETH-USDT-SWAP": {
                            "action": "BUY_LONG",
                            "playbook": "squeeze_breakout",
                            "execution_style": "post_only_maker",
                            "confidence": 85,
                            "entry_price": 100.0,
                            "stop_loss_price": 95.0,
                            "take_profit_price": 115.0,
                        }
                    },
                }, {"total_duration_ms": 15, "consensus_mode": "unanimous", "advisors": {"a": {"status": "ok"}}}

            strat_council = {
                "id": "strat_council_v2",
                "mode": "llm_portfolio_v2",
                "schema_version": "llm_portfolio_v2",
                "exit_policy": "v2",
                "council_enabled": True,
            }
            with patch.dict(os.environ, {"ASTRA_TRACE_DB": str(trace_db)}):
                res, _, _, _, health = self._run_dispatch(
                    td,
                    strategy=strat_council,
                    llm_fn=lambda **k: ("{}", "", {}, None),
                    council_cfg={"enabled": False, "timeout_seconds": 30},
                    council_fn=_council_debate,
                )
            self.assertEqual(len(debate_calls), 1)
            self.assertEqual(health, [("ok",)])
            self.assertEqual(res["ETH-USDT-SWAP"]["decision"]["playbook"], "squeeze_breakout")

            # Repeated unparseable garbage fails closed
            fail_calls = []

            def _bad_llm(**kwargs):
                fail_calls.append(kwargs)
                return "not valid json at all", "", {}, None

            with patch.dict(os.environ, {"ASTRA_TRACE_DB": str(trace_db)}):
                res_fail, _, _, _, health_fail = self._run_dispatch(
                    td,
                    strategy={**strat_council, "council_enabled": False},
                    llm_fn=_bad_llm,
                    council_cfg={"enabled": False},
                )
            self.assertIsNone(res_fail)
            self.assertEqual(len(fail_calls), 2)
            self.assertEqual(health_fail[0][0], "failed")


if __name__ == "__main__":
    unittest.main()
