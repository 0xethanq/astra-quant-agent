"""Wave 4 (P2) regression suite: shared managed-exit kernel, OpportunityBundle,
PositionReevalObject, OOS/cross-venue validation, replay subprocess isolation, and
modular extraction checks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
import unittest
from unittest import mock

from astra_backend.sandbox.adapter import SandboxExchangeAdapter
from astra_backend import strategy_replay_jobs, strategy_workbench as wb
from astra_backend.strategy_replay import ReplayRequest
from scripts.factors import okx_quant_factors as qf, quant_math
from scripts.factors.opportunity_bundle import (
    build_opportunity_bundle,
    evaluate_1h_shock_candidates,
    evaluate_oos_and_cross_venue_costs,
    evaluate_position_reeval,
)
from scripts.factors.strategy_rules import evaluate_rule_pool_bundle
from scripts.trader import cycle_helpers, entry_guards
from scripts.trader.managed_exit_kernel import (
    compute_managed_exit_thresholds,
    evaluate_managed_exit_step,
)


class SharedManagedExitKernelTests(unittest.TestCase):
    def test_kernel_tiers_and_sandbox_adapter_isomorphism(self):
        # Long position: entry=2500, initial_sl=2472 (r_unit=28), atr=20
        th = compute_managed_exit_thresholds(
            is_long=True, entry_px=2500.0, atr=20.0, r_unit=28.0, peak_profit_px=36.0,
        )
        self.assertTrue(th.lock_active)
        self.assertEqual(th.floor_exit_label, "阶梯锁利")

        # SandboxExchangeAdapter step 4 ratchets SL using the same managed exit kernel
        adapter = SandboxExchangeAdapter(initial_balance=10000.0, slippage=0.0)
        ts0 = 1_700_000_000_000
        adapter.step({"ETH": {"ts_ms": ts0, "open": 2500.0, "high": 2500.0, "low": 2500.0, "close": 2500.0}})
        adapter.place_order(
            symbol="ETH-USDT-SWAP",
            side="buy",
            contracts=1.0,
            order_type="market",
            atr=20.0,
            initial_sl_px=2472.0,
            be_offset_pct=0.0030,
        )
        adapter.attach_protective_orders("ETH-USDT-SWAP", "buy", tp_px=2700.0, sl_px=2472.0, contracts=1.0)
        # Bar rises to 2536 -> peak_profit=36 >= 0.95*28 -> moves SL to breakeven >= 2507.5
        adapter.step({"ETH": {"ts_ms": ts0 + 3_600_000, "open": 2505.0, "high": 2536.0, "low": 2502.0, "close": 2530.0}})
        live_sl = adapter.list_protective_orders("ETH-USDT-SWAP")[0]["sl_trigger_px"]
        self.assertGreaterEqual(live_sl, 2507.5)

        # Peak 2580 then pullback to 2550 triggers MOMENTUM_PULLBACK in both kernel and adapter
        adapter.step({"ETH": {"ts_ms": ts0 + 7_200_000, "open": 2530.0, "high": 2580.0, "low": 2528.0, "close": 2575.0}})
        adapter.step({"ETH": {"ts_ms": ts0 + 10_800_000, "open": 2575.0, "high": 2576.0, "low": 2549.0, "close": 2550.0}})
        closed = [t for t in adapter._trades if t.get("exit_reason") == "MOMENTUM_PULLBACK"]
        self.assertEqual(len(closed), 1)
        dec = evaluate_managed_exit_step(
            is_long=True, entry_px=2500.0, cur_px=2550.0, atr=20.0, prec=2,
            old_sl=2520.0, peak_price=2580.0, peak_profit_px=80.0, r_unit=28.0,
        )
        self.assertEqual(dec.exit_action, "MOMENTUM_PULLBACK")


class OpportunityBundleAndReevalTests(unittest.TestCase):
    def _bars_1h_shock_fade(self):
        bars = []
        ts = 1_700_000_000_000
        for i in range(22):
            bars.append([ts + i * 3_600_000, 100.0, 101.0, 99.0, 100.0, 10.0])
        # Impulse bar up (shock > 1.8*ATR)
        bars.append([ts + 22 * 3_600_000, 100.0, 106.0, 99.8, 105.5, 45.0])
        # Two closed reclaim bars back inside prior 24h range
        bars.append([ts + 23 * 3_600_000, 105.5, 105.6, 101.0, 101.5, 25.0])
        bars.append([ts + 24 * 3_600_000, 101.5, 102.0, 100.5, 100.8, 20.0])
        return bars

    def test_shock_fade_is_shadow_gated_by_default_and_bundle_builds_reeval(self):
        bars_1h = self._bars_1h_shock_fade()
        cands_default = evaluate_1h_shock_candidates("SOL-USDT-SWAP", "SOL", bars_1h, 100.8, precision=2)
        self.assertEqual(len(cands_default), 1)
        self.assertEqual(cands_default[0].playbook, "shock_confirm_fade")
        self.assertTrue(cands_default[0].shadow_only)

        # With allow_experimental=True, shock_confirm_fade enters active candidates & triggers reeval
        bundle = evaluate_rule_pool_bundle(
            [{"instId": "SOL-USDT-SWAP", "name": "SOL", "price": 100.8, "precision": 2, "bars_1h": bars_1h, "features_4h": {}}],
            min_net_rr=1.6,
            max_gross_rr=2.8,
            as_of_ms=bars_1h[-1][0] + 3_600_000,
            allow_experimental=True,
            open_positions=[{
                "instId": "SOL-USDT-SWAP",
                "side": "long",
                "entry_playbook": "S4_DONCHIAN_BREAKOUT",
                "entry_regime": "BULL_TREND",
                "current_regime": "BEAR_TREND",
                "markPx": 100.8,
                "trailingStopPx": 101.2,
                "takeProfitPx": 103.0,
            }],
        )
        self.assertEqual(len(bundle.candidates), 1)
        self.assertEqual(len(bundle.reevals), 1)
        reeval = bundle.reevals[0]
        self.assertFalse(reeval.thesis_intact)
        self.assertEqual(reeval.recommended_action, "REVERSE_AFTER_CLOSE")
        self.assertIsNotNone(reeval.reverse_candidate)

    def test_oos_and_cross_venue_cost_schedule(self):
        report = evaluate_oos_and_cross_venue_costs([
            {"playbook": "S4_DONCHIAN_BREAKOUT", "window": "2025H2", "gross_bps": 45.0}
            for _ in range(25)
        ] + [
            {"playbook": "wide_range_repricing", "window": "2025H1", "gross_bps": 6.0}
            for _ in range(10)
        ])
        self.assertTrue(report["S4_DONCHIAN_BREAKOUT"]["promote_eligible"])
        self.assertFalse(report["wide_range_repricing"]["promote_eligible"])
        self.assertLess(report["wide_range_repricing"]["venue_mean_net_bps"]["okx"], 0.0)


class ReplaySubprocessAndExtractionTests(unittest.TestCase):
    def test_execute_job_on_disk_and_module_exports(self):
        with mock.patch.dict(os.environ, {"ASTRA_TESTING": "1"}):
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                job_file = Path(tmp) / ("a" * 32 + ".json")
                req = ReplayRequest(version_ids=["v1"], start="2026-06-01", end="2026-06-05")
                job_file.write_text(json.dumps({
                    "id": "a" * 32,
                    "status": "running",
                    "request": req.model_dump(mode="json"),
                    "venue": "okx",
                    "risk_snapshot": {"min_rr": 1.6, "max_rr": 2.8},
                }), encoding="utf-8")
                with mock.patch.object(strategy_replay_jobs, "run_strategy_replay", return_value={"arms": [{"ok": True}]}):
                    strategy_replay_jobs._execute_job_on_disk(job_file)
                saved = json.loads(job_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["status"], "completed")
                self.assertEqual(saved["report"], {"arms": [{"ok": True}]})

        self.assertIs(qf.compute_options_factors, quant_math.compute_options_factors)
        self.assertIs(qf.compute_btc_beta_and_residual, quant_math.compute_btc_beta_and_residual)
        self.assertTrue(callable(entry_guards.apply_phase2b_entry_risk_controls_impl))
        self.assertTrue(callable(cycle_helpers.archive_snapshot_and_shadow_eval))


if __name__ == "__main__":
    unittest.main()
