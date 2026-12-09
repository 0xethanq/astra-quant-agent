"""Tests for v9.4 E2: DSR, CSCV PBO, weekly block bootstrap, dimensional breakdown, and activation gate."""
from __future__ import annotations

from datetime import datetime, timezone
import random
import unittest

from astra_backend.agent.tools_trace import build_replay_attribution
from scripts.backtest.robustness import (
    compute_arm_robustness,
    compute_dimensional_breakdown,
    compute_pbo_cscv,
    compute_pbo_from_folds,
    deflated_sharpe_ratio,
    evaluate_activation_gate,
    weekly_block_bootstrap_ci,
)


def _ts_utc(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, 0, tzinfo=timezone.utc).timestamp() * 1000)


class RobustnessMetricsTest(unittest.TestCase):
    def test_deflated_sharpe_penalizes_multiple_trials_and_rewards_consistent_edge(self):
        rng = random.Random(7)
        strong = [0.0025 + rng.gauss(0.0, 0.001) for _ in range(200)]
        flat = [rng.gauss(0.0, 0.005) for _ in range(200)]

        d_strong_1 = deflated_sharpe_ratio(strong, n_trials=1)
        d_strong_50 = deflated_sharpe_ratio(strong, n_trials=50)
        d_flat = deflated_sharpe_ratio(flat, n_trials=10)

        self.assertTrue(d_strong_1["sufficient_samples"])
        self.assertGreater(d_strong_1["dsr"], 0.95)
        self.assertLessEqual(d_strong_50["dsr"], d_strong_1["dsr"])
        self.assertGreater(d_strong_50["benchmark_sharpe"], 0.0)
        self.assertLess(d_flat["dsr"], 0.5)

    def test_pbo_cscv_distinguishes_true_edge_from_overfit_noise(self):
        # Trial 0 has persistent positive edge across all 8 blocks; others are alternating traps
        n_bars = 80
        good = [0.003 if (i % 3 != 0) else -0.0005 for i in range(n_bars)]
        trap_a = [0.004 if i < 40 else -0.004 for i in range(n_bars)]
        trap_b = [-0.004 if i < 40 else 0.004 for i in range(n_bars)]
        res_edge = compute_pbo_cscv([good, trap_a, trap_b], n_subsets=8)
        self.assertTrue(res_edge["sufficient_samples"])
        self.assertEqual(res_edge["combinations_evaluated"], 70)
        self.assertLess(res_edge["pbo"], 0.35)

        # Pure mirrored traps (IS winner is always OOS loser) -> high PBO
        mirror_a = [0.005 if (i // 10) % 2 == 0 else -0.005 for i in range(n_bars)]
        mirror_b = [-0.005 if (i // 10) % 2 == 0 else 0.005 for i in range(n_bars)]
        res_overfit = compute_pbo_cscv([mirror_a, mirror_b], n_subsets=8)
        self.assertGreater(res_overfit["pbo"], 0.50)

    def test_pbo_from_folds(self):
        folds = [
            {"fold": 1, "total_trades": 10, "total_return_pct": 3.5},
            {"fold": 2, "total_trades": 8, "total_return_pct": -1.2},
            {"fold": 3, "total_trades": 12, "total_return_pct": 2.1},
        ]
        res = compute_pbo_from_folds(folds)
        self.assertTrue(res["sufficient_samples"])
        self.assertAlmostEqual(res["pbo_proxy"], 1.0 / 3.0, places=3)
        self.assertEqual(res["negative_oos_folds"], 1)

    def test_weekly_block_bootstrap_ci_is_deterministic_and_bounded(self):
        trades = [
            {"net_pnl": 120.0, "ts_ms": _ts_utc(2026, 1, 5, 10)},
            {"net_pnl": 80.0, "ts_ms": _ts_utc(2026, 1, 6, 12)},
            {"net_pnl": 150.0, "ts_ms": _ts_utc(2026, 1, 13, 14)},
            {"net_pnl": 90.0, "ts_ms": _ts_utc(2026, 1, 20, 16)},
            {"net_pnl": 110.0, "ts_ms": _ts_utc(2026, 1, 27, 18)},
        ]
        r1 = weekly_block_bootstrap_ci(trades, initial_equity=10_000.0, n_resamples=300, seed=42)
        r2 = weekly_block_bootstrap_ci(trades, initial_equity=10_000.0, n_resamples=300, seed=42)
        self.assertEqual(r1, r2)
        self.assertEqual(r1["weeks"], 4)
        self.assertTrue(r1["sufficient_samples"])
        self.assertGreater(r1["ci95_return_low_pct"], 0.0)
        self.assertGreaterEqual(r1["ci95_return_high_pct"], r1["ci95_return_low_pct"])

    def test_dimensional_breakdown_splits_regime_symbol_and_utc8_session(self):
        trades = [
            # 02:00 UTC -> 10:00 UTC+8 (ASIA_08_16)
            {
                "base": "BTC", "contracts": 1.0, "entry_price": 100.0, "exit_price": 110.0,
                "net_pnl": 10.0, "fee": 0.05, "entry_fee": 0.05, "initial_risk_usd": 5.0,
                "r_multiple": 2.0, "entry_regime": "BULL_TREND",
                "opened_ts_ms": _ts_utc(2026, 2, 1, 2), "ts_ms": _ts_utc(2026, 2, 1, 4),
            },
            # 10:00 UTC -> 18:00 UTC+8 (EUROPE_16_24)
            {
                "base": "ETH", "contracts": 2.0, "entry_price": 50.0, "exit_price": 47.0,
                "net_pnl": -6.0, "fee": 0.04, "entry_fee": 0.04, "initial_risk_usd": 6.0,
                "r_multiple": -1.0, "entry_regime": "RANGE",
                "opened_ts_ms": _ts_utc(2026, 2, 2, 10), "ts_ms": _ts_utc(2026, 2, 2, 12),
            },
            # 18:00 UTC -> 02:00 UTC+8 next day (US_00_08)
            {
                "base": "BTC", "contracts": 1.0, "entry_price": 110.0, "exit_price": 120.0,
                "net_pnl": 10.0, "fee": 0.05, "entry_fee": 0.05, "initial_risk_usd": 5.0,
                "r_multiple": 2.0, "entry_regime": "BULL_TREND",
                "opened_ts_ms": _ts_utc(2026, 2, 3, 18), "ts_ms": _ts_utc(2026, 2, 3, 20),
            },
        ]
        bd = compute_dimensional_breakdown(trades, initial_equity=1000.0)
        self.assertIn("BULL_TREND", bd["by_regime"])
        self.assertIn("RANGE", bd["by_regime"])
        self.assertEqual(bd["by_regime"]["BULL_TREND"]["trades"], 2)
        self.assertEqual(bd["by_regime"]["BULL_TREND"]["win_rate_pct"], 100.0)
        self.assertIn("ASIA_08_16", bd["by_session"])
        self.assertIn("EUROPE_16_24", bd["by_session"])
        self.assertIn("US_00_08", bd["by_session"])
        self.assertGreater(bd["turnover_ratio"], 0.0)

    def test_activation_gate_and_replay_attribution_integration(self):
        trades = [
            {
                "base": "BTC", "contracts": 1.0, "entry_price": 100.0, "exit_price": 105.0,
                "net_pnl": 80.0, "fee": 0.1, "entry_fee": 0.1, "exit_reason": "TAKE_PROFIT",
                "entry_regime": "BULL_TREND", "opened_ts_ms": _ts_utc(2026, 1, 1 + i, 2),
                "ts_ms": _ts_utc(2026, 1, 1 + i, 6),
            }
            for i in range(20)
        ]
        eq_curve = [{"ts_ms": _ts_utc(2026, 1, 1) + i * 3600_000, "equity": 10_000.0 + i * 40.0 + (i % 3) * 5.0} for i in range(60)]
        pack = compute_arm_robustness(trades=trades, equity_curve=eq_curve, initial_equity=10_000.0, max_drawdown_pct=2.5)
        self.assertTrue(pack["robustness"]["activation_gate"]["passed"])

        # Fail gate when too few trades or high drawdown
        weak_gate = evaluate_activation_gate(pack["robustness"], max_drawdown_pct=25.0)
        self.assertFalse(weak_gate["passed"])
        self.assertTrue(any("最大回撤" in w for w in weak_gate["warnings"]))

        # build_replay_attribution computes fallback robustness/regime/session even for legacy jobs
        job = {
            "id": "abc123",
            "status": "completed",
            "request": {"symbols": ["BTC-USDT-SWAP"], "initial_equity": 10_000.0},
            "report": {
                "venue": "okx",
                "symbols": ["BTC-USDT-SWAP"],
                "cost_model": {"source": "calibrated", "total_samples": 12},
                "arms": [{
                    "version_id": "v1",
                    "name": "Test V2",
                    "mode": "llm_portfolio_v2",
                    "metrics": {
                        "initial_equity": 10_000.0,
                        "max_drawdown_pct": 2.5,
                        "trades": trades,
                        "equity_curve": eq_curve,
                    },
                }],
            },
        }
        attr = build_replay_attribution(job)
        self.assertEqual(attr["cost_model"]["source"], "calibrated")
        arm0 = attr["arms"][0]
        self.assertIn("robustness", arm0)
        self.assertIn("BULL_TREND", arm0["by_regime"])
        self.assertIn("ASIA_08_16", arm0["by_session"])


if __name__ == "__main__":
    unittest.main()
