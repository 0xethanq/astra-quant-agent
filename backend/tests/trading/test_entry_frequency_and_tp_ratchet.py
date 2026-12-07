"""Regression & behavior tests for Entry Frequency + Four-Tier Profit Ratchet optimization."""
from __future__ import annotations

import unittest

from scripts.brain.calibration import calibrate_confidence
from scripts.factors.okx_quant_factors import classify_rsi_zone
from scripts.trader.protection import ai_tightens_stop, ratcheted_trailing_stop
from scripts.trader.tp1 import compute_tp1
from scripts.trader.trigger_scanner import scan_factor_triggers


class EntryFrequencyAndTpRatchetTests(unittest.TestCase):
    def test_rsi_zone_unlocks_pullback_limit_zone_in_strong_trends(self):
        # 4H BEAR: <22 extreme, 22~35 pullback limit zone, 35~48 healthy, 48~68 rally sell
        self.assertEqual(classify_rsi_zone(18.0, "BEAR"), "OVERSOLD_NO_CHASE")
        self.assertEqual(classify_rsi_zone(28.0, "BEAR"), "BEAR_PULLBACK_LIMIT_ZONE")
        self.assertEqual(classify_rsi_zone(40.0, "BEAR"), "BEAR_HEALTHY")
        self.assertEqual(classify_rsi_zone(55.0, "BEAR"), "BEAR_RALLY_SELL")
        # 4H BULL symmetric
        self.assertEqual(classify_rsi_zone(82.0, "BULL"), "OVERBOUGHT_NO_CHASE")
        self.assertEqual(classify_rsi_zone(72.0, "BULL"), "BULL_PULLBACK_LIMIT_ZONE")
        self.assertEqual(classify_rsi_zone(60.0, "BULL"), "BULL_HEALTHY")
        self.assertEqual(classify_rsi_zone(42.0, "BULL"), "BULL_PULLBACK_BUY")

    def test_event_wakeup_fires_on_pullback_zone_and_profit_giveback(self):
        snapshot = {
            "instruments": [
                {
                    "instId": "BTC-USDT-SWAP",
                    "price": 100.0,
                    "atr_1h": 2.0,
                    "market_regime": "TREND_EXPANSION",
                    "composite_alpha_score": -32.0,
                    "trend_momentum": {"macro_4h_regime": "BEAR", "rsi_zone": "BEAR_RALLY_SELL"},
                    "volume_profile": {"vwap_24h": 100.5},
                }
            ]
        }
        res = scan_factor_triggers(snapshot, now_ts=1000.0)
        self.assertFalse(res["should_wake"])
        pb_triggers = [t for t in res["triggers"] if t["type"] == "pullback_zone_entered"]
        self.assertTrue(pb_triggers)
        self.assertEqual(pb_triggers[0]["severity"], "medium")

        # Small giveback (MFE = +0.85R, giveback = 0.45R) should NOT noise-warn;
        # Meaningful giveback (MFE = +1.50R >= 1.35R, now +0.80R -> giveback 0.70R >= 0.65R) warns at medium severity
        snap_pos = {
            "instruments": [
                {"instId": "ETH-USDT-SWAP", "price": 108.0, "atr_1h": 2.0, "market_regime": "TREND_EXPANSION"}
            ]
        }
        trackers = {
            "ETH-USDT-SWAP_long": {
                "entryPx": 100.0,
                "initialStopPx": 90.0,   # 1R = 10.0
                "highWaterMark": 115.0,  # +1.50R
                "lowWaterMark": 99.0,
            }
        }
        positions = [{"instId": "ETH-USDT-SWAP", "side": "long", "avgPx": 100.0, "markPx": 108.0}]
        res_gb = scan_factor_triggers(snap_pos, active_positions=positions, trackers=trackers, now_ts=2000.0)
        gb_triggers = [t for t in res_gb["triggers"] if t["type"] == "profit_giveback_warning"]
        self.assertTrue(gb_triggers)
        self.assertEqual(gb_triggers[0]["severity"], "medium")

    def test_tp1_split_supported_for_aggressive_1_4_rr(self):
        # Entry 100, SL 98 (1R = 2.0), TP2 = 102.8 (1.4R), ATR = 1.4
        tp1 = compute_tp1(100.0, 1.4, True, prec=2, multiple=1.5, initial_stop_px=98.0, tp2_px=102.8)
        self.assertIsNotNone(tp1)
        self.assertGreater(tp1, 100.0)
        self.assertLess(tp1, 102.8)

    def test_four_tier_ratchet_risk_cut_and_chandelier_lock(self):
        # Tier 0.5: peak +0.60R (12.0 >= 11.0), below Tier 1 (16.0) -> SL tightens to -0.35R (93.0)
        sl0, desc0 = ratcheted_trailing_stop(
            is_long=True, entry_px=100.0, atr=10.0, prec=2,
            peak_profit_px=12.0, old_sl=86.0,
            tier1_breakeven_trigger=16.0, tier2_lock_trigger=25.0,
            tier0_risk_cut_trigger=11.0, risk_cut_sl=93.0,
        )
        self.assertEqual(sl0, 93.0)
        self.assertIn("半程减险", desc0)

        # Tier 2: Chandelier trail with 1.1x ATR & 0.65x ATR floor
        sl2, desc2 = ratcheted_trailing_stop(
            is_long=True, entry_px=100.0, atr=10.0, prec=2,
            peak_profit_px=30.0, old_sl=100.3,
            tier1_breakeven_trigger=11.5, tier2_lock_trigger=17.5,
            peak_price=130.0, chandelier_atr_mult=1.1, tier2_lock_atr_mult=0.65,
        )
        # peak - 1.1*10 = 119.0 > entry + 0.65*10 = 106.5
        self.assertEqual(sl2, 119.0)
        self.assertIn("锁定大波段利润", desc2)

    def test_ai_tightens_stop_supports_agile_thresholds_and_preserves_defaults(self):
        pos = {"posSide": "long", "avgPx": 100.0, "markPx": 101.8, "atr": 2.0}
        inst = {"suggested_sl_price": 100.8}
        # Default (1.2x ATR profit = 2.4) rejects
        self.assertFalse(ai_tightens_stop(inst, pos))
        # Agile (0.80x ATR profit = 1.6, 0.45x ATR buffer = 0.9 -> 101.8-100.8=1.0 >= 0.9) accepts
        self.assertTrue(ai_tightens_stop(inst, pos, min_profit_atr=0.80, safe_buffer_atr=0.45))

    def test_calibration_clamps_shrinkage_and_requires_min_global_samples(self):
        # 6 global losses (<10 min_needed) -> should NOT crush raw confidence
        small_rows = [{"status": "closed", "pnl": -10.0} for _ in range(6)]
        self.assertEqual(calibrate_confidence(80.0, ledger_rows=small_rows), 80.0)
        # 20 global losses -> clamped to max -10% shift (80 -> 70, not 35)
        many_losses = [{"status": "closed", "pnl": -10.0} for _ in range(20)]
        self.assertEqual(calibrate_confidence(80.0, ledger_rows=many_losses), 70.0)


if __name__ == "__main__":
    unittest.main()
