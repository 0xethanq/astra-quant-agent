"""Direct unit coverage for extracted factor and news submodules."""
from __future__ import annotations

import datetime
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.brain import cycle_runner, dispatch_v3, output_schema, package_cache, risk_budget  # noqa: E402
from scripts.evolution import cohort, ledger_join, llm_review  # noqa: E402
from scripts.factors import okx_indicators  # noqa: E402
from scripts.news import sources as news_sources  # noqa: E402


class ExtractedSubmodulesTests(unittest.TestCase):
    def test_dispatch_v3_and_package_cache_smoke(self):
        self.assertTrue(callable(dispatch_v3._dispatch_v3_and_persist_decisions))
        self.assertEqual(package_cache.FOUR_STATE_REGIMES - {"TREND_EXPANSION", "SQUEEZE_BREAKOUT", "CHOP_MEAN_REVERSION", "VOL_SHOCK_CHAOS"}, set())
        self.assertEqual(risk_budget.build_risk_budget_text(None), "[MISSING_CONTEXT:risk_budget]")
        self.assertIsNone(cycle_runner.pending_order_margin_usdt_impl({}, []))
        self.assertIs(output_schema.SYSTEM_PROMPT, output_schema.READONLY_OUTPUT_SCHEMA)

    def test_evolution_cohort_and_llm_review_smoke(self):
        self.assertEqual(cohort.coerce_display_str({"title": "风控", "detail": "执行止损"}), "【风控】执行止损")
        self.assertTrue(callable(llm_review.compose_evolution_prompts_impl))
        self.assertIsNone(
            ledger_join.match_snapshot_impl(
                {}, "BTC-USDT-SWAP", "2026-12-19 00:00:00",
                side_aliases={"long": "long"}, max_stale_seconds=3600, max_post_fill_lag_seconds=1200,
            )
        )
    def test_okx_indicators_pure_calculations(self):
        state = okx_indicators.classify_macd_momentum_state(0.5, 0.1)
        self.assertEqual(state, "BULL_EXPANDING")
        quad = okx_indicators.classify_derivatives_quadrant(1.2, 3.0)
        self.assertEqual(quad, "LONG_BUILDUP")
        depth = okx_indicators.compute_depth_factors(None, 100.0)
        self.assertEqual(depth["depth_bias"], "INSUFFICIENT_DATA")

    def test_news_sources_feed_datetime_parsing(self):
        parsed = news_sources.parse_feed_datetime(
            "2026-12-19T10:00:00Z",
            datetime.timezone(datetime.timedelta(hours=8)),
        )
        self.assertIsNotNone(parsed)
        ts_ms, iso_str = parsed
        self.assertGreater(ts_ms, 0)
        self.assertTrue(iso_str.startswith("2026-12-19T18:00:00+08:00"))


if __name__ == "__main__":
    unittest.main()
