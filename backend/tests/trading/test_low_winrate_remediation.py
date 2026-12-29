"""Targeted regression tests for the Phase 0-3 low-winrate remediation fixes."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from astra_backend import strategy_replay, strategy_workbench  # noqa: E402
from scripts import ai_brain_trader as abt, ai_factor_trader as aft, evolution_shield, protection_watchdog, risk_constants  # noqa: E402
from scripts.brain import calibration, stage5_reeval  # noqa: E402
from scripts.factors import dual_engine, okx_quant_factors as qf, regime, scoring  # noqa: E402
from scripts.trader.pyramiding import pyramiding_gate  # noqa: E402


class Phase0To3RemediationTests(unittest.TestCase):
    def test_risk_constants_and_budget_text_disclose_correlated_cap(self):
        self.assertEqual(risk_constants.DEFAULTS["ASTRA_MAX_CORRELATED_RISK_R"], 1.5)
        self.assertEqual(risk_constants.DEFAULTS["ASTRA_MAX_SCALE_IN_COUNT"], 1)
        self.assertEqual(risk_constants.DEFAULTS["ASTRA_TIME_STOP_HOURS"], 0.0)
        self.assertEqual(risk_constants.DEFAULTS["ASTRA_STOP_COOLDOWN_MINUTES"], 60)
        self.assertEqual(risk_constants.DEFAULTS["ASTRA_AI_DECISION_INTERVAL_MINUTES"], 60)
        txt = abt.build_risk_budget_text(10000.0)
        self.assertIn(f"{risk_constants.MAX_CORRELATED_RISK_R:g}", txt)

    def test_v2_workbench_draft_defaults_to_strict_4h_and_60m(self):
        with patch("astra_backend.llm_manager.get_active_llm_runtime", return_value={"model": "test", "api_format": "openai_chat", "api_key": "k"}):
            spec_v2 = strategy_workbench.freeze_draft(strategy_workbench.StrategyDraft(name="v2", mode="llm_portfolio_v2"))
            self.assertEqual(spec_v2["counter_4h_policy"], "llm_decides")
            self.assertEqual(spec_v2["cadence_minutes"], 60)
            spec_legacy = strategy_workbench.freeze_draft(strategy_workbench.StrategyDraft(name="v1", mode="llm"))
            self.assertEqual(spec_legacy["cadence_minutes"], 15)

    def test_pyramiding_uses_unleveraged_price_ratio_and_requires_be_stop(self):
        # AI-only pyramiding allows scale-in when principal is protected (trailing_sl >= entry) within count & margin cap.
        allow, _ = pyramiding_gate(
            is_long=True,
            f={"name": "BTC", "price": 101.0},
            pos_upl=5.0,
            pos_upl_ratio=0.05,
            pos_avg_px=100.0,
            curr_margin=100.0,
            trailing_sl=100.2,
            scale_count=0,
            c_accel=0.2,
            oi_quadrant="LONG_BUILDUP",
            ai_margin=50.0,
            actual_sz=1.0,
            ct_val=1.0,
            ai_lever=5,
            ai_conf=90.0,
            min_scale_in_profit_ratio=0.02,
            max_scale_in_count=1,
            min_scale_in_confidence=85.0,
            asset_margin_cap=500.0,
        )
        self.assertTrue(allow)

        # Even +3% unleveraged move without trailing_sl >= entry must be blocked (`and`, not `or`).
        allow_no_be, _ = pyramiding_gate(
            is_long=True,
            f={"name": "BTC", "price": 103.0},
            pos_upl=15.0,
            pos_upl_ratio=0.15,
            pos_avg_px=100.0,
            curr_margin=100.0,
            trailing_sl=97.0,
            scale_count=0,
            c_accel=0.2,
            oi_quadrant="LONG_BUILDUP",
            ai_margin=50.0,
            actual_sz=1.0,
            ct_val=1.0,
            ai_lever=5,
            ai_conf=90.0,
            min_scale_in_profit_ratio=0.02,
            max_scale_in_count=1,
            min_scale_in_confidence=85.0,
            asset_margin_cap=500.0,
        )
        self.assertFalse(allow_no_be)

        # Both >= 2% unleveraged move AND trailing_sl >= entry passes.
        allow_ok, is_scale = pyramiding_gate(
            is_long=True,
            f={"name": "BTC", "price": 103.0},
            pos_upl=15.0,
            pos_upl_ratio=0.15,
            pos_avg_px=100.0,
            curr_margin=100.0,
            trailing_sl=100.5,
            scale_count=0,
            c_accel=0.2,
            oi_quadrant="LONG_BUILDUP",
            ai_margin=50.0,
            actual_sz=1.0,
            ct_val=1.0,
            ai_lever=5,
            ai_conf=90.0,
            min_scale_in_profit_ratio=0.02,
            max_scale_in_count=1,
            min_scale_in_confidence=85.0,
            asset_margin_cap=500.0,
        )
        self.assertTrue(allow_ok)
        self.assertTrue(is_scale)

    def test_stage5_reeval_rejects_inverted_geometry(self):
        with tempfile.TemporaryDirectory() as td:
            watch = Path(td) / "watch.json"
            bad_llm = lambda msgs, strat: json.dumps({
                "schema_version": "llm_portfolio_v2",
                "macro_assessment": "bear",
                "regime_conflicts": [],
                "decisions": {
                    "ETH-USDT-SWAP": {
                        "action": "SELL_SHORT",
                        "playbook": "trend_continuation",
                        "execution_style": "pullback_limit",
                        "confidence": 85.0,
                        "entry_price": 3000.0,
                        "stop_loss_price": 2900.0,  # invalid short stop < entry
                        "take_profit_price": 2700.0,
                    }
                }
            })
            decisions_out = stage5_reeval.run_stage5_reversal_reeval(
                watched_items=[{
                    "instId": "ETH-USDT-SWAP",
                    "name": "ETH",
                    "closed_side": "long",
                    "closed_at": int(time.time()),
                    "expires_at": int(time.time()) + 1800,
                    "reason": "reversal_watch",
                }],
                all_factors=[{
                    "instId": "ETH-USDT-SWAP",
                    "name": "ETH",
                    "price": 3000.0,
                    "atr_1h": 30.0,
                    "market_data_valid": True,
                    "macro_4h": "BEAR",
                }],
                strategy={"decision_mode": "llm_portfolio_v2", "mode": "llm_portfolio_v2"},
                watch_path=str(watch),
                llm_request_fn=bad_llm,
            )
            self.assertEqual(decisions_out, {})

    def test_watchdog_resolves_trailing_stop_and_filters_inst_id(self):
        tp, sl, _tp1 = protection_watchdog._resolve_tp_sl_targets(
            {"posSide": "long", "avgPx": "100", "takeProfitPx": "110", "trailingStopPx": "96"},
            [],
            "long",
        )
        self.assertEqual(tp, 110.0)
        self.assertEqual(sl, 96.0)
        with tempfile.TemporaryDirectory() as td:
            tracker_p = Path(td) / "trackers.json"
            tracker_p.write_text("{}", encoding="utf-8")
            mock_rest = MagicMock()
            mock_rest.positions.return_value = [{"instId": "BTC-USDT-SWAP", "pos": "1", "posSide": "long", "avgPx": "70000"}]
            mock_rest.pending_algo_orders.return_value = [
                {"instId": "ETH-USDT-SWAP", "posSide": "long", "state": "live", "algoId": "eth1", "cTime": "1"}
            ]
            out = protection_watchdog.run_protection_watchdog(
                okx_rest_mod=mock_rest,
                tracker_path=tracker_p,
                ensure_protection_fn=lambda *a, **k: (True, "ok"),
                now_s=1_700_000_000.0,
            )
            self.assertEqual(len(out["renewed"]), 0)

    def test_prune_trackers_handles_net_mode_and_string_zero(self):
        trackers = {
            "BTC-USDT-SWAP_long": {"entryPx": 70000.0},
            "ETH-USDT-SWAP_short": {"entryPx": 3000.0},
        }
        aft.prune_trackers(trackers, {
            "BTC-USDT-SWAP": {"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": "0"},
            "ETH-USDT-SWAP": {"instId": "ETH-USDT-SWAP", "posSide": "net", "pos": "-2.0"},
        })
        self.assertNotIn("BTC-USDT-SWAP_long", trackers)
        self.assertIn("ETH-USDT-SWAP_short", trackers)

    def test_calibration_rejects_null_filter_rows_and_evolution_uses_probation(self):
        self.assertFalse(calibration._match_row(
            {"status": "closed", "inst": "BTC", "pnl": -50.0},
            setup_type="BREAKOUT", symbol="BTC", regime="TREND_EXPANSION",
        ))
        self.assertTrue(calibration._match_row(
            {"status": "closed", "inst": "BTC", "setup_type": "BREAKOUT", "market_regime": "TREND_EXPANSION", "pnl": -50.0},
            setup_type="BREAKOUT", symbol="BTC", regime="TREND_EXPANSION",
        ))

        out = evolution_shield._review_candidates(
            ["【风控】4H多头回踩EMA21缩量企稳且RSI低于65再考虑限价做多"],
            [],
            sample_size=6,
            strict=False,
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "probation")
        self.assertEqual(out[0]["health_score"], 55.0)

    def test_phase2_factor_precision_regime_and_scoring_fixes(self):
        self.assertEqual(qf.classify_rsi_zone(25.0, "BULL"), "BULL_DEEP_PULLBACK_WARN")
        self.assertEqual(qf.classify_rsi_zone(75.0, "BEAR"), "BEAR_DEEP_RALLY_WARN")

        # Sub-cent precision preserved in MACD and structural anchors
        closes = [0.000010 + i * 0.0000002 for i in range(40)]
        macd = qf.compute_macd_factors(closes, price=closes[-1])
        self.assertIsNotNone(macd["macd_hist"])
        self.assertNotEqual(macd["macd_hist"], 0.0)
        anchors = qf.compute_structural_anchors(
            closes_1h=closes, highs_1h=[c * 1.01 for c in closes], lows_1h=[c * 0.99 for c in closes],
            price=closes[-1], atr_1h=0.0000005,
        )
        self.assertLessEqual(anchors["long_anchor"]["entry"], closes[-1])
        self.assertGreaterEqual(anchors["short_anchor"]["entry"], closes[-1])

        # Missing bb_width_1h must not trigger squeeze=True even when rv_ratio < 0.70
        f = {
            "instId": "BTC-USDT-SWAP",
            "name": "BTC",
            "trend_momentum": {"adx_1h": 15.0, "macro_4h_regime": "RANGE"},
            "volatility_channel": {"bb_width_1h": None, "atr_1h_pct": 1.2},
            "relative_strength": {"rv_ratio_6h_72h": 0.50},
        }
        regime.classify_market_regime(f)
        self.assertFalse(f["volatility_channel"]["bb_squeeze"])

        # RISK_OFF macro_overlay blocks non-BTC BUY_LONG
        alt_f = {
            "instId": "SOL-USDT-SWAP",
            "name": "SOL",
            "trend_momentum": {
                "adx_1h": 30.0, "rsi_14": 58.0, "macd_hist": 1.0, "macd_accel": 1.0,
                "macd_divergence": "BULLISH", "macro_4h_regime": "BULL",
            },
            "smart_money_derivatives": {"oi_price_quadrant": "LONG_BUILDUP"},
            "volume_money_flow": {"cvd_1h_usd": 5e6, "taker_buy_sell_ratio": 1.3},
            "macro_overlay": {"macro_risk_tone": "RISK_OFF"},
        }
        scoring.score_composite_alpha(alt_f)
        self.assertEqual(alt_f["signal_recommendation"], "WAIT")

        # XX:01 thin taker_rows_1h[0] falls back to closed bar [1]
        cvd = qf.compute_cvd_factors(
            [["t0", "10", "20"]],
            [["t0", "100", "200"], ["t1", "50000", "100000"]],
            [100.0, 101.0],
        )
        self.assertEqual(cvd["cvd_1h_usd"], 50000.0)
        self.assertEqual(cvd["taker_buy_sell_ratio"], 2.0)

        # evaluate_dual_engine_pool preserves trend_guard_4h under trend_guard_v1
        sigs, _, _ = dual_engine.evaluate_dual_engine_pool(
            [{
                "instId": "ETH-USDT-SWAP",
                "name": "ETH",
                "price": 112.0,
                "precision": 2,
                "features_4h": {
                    "close_4h": 112.0, "atr_4h": 2.0, "ret_14d_pct": 8.0,
                    "donchian_high_60_4h": 111.0, "donchian_low_60_4h": 98.0,
                    "trend_guard_4h": {"previous_close": 110.0, "efficiency": 0.4, "true_range_atr": 1.1},
                },
            }],
            entry_policy=dual_engine.TREND_GUARD_V1,
        )
        self.assertTrue(sigs["ETH-USDT-SWAP"]["triggered"])

    def test_replay_v2_update_sl_sets_tighten_only(self):
        signals = strategy_replay.build_orders_from_v2_plan(
            plan={
                "position_management": [{
                    "instId": "BTC-USDT-SWAP",
                    "action": "UPDATE_SL",
                    "suggested_sl_price": 71000.0,
                }],
                "decisions": {},
            },
            packages=[{"instId": "BTC-USDT-SWAP", "name": "BTC", "price": 72000.0, "atr_4h": 1000.0}],
            adapter=MagicMock(equity=10000.0),
            live={"BTC": {"instId": "BTC-USDT-SWAP", "side": "long", "amount": 1.0, "entry_price": 70000.0,
                          "initial_sl_px": 68000.0, "ct_val": 1.0, "margin_locked": 1000.0}},
            owned={},
            risk={"min_rr": 1.2, "max_rr": 4.0, "max_positions": 5, "max_direction": 2,
                  "max_portfolio_open_r": 3.0, "max_initial_entry_r": 1.0, "leverage": 3,
                  "margin_ratio": 0.2, "risk_usdt": 200.0},
            risk_ratio=0.02,
            cadence_ms=3600000,
            timestamp_ms=1_700_000_000_000,
        )
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["action"], "UPDATE_SL")
        self.assertTrue(signals[0]["tighten_only"])


if __name__ == "__main__":
    unittest.main()
