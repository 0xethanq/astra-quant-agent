"""Phase 1 P0 缺陷修复回归测试集。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.council.role_normalizer import resolve_adopted_role
from scripts import okx_rest, self_improvement_engine as sie
from scripts.brain.cycle_parts import normalize_position_management
from scripts.evolution.exit_quality import analyze_exit_quality
from scripts.factors import candles_15m, okx_quant_factors as qf, scoring
from scripts.factors.defaults import build_default_factors
from scripts.trader import entry_execution, factors as trader_factors, position_mgmt, scale_out, sizing


class Phase1P0FixesTests(unittest.TestCase):
    def test_p0_1_position_margin_populated_and_computed_fallback(self):
        item = {
            "instId": "SUI-USDT-SWAP",
            "name": "SUI",
            "base_sz": 1.0,
            "ctVal": 10.0,
            "minSz": 1.0,
            "precision": 4,
            "type": "crypto",
        }
        pos = {"instId": "SUI-USDT-SWAP", "posSide": "long", "pos": "5", "avgPx": "2.0", "upl": "1.0", "lever": "5"}
        f = trader_factors.fetch_single_instrument_data(
            item,
            [pos],
            1000.0,
            news_sentiment_file="",
            fetch_candles_direct=lambda *a, **k: [],
            instrument_profile=lambda *a, **k: {"tp_atr_mult": 2.2, "sl_atr_mult": 1.3},
            load_adaptive_config=lambda: {},
        )
        self.assertIsNotNone(f["position"])
        self.assertAlmostEqual(f["position"]["margin"], 20.0, places=4)

    def test_p0_2_equity_vs_availbal_and_intra_cycle_open_risk_r(self):
        okx_rest._record_balance_equity([{
            "totalEq": "10000.0",
            "details": [{"ccy": "USDT", "eq": "10000.0", "availBal": "2000.0"}],
        }])
        eq = sizing.resolve_account_equity_usdt(2000.0)
        self.assertEqual(eq, 10000.0)

        open_r = sizing.estimate_portfolio_open_risk_r(
            all_factors=[],
            trackers={},
            equity_usdt=10000.0,
            risk_per_trade_ratio=0.02,
            max_risk_per_trade_usdt=0.0,
            pending_inst_ids={"BTC-USDT-SWAP", "ETH-USDT-SWAP"},
            in_cycle_open_risk_r=1.0,
        )
        self.assertAlmostEqual(open_r, 3.0, places=3)

        entry_execution._reset_cycle_budget({"BTC-USDT-SWAP", "ETH-USDT-SWAP"})
        entry_execution._CYCLE_BUDGET["open_risk_r"] = 1.0
        ok, sz, _m, reason = entry_execution._apply_phase2b_entry_risk_controls(
            is_long=True,
            f={"instId": "SOL-USDT-SWAP", "tier": "tier_2_momentum", "atr": 2.0, "atr_1h": 2.0},
            ai_conf=85.0,
            limit_px=100.0,
            sl_px=95.0,
            actual_sz=10.0,
            ai_margin=100.0,
            ai_lever=3.0,
            ct_val=1.0,
            step_sz=1.0,
            min_sz=1.0,
            usdt_available=2000.0,
            asset_margin_cap=600.0,
            all_factors=[],
            trackers={},
        )
        self.assertFalse(ok)
        self.assertEqual(sz, 0.0)
        self.assertIn("组合在途风险已近上限", reason)

    def test_p0_3_scale_out_uses_px_prec_and_mark_px(self):
        mock_okx = MagicMock()
        mock_okx.place_order.return_value = [{"ordId": "123"}]
        mock_okx.position.return_value = {"instId": "DOGE-USDT-SWAP", "pos": "50"}
        mock_okx.pending_algo_orders.return_value = []
        captured = {}

        def _ensure_oco(inst_id, pos_side, sz, tp_px, sl_px, **kwargs):
            captured.update({"sl_px": sl_px, "sz": sz, **kwargs})
            return True, "ok"

        f = {
            "instId": "DOGE-USDT-SWAP",
            "name": "DOGE",
            "price": 0.10,
            "atr": 0.01,
            "ctVal": 100.0,
            "minSz": 1.0,
            "precision": 5,
            "market_data_valid": True,
        }
        from scripts.trader.position_universe import _active_venue

        curr_pos = {
            "instId": "DOGE-USDT-SWAP",
            "side": "long",
            "pos": "100",
            "avgPx": "0.10000",
            "markPx": "0.12000",
            "lever": "3",
            "precision": 0,  # size precision = 0, price precision = 5
            "venue": _active_venue(),
        }
        trackers = {
            "DOGE-USDT-SWAP_long": {
                "scale_out_phase": 0,
                "entry_sz": 100.0,
                "initialStopPx": 0.09000,
                "takeProfitPx": 0.15000,
                "scale_out_tp": 0.11500,
            }
        }
        actions = []
        ok, _ = scale_out.execute_scale_out_if_eligible(
            f,
            curr_pos,
            trackers,
            "2026-12-03 19:00:00",
            actions,
            okx_rest=mock_okx,
            ensure_cloud_position_protection=_ensure_oco,
        )
        self.assertTrue(ok)
        # 保本锁利垫 = max(0.30%*0.10, 0.20*(0.10-0.09)) = 0.002 -> 0.10200（沿用 5 位价格精度）
        self.assertAlmostEqual(captured["sl_px"], 0.102, places=5)

    def test_p0_4_update_sl_tp_keeps_both_sl_and_tp_and_executes_both(self):
        out = normalize_position_management(
            [{
                "instId": "BTC-USDT-SWAP",
                "action": "UPDATE_SL_TP",
                "suggested_sl_price": 81000.0,
                "suggested_tp1_price": 86000.0,
                "suggested_tp2_price": 90000.0,
                "confidence": 85.0,
                "reason": "同步收紧止损与上调目标",
            }],
            {"BTC-USDT-SWAP"},
            safe_float=lambda v, d=0.0: float(v or d),
        )
        self.assertEqual(out[0]["action"], "UPDATE_SL_TP")
        self.assertEqual(out[0]["suggested_sl_price"], 81000.0)
        self.assertEqual(out[0]["suggested_tp1_price"], 86000.0)
        self.assertEqual(out[0]["suggested_tp2_price"], 90000.0)

        with tempfile.TemporaryDirectory() as td:
            mgmt_file = Path(td) / "ai_pos_mgmt.json"
            mgmt_file.write_text(
                __import__("json").dumps({
                    "timestamp": int(time.time()),
                    "instructions": out,
                }),
                encoding="utf-8",
            )
            mock_okx = MagicMock()
            mock_okx.pending_algo_orders.return_value = [
                {"algoId": "a1", "state": "live", "posSide": "long", "slTriggerPx": "79000", "tpTriggerPx": "85000"},
            ]
            trackers = {
                "BTC-USDT-SWAP_long": {
                    "scale_out_phase": 0,
                    "trailingStopPx": 79000.0,
                    "takeProfitPx": 85000.0,
                    "scale_out_tp": 84000.0,
                    "leg_algo_ids": {"tp1": "a1", "tp2": "a1"},
                    "px_prec": 1,
                    "atr_1h": 500.0,
                }
            }
            from scripts.trader.position_universe import _active_venue

            pos_dict = {
                "BTC-USDT-SWAP": {
                    "instId": "BTC-USDT-SWAP",
                    "posSide": "long",
                    "pos": "1",
                    "avgPx": "80000",
                    "markPx": "83000",
                    "atr_1h": 500.0,
                    "venue": _active_venue(),
                }
            }
            actions = []
            with patch("scripts.trader.tp_sync.sync_cloud_algo_tp", return_value=(True, "TP 已更新", {"tp2": 90000.0})) as mock_tp:
                position_mgmt.execute_ai_position_management(
                    pos_dict,
                    trackers,
                    "2026-12-03 19:00:00",
                    actions,
                    ai_position_management_file=str(mgmt_file),
                    ai_tightens_stop=lambda *a: True,
                    close_position_confirmed=lambda *a, **k: (True, "ok"),
                    okx_rest=mock_okx,
                    venue_registry=None,
                    current_environment=lambda: types.SimpleNamespace(mode="demo"),
                )
            mock_okx.amend_algo_sl.assert_called_once()
            mock_tp.assert_called_once()
            self.assertEqual(trackers["BTC-USDT-SWAP_long"]["trailingStopPx"], 81000.0)

    def test_p0_5_scoring_uses_rsi_1h_flat_rsi_is_50_and_timestamp_aligned_beta(self):
        # 1H RSI=72 overextended should gate long even if 15m rsi_14=55
        f = build_default_factors("BTC-USDT-SWAP", "BTC")
        f["trend_momentum"] = {
            "adx_1h": 30.0,
            "rsi_1h": 72.0,
            "rsi_14": 55.0,
            "macro_4h_regime": "BULL",
            "macd_hist": 1.0,
            "macd_accel": 1.0,
            "macd_divergence": "BULLISH",
        }
        f["smart_money_derivatives"] = {"oi_price_quadrant": "LONG_BUILDUP"}
        f["volume_money_flow"] = {"cvd_1h_usd": 5e6, "taker_buy_sell_ratio": 1.3}
        scoring.score_composite_alpha(f)
        self.assertEqual(f["signal_recommendation"], "WAIT")

        # Flat candle RSI in okx_quant_factors & candles_15m == 50.0
        rsi_res = qf.compute_rsi_factors([100.0] * 20, [100.0] * 20, "CHOP")
        self.assertEqual(rsi_res["rsi_1h"], 50.0)
        self.assertEqual(rsi_res["rsi_15m"], 50.0)
        f15 = {"price": 100.0, "volatility_channel": {}, "trend_momentum": {}, "volume_money_flow": {}}
        candles_15m.compute_15m_indicators(
            [[str(1_700_000_000_000 + i * 900_000), "100", "100", "100", "100", "10", "10", "1000", "1"] for i in range(20)][::-1],
            f15,
            safe_float=lambda x: float(x or 0.0),
        )
        self.assertEqual(f15["trend_momentum"]["rsi_14"], 50.0)

        # Stale liquidation cascade relative to real now_ms expires
        stale_ts = 1_700_000_000_000
        det = [{"posSide": "long", "sz": "100", "bkPx": "100", "time": str(stale_ts)}]
        lu, su, bias = qf.summarize_liquidations(det, 1.0, window_hours=4.0, now_ms=stale_ts + 24 * 3600 * 1000)
        self.assertEqual(lu, 0.0)
        self.assertEqual(su, 0.0)
        self.assertEqual(bias, "BALANCED")

        # Timestamp alignment in BTC Beta
        btc_ts = [1000 * 3600 * i for i in range(1, 30)]
        btc_c = [100.0 * (1.01 ** i) for i in range(1, 30)]
        alt_ts = btc_ts[-15:]
        alt_c = [50.0 * (1.02 ** i) for i in range(15)]
        beta_out = qf.compute_btc_beta_and_residual(alt_c, btc_c, asset_ts_1h=alt_ts, btc_ts_1h=btc_ts)
        self.assertIsNotNone(beta_out["btc_beta"])

    def test_p0_7_exit_quality_fields_populated_and_role_normalizer_negation(self):
        with tempfile.TemporaryDirectory() as td:
            ledger_file = Path(td) / "ledger.json"
            journal_file = Path(td) / "journal.json"
            ledger_file.write_text(__import__("json").dumps([{
                "inst": "BTC",
                "side": "多(LONG)",
                "open_time": "2026-12-03 10:00:00",
                "close_time": "2026-12-03 14:00:00",
                "status": "closed",
                "pnl": 100.0,
                "net_pnl": 100.0,
                "gross_pnl": 105.0,
                "fee": 5.0,
                "open_px": 80000.0,
                "close_px": 82000.0,
                "entry_px": 80000.0,
                "initial_stop_px": 79000.0,
                "mfe_pct": 4.0,
                "mae_pct": -0.5,
                "mfe_r": 3.2,
                "mae_r": -0.4,
                "exit_cause": "tp2",
            }]), encoding="utf-8")
            journal_file.write_text("[]", encoding="utf-8")
            with patch.object(sie, "LEDGER_JSON_FILE", str(ledger_file)), \
                 patch.object(sie, "load_signal_journal", return_value={}), \
                 patch.object(sie, "TARGET_INSTRUMENTS", ["BTC"]):
                rows = sie.load_closed_trades("2026-01-01 00:00:00")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["open_px"], 80000.0)
            self.assertEqual(rows[0]["close_px"], 82000.0)
            self.assertEqual(rows[0]["initial_stop_px"], 79000.0)
            eq = analyze_exit_quality(closed_trades=rows, min_sample=1)
            self.assertIsNotNone(eq["overall"])
            self.assertIsNotNone(eq["overall"]["avg_give_back_r"])
            self.assertIsNotNone(eq["overall"]["avg_efficiency_pct"])

        roles = {
            "trader_trend": {"name": "稳健"},
            "trader_momentum": {"name": "动能"},
            "trader_quant": {"name": "量化"},
        }
        keys = ["trader_trend", "trader_momentum", "trader_quant"]
        self.assertEqual(
            resolve_adopted_role({"action": "BUY_LONG", "reasoning": "驳回交易员 A，采纳交易员 B"}, roles, keys),
            "trader_momentum",
        )
        self.assertEqual(
            resolve_adopted_role({"action": "BUY_LONG", "reasoning": "交易员 A 与交易员 C 都有道理"}, roles, keys),
            "trader_trend",
        )


if __name__ == "__main__":
    unittest.main()
