"""Tests for v9.4 E5: per-model/caller LLM cost telemetry and council cycle budget degradation."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astra_backend import metrics as prom_metrics
from astra_backend.council.debate import execute_council_debate
from astra_gateway.store import GatewayStore


class LlmCostTelemetryAndBudgetTest(unittest.TestCase):
    def test_store_model_stats_breakdown_and_prometheus_exposition(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "gw.db"
            store = GatewayStore(db_path)
            store.record_model_call({
                "caller": "council:cio",
                "model": "claude-3-7-sonnet",
                "reasoning_effort": "high",
                "status": "success",
                "started_at": "2026-12-09 10:00:00",
                "duration_ms": 1800,
                "input_chars": 40000,
                "output_chars": 8000,
                "prompt_fingerprint": "fp1",
                "prompt_transport": "openai_chat",
                "input_tokens": 10000,
                "output_tokens": 2000,
                "reasoning_tokens": 0,
                "cached_tokens": 2000,
                "total_tokens": 12000,
                "cache_status": "hit",
                "usage_keys": "prompt_tokens,completion_tokens",
                "error_type": "",
            })
            store.record_model_call({
                "caller": "council:trader_trend",
                "model": "deepseek-chat",
                "reasoning_effort": "none",
                "status": "error",
                "started_at": "2026-12-09 10:01:00",
                "duration_ms": 500,
                "input_chars": 16000,
                "output_chars": 0,
                "prompt_fingerprint": "fp2",
                "prompt_transport": "openai_chat",
                "input_tokens": 4000,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 4000,
                "cache_status": "none",
                "usage_keys": "",
                "error_type": "timeout",
            })

            bd = store.model_stats_breakdown()
            self.assertGreater(bd["total_estimated_cost_usd"], 0.0)
            by_model = {r["model"]: r for r in bd["by_model"]}
            self.assertEqual(by_model["claude-3-7-sonnet"]["successful_calls"], 1)
            self.assertEqual(by_model["deepseek-chat"]["failed_calls"], 1)
            by_caller = {r["caller"]: r for r in bd["by_caller"]}
            self.assertIn("council:cio", by_caller)
            self.assertIn("council:trader_trend", by_caller)

            m_stats = prom_metrics.collect_model_stats(store)
            snap = prom_metrics.build_snapshot(
                data_dir=Path(td),
                venue_health={},
                model_stats=m_stats,
                risk_limits={},
                market_data_health={},
            )
            prom_text = prom_metrics.render_prometheus(snap)
            self.assertIn('astra_model_calls_by_model_total{model="claude-3-7-sonnet"} 1', prom_text)
            self.assertIn('astra_model_failures_by_model_total{model="deepseek-chat"} 1', prom_text)
            self.assertIn('astra_model_cost_usd_by_model_total{model="claude-3-7-sonnet"}', prom_text)

    def test_council_budget_guardrail_degrades_to_solo_cio(self):
        trader_called = {"count": 0}

        def fake_load_config():
            return {
                "enabled": True,
                "consensus_mode": "standard",
                "max_cycle_budget_usd": 0.0001,  # Tiny budget -> forces degradation
                "roles": {
                    "trader_trend": {"name": "Trend", "enabled": True, "model": "claude-3-7-sonnet"},
                    "trader_quant": {"name": "Quant", "enabled": True, "model": "gpt-4o"},
                    "cio": {"name": "CIO", "is_arbitrator": True, "enabled": True, "model": "claude-3-7-sonnet"},
                },
            }

        def fake_resolve_seat(spec):
            return {
                "model": spec.get("model", "claude-3-7-sonnet"),
                "base_url": "https://example.invalid/v1",
                "api_key": "test-key",
                "api_format": "openai_chat",
                "effort": "high",
                "reasoning_effort": "high",
                "requested": spec.get("model", "claude-3-7-sonnet"),
                "registered": True,
                "fallback": False,
                "reason": "",
            }

        def fake_call_trader(*_args, **_kwargs):
            trader_called["count"] += 1
            return {"proposal_id": "should_not_run", "status": "ok"}

        def fake_call_critique(*_args, **_kwargs):
            trader_called["count"] += 1
            return {}

        cio_json = '{"market_summary":"Solo CIO","decisions":{"BTC-USDT-SWAP":{"action":"WAIT","confidence":60,"reasoning":"ok"}}}'
        with patch("astra_backend.llm_manager.execute_llm_request", return_value=(cio_json, "", {}, 120)):
            with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value={"model": "claude-3-7-sonnet"}):
                out, transcript = execute_council_debate(
                    fake_load_config,
                    fake_resolve_seat,
                    fake_call_trader,
                    fake_call_critique,
                    "X" * 8000,
                    "Y" * 4000,
                    timeout=120.0,
                )

        self.assertEqual(trader_called["count"], 0)
        self.assertEqual(transcript["advisors"], {})
        self.assertTrue(transcript["budget_guard"]["degraded"])
        self.assertGreater(transcript["budget_guard"]["estimated_council_cost_usd"], 0.0001)
        self.assertEqual(out["decisions"]["BTC-USDT-SWAP"]["action"], "WAIT")

    def test_council_budget_persists_across_save_and_copilot_read_tools(self):
        from astra_backend import council_manager as cm
        from astra_backend.agent import tools_read
        from astra_backend.schemas import CouncilConfigUpdateRequest

        req = CouncilConfigUpdateRequest(
            enabled=True,
            consensus_mode="standard",
            timeout_seconds=240.0,
            max_cycle_budget_usd=0.75,
            max_cycle_tokens=120_000,
            roles={"cio": {"name": "CIO", "is_arbitrator": True, "enabled": True}},
        )
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "council_config.json"
            with patch.object(cm, "COUNCIL_CONFIG_FILE", cfg_path):
                with patch.object(cm, "validate_seat_model_bindings", return_value=[]):
                    saved = cm.save_council_config(req.model_dump())
                    self.assertAlmostEqual(saved["max_cycle_budget_usd"], 0.75, places=4)
                    self.assertEqual(saved["max_cycle_tokens"], 120_000)
                    reloaded = cm.load_council_config()
                    self.assertAlmostEqual(reloaded["max_cycle_budget_usd"], 0.75, places=4)
                    self.assertEqual(reloaded["max_cycle_tokens"], 120_000)

            # Copilot read tools: inspect_parity_audit & inspect_llm_cost_breakdown
            schema_names = {s["name"] for s in tools_read.READ_TOOL_SCHEMAS}
            self.assertIn("inspect_parity_audit", schema_names)
            self.assertIn("inspect_llm_cost_breakdown", schema_names)
            with patch.object(tools_read, "_read_data_json", return_value=None):
                res_empty = tools_read.execute_read_tool("inspect_parity_audit", {})
                self.assertTrue(res_empty["ok"])
                self.assertFalse(res_empty["has_report"])
            gw_db = Path(td) / "gw.db"
            GatewayStore(gw_db)
            with patch("astra_gateway.publisher.DB_PATH", gw_db):
                res_cost = tools_read.execute_read_tool("inspect_llm_cost_breakdown", {"hours": 24})
                self.assertTrue(res_cost["ok"])
                self.assertIn("cost_breakdown", res_cost)


if __name__ == "__main__":
    unittest.main()
