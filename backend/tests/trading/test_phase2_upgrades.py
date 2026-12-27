"""Phase 2 升级验证：4 态体制、距离加权 OBI、smart IOC/post_only 路由、提示词去噪、LLM 熔断与退避。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from astra_backend.llm import call as llm_call, model_health, transport as llm_transport
from scripts.brain import prompt as brain_prompt
from scripts.factors import okx_quant_factors as qf, regime as factors_regime, scoring
from scripts.factors.defaults import build_default_factors
from scripts.trader import brackets, legs


class Phase2UpgradesTests(unittest.TestCase):
    def setUp(self):
        model_health.reset_runtime_circuits()

    def tearDown(self):
        model_health.reset_runtime_circuits()

    def test_four_state_regime_and_pool_macro_overlay(self):
        f_trend = build_default_factors("BTC-USDT-SWAP", "BTC")
        f_trend["price"] = 70000.0
        f_trend["trend_momentum"].update({"macro_4h_regime": "BULL", "adx_1h": 28.0})
        f_trend["volatility_channel"].update({"bb_width_1h": 4.2, "atr_1h_pct": 1.4})
        f_trend.setdefault("relative_strength", {})["rv_ratio_6h_72h"] = 1.15
        self.assertEqual(factors_regime.classify_market_regime(f_trend), "TREND_EXPANSION")
        self.assertFalse(f_trend["volatility_channel"]["bb_squeeze"])

        f_sq = build_default_factors("ETH-USDT-SWAP", "ETH")
        f_sq["price"] = 3000.0
        f_sq["trend_momentum"].update({"macro_4h_regime": "RANGE", "adx_1h": 15.0})
        f_sq["volatility_channel"].update({"bb_width_1h": 1.8, "atr_1h_pct": 0.9})
        f_sq["volume_money_flow"].update({"vol_ratio_15m": 1.9})
        self.assertEqual(factors_regime.classify_market_regime(f_sq), "SQUEEZE_BREAKOUT")
        self.assertTrue(f_sq["volatility_channel"]["bb_squeeze"])
        self.assertEqual(f_sq["volatility_channel"]["volatility_regime"], "LOW_SQUEEZE")

        f_chop = build_default_factors("SOL-USDT-SWAP", "SOL")
        f_chop["price"] = 150.0
        f_chop["trend_momentum"].update({"macro_4h_regime": "RANGE", "adx_1h": 14.0})
        f_chop["volatility_channel"].update({"bb_width_1h": 3.2, "atr_1h_pct": 1.1})
        f_chop["volume_money_flow"].update({"vol_ratio_15m": 0.9})
        self.assertEqual(factors_regime.classify_market_regime(f_chop), "CHOP_MEAN_REVERSION")

        f_shock = build_default_factors("DOGE-USDT-SWAP", "DOGE")
        f_shock["price"] = 0.2
        f_shock["volatility_channel"].update({"bb_width_1h": 6.0, "atr_1h_pct": 4.8})
        f_shock.setdefault("relative_strength", {})["rv_ratio_6h_72h"] = 2.4
        self.assertEqual(factors_regime.classify_market_regime(f_shock), "VOL_SHOCK_CHAOS")
        self.assertEqual(f_shock["volatility_channel"]["volatility_regime"], "SHOCK")

        f_trend["options_structure"].update({"available": True, "risk_reversal_25d_pct": -3.2, "atm_iv_pct": 52.0})
        f_trend["volume_profile"]["value_area_position"] = "ABOVE_VWAP"
        f_sq["trend_momentum"]["macro_4h_regime"] = "BULL"
        f_chop["trend_momentum"]["macro_4h_regime"] = "BULL"
        overlay = factors_regime.compute_pool_macro_overlay([f_trend, f_sq, f_chop, f_shock])
        self.assertEqual(overlay["btc_4h_regime"], "BULL")
        self.assertEqual(overlay["macro_risk_tone"], "RISK_ON")
        self.assertEqual(overlay["btc_25d_skew"], -3.2)
        self.assertEqual(f_chop["macro_overlay"]["macro_risk_tone"], "RISK_ON")

    def test_cvd_ratio_and_distance_weighted_obi_fallback(self):
        rows = [[1700000000000 + i * 300000, 100.0, 300.0] for i in range(12)]
        cvd = qf.compute_cvd_factors(rows, rows[:4], [100.0] * 12)
        self.assertIsNotNone(cvd["cvd_vol_ratio_1h"])
        self.assertAlmostEqual(cvd["cvd_vol_ratio_1h"], 0.5, places=3)

        # 无 numOrders 字段（模拟 Binance/Gate Top20 盘口），仍应激活距离衰减 OBI 与 50bps 深度
        depth = {
            "bids": [[str(100.0 - i * 0.02), "25.0"] for i in range(8)],
            "asks": [[str(100.05 + i * 0.02), "5.0"] for i in range(8)],
        }
        res = qf.compute_depth_factors(depth, 100.0)
        self.assertTrue(res["depth_reliable"])
        self.assertIsNotNone(res["obi_robust_pct"])
        self.assertGreater(res["obi_robust_pct"], 40.0)
        self.assertGreater(res["depth_usd_50bps"], 0.0)

    def test_scoring_regime_adaptation_vwap_halving_and_chop_reversion(self):
        # CHOP 震荡体制 + 低 ADX (<20) 下，极端价值区均值回归允许给出顺震荡信号
        f = build_default_factors("ETH-USDT-SWAP", "ETH")
        f["price"] = 3000.0
        f["trend_momentum"].update({
            "macro_4h_regime": "RANGE",
            "adx_1h": 14.0,
            "rsi_1h": 34.0,
            "rsi_14": 34.0,
            "rsi_zone": "RANGE_OVERSOLD",
            "rsi_divergence": "BULLISH",
            "macd_momentum_state": "BULL_TURNING",
            "macd_hist_accel": "UP",
        })
        f["volatility_channel"].update({"bb_width_1h": 3.0, "atr_1h_pct": 1.2})
        f["volume_profile"].update({"vwap_extreme_band": "LOWER_EXTREME"})
        f["volume_money_flow"].update({
            "cvd_1h_usd": 1000000.0,
            "cvd_vol_ratio_1h": 0.4,
            "cvd_divergence": "BULLISH",
            "vol_ratio_15m": 1.1,
        })
        f["smart_money_derivatives"].update({
            "taker_buy_sell_ratio": 1.25,
            "elite_divergence": "ALIGNED_BULL",
        })
        f["microstructure"].update({"depth_reliable": True, "obi_robust_pct": 30.0, "spread_bps": 2.0})
        factors_regime.classify_market_regime(f)
        score = scoring.score_composite_alpha(f)
        self.assertEqual(f["market_regime"], "CHOP_MEAN_REVERSION")
        self.assertAlmostEqual(score, 42.0)
        self.assertEqual(f["signal_recommendation"], "WAIT")

        # Independent momentum confirmation can qualify without relying on depth alone.
        f["trend_momentum"].update({"macd_hist": 1.0, "macd_accel": 1.0})
        confirmed = scoring.score_composite_alpha(f)
        self.assertGreaterEqual(confirmed, scoring.SCORE_SIGNAL_THRESHOLD)
        self.assertEqual(f["signal_recommendation"], "BUY_LONG")

        f["market_regime"] = "TREND_EXPANSION"
        self.assertAlmostEqual(scoring.score_composite_alpha(f), confirmed - 6.0)

    def test_smart_order_type_post_only_ioc_collar_and_limit_tp(self):
        # 非穿越回踩 => post_only
        self.assertEqual(
            brackets.resolve_smart_order_type(
                "smart",
                "limit",
                is_long=True,
                planned_px=99.5,
                bid_px=99.8,
                ask_px=100.0,
            ),
            "post_only",
        )
        # smart 触发追价时升级为带围栏 ioc
        self.assertEqual(
            brackets.resolve_smart_order_type(
                "smart",
                "market",
                is_long=True,
                planned_px=100.1,
                bid_px=99.9,
                ask_px=100.0,
            ),
            "ioc",
        )
        collar_long = brackets.compute_ioc_collar_price(
            is_long=True, bid_px=99.9, ask_px=100.0, market_px=100.0, atr_pct=0.01, prec=2
        )
        self.assertEqual(collar_long, 100.15)  # cap=min(0.0015, max(0.0004, 0.0025))=0.0015

        leg = {"sz": 2.0, "tp": 105.5, "sl": 97.0}
        self.assertEqual(legs.leg_payload(leg)["tpOrdPx"], "-1")
        self.assertEqual(legs.leg_payload(leg, limit_tp=True)["tpOrdPx"], "105.5")

    def test_prompt_prunes_unavailable_smart_money_and_includes_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            mult_path = Path(tmp) / "asset_multipliers.json"
            mult_path.write_text(json.dumps({"BTC": 1.25, "ETH": 1.0}), encoding="utf-8")
            mem_file = str(Path(tmp) / "memory.json")
            qf_pkg = build_default_factors("BTC-USDT-SWAP", "BTC")
            qf_pkg["macro_overlay"] = {
                "btc_4h_regime": "BULL",
                "pool_bull_pct": 75.0,
                "macro_risk_tone": "RISK_ON",
                "btc_25d_skew": 1.5,
            }
            pkg = {
                "name": "BTC",
                "instId": "BTC-USDT-SWAP",
                "price": 70000.0,
                "chg24h": 1.2,
                "bidPx": 69999.0,
                "askPx": 70001.0,
                "quant_factors": qf_pkg,
                "macro_overlay": qf_pkg["macro_overlay"],
            }
            captured_ctx = {}
            out = brain_prompt.construct_full_market_prompt(
                [pkg],
                active_positions_detail=[{"instId": "BTC-USDT-SWAP", "posSide": "long", "notionalUsd": 2000.0}],
                usdt_available=1000.0,
                runtime_context_out=captured_ctx,
                safe_float=lambda v, d=0.0: float(v) if v is not None else d,
                sl_atr_mult_for=lambda *a: 1.5,
                build_risk_budget_text=lambda u: f"avail={u}",
                active_profile=lambda: {"name": "稳健"},
                apply_module_layout=lambda p, prof, slot, desc, context=None: (context or {}).get("market_matrix", ""),
                system_version="8.9.0",
                ai_memory_md_file="",
                ai_memory_file=mem_file,
                news_sentiment_file="",
                max_leverage=5,
                min_leverage=1,
                max_scale_in_count=2,
                min_scale_in_confidence=80.0,
                max_margin_equity_ratio=0.3,
                _build_position_lines=lambda *a, **k: "",
                _build_pending_order_lines=lambda *a, **k: "",
            )
            self.assertNotIn("无公开 V5 等价接口", out)
            self.assertIn("全池宏观与组合风险摘要", out)
            self.assertIn("BTC:1.25x", out)
            self.assertIn("+2,000 USDT", out)

    def test_llm_runtime_circuit_breaker_and_targeted_400_strip(self):
        for _ in range(3):
            model_health.record_runtime_outcome("bad-primary", ok=False, threshold=3, cooldown_s=60.0)
        self.assertTrue(model_health.is_model_circuit_open("bad-primary"))

        primary_rt = {
            "id": "bad-primary",
            "model": "bad-m",
            "base_url": "https://bad.invalid/v1",
            "api_key": "k",
            "fallback_model_ids": ["good-fallback"],
        }
        cfg = {
            "active_model_id": "bad-primary",
            "fallback_model_ids": ["good-fallback"],
            "request_attempts": 1,
            "request_timeout": 10.0,
            "models": [
                primary_rt,
                {"id": "good-fallback", "model": "good-m", "base_url": "https://good.invalid/v1", "api_key": "k"},
            ],
        }
        called_models = []

        def fake_attempt(cand, messages, temp, rf, timeout):
            called_models.append(cand["model"])
            return "ok", "", {}, 42

        with patch("astra_backend.llm.call._attempt_llm_call", side_effect=fake_attempt):
            content, _, _, _ = llm_call.execute_llm_request(
                lambda: cfg["models"][0],
                lambda mid: next((m for m in cfg["models"] if m["id"] == mid), None),
                lambda e: None,
                [{"role": "user", "content": "hi"}],
            )
        self.assertEqual(content, "ok")
        self.assertEqual(called_models, ["good-m"])

        # Targeted 400 param stripping: only temperature rejected => keep response_format
        cand = {"model": "gpt-test", "base_url": "https://x.invalid/v1", "api_key": "k", "api_format": "openai_chat", "reasoning_effort": "none"}
        seen_payloads = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, size=None):
                return self._body[:size]

        def fake_urlopen(req, timeout=10.0):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if len(seen_payloads) == 1:
                fp = MagicMock()
                fp.read.return_value = b'{"error": "Unsupported parameter: temperature"}'
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, fp)
            return _FakeResp(json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            content, _, _, _ = llm_transport._attempt_llm_call(
                cand, [{"role": "user", "content": "test"}], 0.7, {"type": "json_object"}, 5.0
            )
        self.assertEqual(content, "{}")
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("temperature", seen_payloads[0])
        self.assertNotIn("temperature", seen_payloads[1])
        self.assertIn("response_format", seen_payloads[1])


if __name__ == "__main__":
    unittest.main()
