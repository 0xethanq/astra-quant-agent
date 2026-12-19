"""Unit and contract coverage for `scripts/brain/dispatch_v3.py` and `scripts/brain/package_cache.py`."""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.brain import dispatch_v3, package_cache  # noqa: E402


class PackageCacheTests(unittest.TestCase):
    def test_load_factor_snapshot_index_handles_missing_and_stale(self):
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "missing.json")
            self.assertEqual(
                package_cache.load_factor_snapshot_index_impl(
                    path=missing,
                    default_path_fn=lambda: missing,
                ),
                {},
            )

            stale = Path(td) / "stale.json"
            stale.write_text(
                json.dumps({"timestamp": time.time() - 3600.0, "instruments": [{"instId": "BTC-USDT-SWAP"}]}),
                encoding="utf-8",
            )
            self.assertEqual(
                package_cache.load_factor_snapshot_index_impl(
                    path=str(stale),
                    max_age_seconds=60.0,
                    default_path_fn=lambda: str(stale),
                ),
                {},
            )

            fresh = Path(td) / "fresh.json"
            fresh.write_text(
                json.dumps({"timestamp": time.time(), "instruments": [{"instId": "ETH-USDT-SWAP", "v": 1}]}),
                encoding="utf-8",
            )
            indexed = package_cache.load_factor_snapshot_index_impl(
                path=str(fresh),
                max_age_seconds=60.0,
                default_path_fn=lambda: str(fresh),
            )
            self.assertIn("ETH-USDT-SWAP", indexed)

    def test_build_package_from_cached_sources_assembles_valid_package(self):
        snap_entry = {
            "trend_momentum": {"ema21_4h": 101.0},
            "microstructure": {"spread_bps": 1.2},
            "smart_money_derivatives": {"ls_ratio": 1.4},
            "volatility_channel": {"atr_1h": 2.5},
            "volume_money_flow": {"cvd_bias": "bullish"},
        }
        enriched: list[str] = []
        pkg = package_cache.build_package_from_cached_sources_impl(
            {"instId": "BTC-USDT-SWAP", "name": "BTC", "type": "swap"},
            prefetched_factor={
                "market_data_valid": True,
                "price": "100.5",
                "chg24h": "2.1",
                "atr": "2.0",
                "trend_1h_bullish": True,
                "trend_1h_bearish": False,
                "trend_4h_bullish": True,
                "trend_4h_bearish": False,
            },
            snapshot_entry=snap_entry,
            enrich_anchors_fn=lambda p: enriched.append(p["instId"]),
        )
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg["instId"], "BTC-USDT-SWAP")
        self.assertEqual(pkg["price"], 100.5)
        self.assertEqual(enriched, ["BTC-USDT-SWAP"])


class DispatchV3ContractTests(unittest.TestCase):
    def test_dispatch_v3_signature_and_no_candidate_path(self):
        sig = inspect.signature(dispatch_v3._dispatch_v3_and_persist_decisions)
        for required in ("strategy", "strategy_mode", "packages", "runtime_context", "atomic_write_json"):
            self.assertIn(required, sig.parameters)

        written: list[tuple] = []
        health_calls: list[bool] = []
        with tempfile.TemporaryDirectory() as td:
            with (
                patch(
                    "scripts.factors.strategy_rules.evaluate_rule_pool_bundle",
                    return_value=SimpleNamespace(candidates=[], reevals=[]),
                ),
                patch("scripts.brain.portfolio_allocator.allocate_portfolio_v3", return_value={
                    "decisions": [],
                    "portfolio_plan": {"target_weights": {}},
                    "rejected": [],
                    "selected_count": 0,
                }),
                patch("astra_backend.playbook_registry.effective_playbook_policy", return_value={}),
                patch("astra_backend.sandbox.cost_model.calibrate_cost_model_from_trace", return_value={}),
                patch("astra_backend.council_manager.load_council_config", return_value={}),
            ):
                out = dispatch_v3._dispatch_v3_and_persist_decisions(
                    strategy={"id": "s1", "name": "S1", "rules": {}},
                    strategy_mode="strategy_v3",
                    packages=[],
                    active_inst_ids=set(),
                    active_position_sides={},
                    runtime_context={"mode": "demo"},
                    policy_hash="h",
                    policy_snapshot={},
                    policy_summary={},
                    policy_version="v1",
                    time_str="2026-12-19 00:00:00",
                    execute_llm_request=None,
                    api_format="openai",
                    api_key="test",
                    base_url="http://localhost",
                    effort="low",
                    model_name="m",
                    thinking_timeout=10.0,
                    repair_json_object=lambda **k: ({}, {}),
                    safe_float=lambda v, d=0.0: float(v) if v is not None else d,
                    telemetry=type("T", (), {"finish": lambda *a, **k: None})(),
                    atomic_write_json=lambda path, data: written.append((path, data)),
                    assemble_decision_cache=lambda **k: dict(k),
                    execute_brain_pending_cancels=lambda *a, **k: None,
                    _normalize_position_management=lambda *a, **k: [],
                    _build_history_record=lambda **k: dict(k),
                    _record_cycle_health=lambda ok, *_a, **_k: health_calls.append(ok),
                    AI_DECISION_CACHE_FILE=str(Path(td) / "cache.json"),
                    AI_DECISION_HISTORY_FILE=str(Path(td) / "history.json"),
                    AI_POSITION_MANAGEMENT_FILE=str(Path(td) / "pm.json"),
                    json=json,
                    os=__import__("os"),
                    time=time,
                )
        self.assertIsInstance(out, dict)
        self.assertTrue(any(path.endswith("cache.json") for path, _ in written))
        self.assertEqual(health_calls, ["ok"])


if __name__ == "__main__":
    unittest.main()
