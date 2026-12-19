"""Phase 3 升级验证：置信度校准、净R:R、Thesis Card追踪、WS多频道/预警、Chandelier追踪与协方差组合风险。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.execution import circuit_breaker as cb, portfolio_risk
from scripts import ai_brain_trader as abt, market_stream, order_risk
from scripts.brain import account_text, calibration, decisions
from scripts.trader import position_universe, protection, trigger_scanner


class Phase3IntelligenceTests(unittest.TestCase):
    def test_confidence_calibration_and_net_rr_fee_deduction(self):
        # 10 笔同型态全败样本，将过度自信的 90% 下拉收缩
        rows = [
            {"status": "closed", "inst": "BTC", "setup_type": "BREAKOUT", "market_regime": "SQUEEZE_BREAKOUT", "pnl": -20.0}
            for _ in range(10)
        ]
        cal = calibration.calibrate_confidence(90.0, setup_type="BREAKOUT", symbol="BTC", regime="SQUEEZE_BREAKOUT", ledger_rows=rows)
        self.assertLess(cal, 60.0)
        self.assertGreaterEqual(cal, 35.0)

        # 过窄止损（0.15% 距离）即便毛 1.37R（落入 [1.35, 1.40) 弹性带），在双边费率+滑点扣除后净期望仍不足而被拒
        ok_narrow, reason_narrow, _ = order_risk.validate_quote_geometry_and_rr(
            "BUY_LONG", 100.0, 100.205, 99.85, confidence=85.0
        )
        self.assertFalse(ok_narrow)
        self.assertIn("净期望不足", reason_narrow)

        # 校准后低置信度传入时，低于基准 R:R 交易亦被拒
        ok_cal, _, _ = order_risk.validate_quote_geometry_and_rr(
            "BUY_LONG", 100.0, 113.0, 90.0, confidence=85.0, calibrated_confidence=cal
        )
        self.assertFalse(ok_cal)

    def test_schema_no_85_anchor_and_thesis_card_rendering(self):
        self.assertNotIn('"confidence": 85.0', abt.READONLY_OUTPUT_SCHEMA)
        self.assertIn("thesis_card", abt.READONLY_OUTPUT_SCHEMA)
        eth_example = abt.READONLY_OUTPUT_SCHEMA.split('"ETH-USDT-SWAP"', 1)[1]
        self.assertNotIn('"playbook": "wide_range_repricing"', eth_example)
        from scripts.brain import portfolio_v2
        addendum = portfolio_v2.build_v2_system_addendum()
        self.assertIn("range_missing_closed_rejection", addendum)
        self.assertIn("严禁输出 wide_range_repricing", addendum)

        pkg = {
            "instId": "ETH-USDT-SWAP",
            "name": "ETH",
            "price": 3000.0,
            "data_quality": "valid",
            "market_regime": "TREND_EXPANSION",
            "quant_factors": {"composite_alpha_score": 56.0},
            "position": {"instId": "ETH-USDT-SWAP", "side": "long", "avgPx": "2950", "markPx": "3000", "upl": "25.0", "uplRatio": "0.02"},
            "atr": 45.0,
        }
        cache = decisions.assemble_decision_cache(
            [pkg],
            {
                "ETH-USDT-SWAP": {
                    "action": "BUY_LONG",
                    "confidence": 74.0,
                    "leverage": 3,
                    "margin_usdt": 100.0,
                    "entry_price": 2950.0,
                    "take_profit_price": 3100.0,
                    "stop_loss_price": 2880.0,
                    "thesis_card": {
                        "setup_type": "PULLBACK_CONTINUATION",
                        "thesis": "4H多头回踩VWAP企稳",
                        "invalidation_condition": "4H转BEAR",
                        "expected_horizon_hours": 10,
                    },
                }
            },
            set(),
            {},
            "2026-12-03 10:00:00",
            "macro ok",
            data_dir="",
            max_leverage=5,
            min_leverage=2,
            safe_float=lambda v, d=0.0: float(v) if v is not None else d,
            get_system_version_tag=lambda: "v8.9.0",
            validate=lambda p, d, a, s: decisions.validate_and_filter_decision(p, d, a, s, safe_float=lambda v, df=0.0: float(v) if v is not None else df),
        )
        dec = cache["ETH-USDT-SWAP"]["decision"]
        self.assertEqual(dec["thesis_card"]["setup_type"], "PULLBACK_CONTINUATION")
        self.assertEqual(dec["calibrated_confidence"], 74.0)

        trackers = {
            "ETH-USDT-SWAP_long": {
                "trailingStopPx": 2880.0,
                "highWaterMark": 3010.0,
                "thesis_card": dec["thesis_card"],
                "market_regime": "TREND_EXPANSION",
                "entry_score": 58.0,
            }
        }
        pkg["market_regime"] = "CHOP_MEAN_REVERSION"
        pkg["quant_factors"]["composite_alpha_score"] = 12.0
        pos_list = position_universe.collect_okx_position_payloads([pkg], trackers)
        txt = account_text.build_position_lines(pos_list, safe_float=lambda v, d=0.0: float(v) if v is not None else d)
        self.assertIn("PULLBACK_CONTINUATION", txt)
        self.assertIn("4H转BEAR", txt)
        self.assertIn("58.0→12.0", txt)

    def test_ws_books5_trades_alerts_and_circuit_fast_fail(self):
        pl = market_stream.subscribe_payload("okx", "BTC-USDT-SWAP", channels=("tickers", "books5", "trades"))
        self.assertEqual([a["channel"] for a in pl["args"]], ["tickers", "books5", "trades"])

        p_book = market_stream.parse_frame("okx", {
            "arg": {"channel": "books5", "instId": "USDC-USDT-SWAP"},
            "data": [{"ts": "1700000000000", "bids": [["0.97", "100"]], "asks": [["0.98", "100"]]}],
        })
        self.assertEqual(p_book["ticks"][0]["kind"], "books5")
        self.assertAlmostEqual(p_book["ticks"][0]["price"], 0.975)

        p_trade = market_stream.parse_frame("okx", {
            "arg": {"channel": "trades", "instId": "BTC-USDT-SWAP"},
            "data": [{"ts": "1700000000100", "px": "90000", "side": "sell", "sz": "2.5"}],
        })
        self.assertEqual(p_trade["ticks"][0]["kind"], "trade")

        buf = market_stream.TickBuffer()
        now_ms = int(time.time() * 1000)
        buf.put({"venue": "okx", "symbol": "USDC-USDT-SWAP", "price": 0.975, "local_ms": now_ms})
        buf.put({"venue": "okx", "symbol": "BTC-USDT-SWAP", "price": 100000.0, "local_ms": now_ms - 60_000})
        buf.put({"venue": "okx", "symbol": "BTC-USDT-SWAP", "price": 96000.0, "local_ms": now_ms})
        alerts = market_stream.evaluate_stream_alerts(buf, now_ms=now_ms)
        self.assertTrue(any(a["type"] == "stablecoin_depeg" for a in alerts))
        self.assertTrue(any(a["type"] == "btc_flash_crash" for a in alerts))

        with tempfile.TemporaryDirectory() as tmp:
            ws_file = Path(tmp) / "market_stream_health.json"
            ws_file.write_text(json.dumps({"schema_version": 1, "alerts": alerts}), encoding="utf-8")
            with patch.object(cb, "DATA_DIR", Path(tmp)):
                tripped, reason = cb.is_mtm_circuit_breaker_active(fetch_candles_fn=lambda *a, **k: [])
            self.assertTrue(tripped)
            self.assertIn("WS实时旁车", reason)

    def test_trigger_scanner_chandelier_trailing_and_portfolio_risk(self):
        snap = {
            "instruments": [
                {
                    "instId": "BTC-USDT-SWAP",
                    "market_regime": "VOL_SHOCK_CHAOS",
                    "composite_alpha_score": 52.0,
                    "trend_momentum": {"macro_4h_regime": "BEAR"},
                    "volatility_channel": {"atr_1h_pct": 4.5},
                }
            ]
        }
        res = trigger_scanner.scan_factor_triggers(
            snap,
            active_positions=[{"instId": "BTC-USDT-SWAP", "side": "long"}],
            trackers={"BTC-USDT-SWAP_long": {"thesis_card": {"invalidation_condition": "4H转BEAR或高波动"}}},
            prev_state={"last_regimes": {"BTC-USDT-SWAP": "TREND_EXPANSION"}},
            now_ts=1000.0,
        )
        self.assertTrue(res["should_wake"])
        types = {t["type"] for t in res["triggers"]}
        self.assertIn("regime_shift", types)
        self.assertIn("thesis_invalidation", types)
        # 冷却期内同事件去重
        res2 = trigger_scanner.scan_factor_triggers(snap, prev_state=res["state"], now_ts=1050.0, cooldown_s=300.0)
        self.assertEqual(res2["triggers"], [])

        # Tier-2 以上激活连续 Chandelier 追踪止损（peak - 1.5*ATR）
        sl_new, _ = protection.ratcheted_trailing_stop(
            is_long=True, entry_px=100.0, atr=2.0, prec=2,
            peak_profit_px=10.0, old_sl=102.0,
            tier1_breakeven_trigger=3.0, tier2_lock_trigger=4.6,
            peak_price=110.0, chandelier_atr_mult=1.5,
        )
        self.assertAlmostEqual(sl_new, 107.0)

        # 协方差调整组合风险 + MTM 日内回撤 + 资金费率保本线
        corr_r = portfolio_risk.portfolio_correlated_risk_r([1.0, 1.0], directions=[1.0, 1.0], btc_betas=[1.0, 1.0], avg_corr=0.65)
        self.assertGreater(corr_r, 1.41)
        self.assertLess(corr_r, 2.0)
        hedged_r = portfolio_risk.portfolio_correlated_risk_r([1.0, 1.0], directions=[1.0, -1.0], btc_betas=[1.0, 1.0], avg_corr=0.65)
        self.assertLess(hedged_r, 1.0)
        mtm = portfolio_risk.compute_mtm_daily_drawdown_usdt(-40.0, [{"upl": -120.0}], accrued_funding_usdt=-5.0)
        self.assertEqual(mtm, -165.0)
        be = portfolio_risk.funding_aware_breakeven_pct(0.0012, 0.001, 24.0, is_long=True)
        self.assertGreater(be, 0.0012)


if __name__ == "__main__":
    unittest.main()
