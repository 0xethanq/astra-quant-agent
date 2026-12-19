"""Unit tests for ``scripts.trader.entry_support`` helpers."""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.trader import entry_support  # noqa: E402


class EntrySupportTests(unittest.TestCase):
    def test_extract_pyramiding_metrics_fallback(self):
        c_accel, oi = entry_support.extract_pyramiding_metrics({
            "price": 100.0,
            "macd_accel": 0.5,
            "smart_money_derivatives": {"oi_price_quadrant": "long_build"},
        })
        self.assertAlmostEqual(c_accel, 0.5)
        self.assertEqual(oi, "long_build")

    def test_attach_entry_venue_context_sets_metadata(self):
        ctx: dict = {}
        entry_support.attach_entry_venue_context(
            ctx,
            atr=1.2,
            f={"tickSz": "0.1", "name": "BTC", "instId": "BTC-USDT-SWAP", "price": 50000.0},
            is_scale_in=False,
            entry_plan={"playbook": "trend"},
            guard={"min_px": 49000.0},
            range_plan={"entry": 50000.0},
            ai_decision={"playbook": "trend", "schema_version": "llm_portfolio_v2"},
            inst_id="BTC-USDT-SWAP",
            logger=logging.getLogger(__name__),
        )
        self.assertEqual(ctx["atr"], 1.2)
        self.assertEqual(ctx["entry_plan"], {"playbook": "trend"})
        self.assertEqual(ctx["playbook"], "trend")


if __name__ == "__main__":
    unittest.main()
