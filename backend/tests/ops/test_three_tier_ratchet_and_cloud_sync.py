"""Offline isolated test suite for Three-Tier Profit Ratchet & Cloud OCO Sync.
Validates:
1. Symmetric Long/Short Tier 1 Breakeven Lock (+1.5x ATR).
2. Symmetric Long/Short Tier 2 Wave Profit Lock (+2.2x ATR).
3. Symmetric Long/Short Kinetic Momentum Pullback Take-Profit (>= 2.0x ATR peak with 0.75x ATR pullback).
4. Cloud OCO algo stop synchronization (sync_cloud_algo_stop).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

scripts_dir = str(Path(__file__).resolve().parent.parent.parent / "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

import scripts.ai_factor_trader as aft
from tests.okx_algo_http_fixture import install_http


class ThreeTierRatchetAndCloudSyncTests(unittest.TestCase):
    # 注意：勿再向 aft 注入 SIMULATED_TRADING 全局——生产代码已删除该变量
    # (v7.6 环境重构)，旧注入会让测试绿而生产 NameError(09-08 事故根因)。
    # 本套测试直接调用 sync_cloud_algo_stop，任何对已删除全局的复活引用都会在此炸出 NameError。

    def setUp(self):
        self.http = install_http(self, aft)

    def test_sync_cloud_algo_stop_success_and_idempotence(self):
        row = self.http.rows[0]
        row['slTriggerPx'] = '2500'
        self.assertTrue(aft.sync_cloud_algo_stop('ETH-USDT-SWAP', 'long', 2500))
        self.assertEqual(self.http.calls('/api/v5/trade/amend-algos'), [])
        row['slTriggerPx'] = '2400'
        self.assertTrue(aft.sync_cloud_algo_stop('ETH-USDT-SWAP', 'long', 2500))
        self.assertEqual(self.http.calls('/api/v5/trade/amend-algos'), [
            ('POST', {'instId': 'ETH-USDT-SWAP', 'algoId': 'algo_long', 'newSlTriggerPx': '2500', 'newSlOrdPx': '-1'})])
        self.http.rows = []
        self.assertFalse(aft.sync_cloud_algo_stop('ETH-USDT-SWAP', 'long', 2600))
        self.http.failures['/api/v5/trade/orders-algo-pending'] = {'code':'50011','msg':'signature error'}
        self.assertFalse(aft.sync_cloud_algo_stop('ETH-USDT-SWAP', 'long', 2600))
        self.http.failures.clear()
        self.http.rows = [row]
        self.http.failures['/api/v5/trade/amend-algos'] = {'code':'0','data':[{'sCode':'51088','sMsg':'algo not found'}]}
        self.assertFalse(aft.sync_cloud_algo_stop('ETH-USDT-SWAP', 'long', 2600))

    def test_full_coverage_never_places_and_partial_gap_rechecks_four_times(self):
        self.assertTrue(aft.ensure_cloud_position_protection('ETH-USDT-SWAP', 'long', 2, 2600, 2400)[0])
        self.assertEqual(self.http.calls('/api/v5/trade/order-algo'), [])
        self.http.requests.clear()
        partial = self.http.row(size='0.5')
        full = self.http.row(size='2')
        self.http.pending = [[partial], [partial], [partial], [partial], [full]]
        ok, detail = aft.ensure_cloud_position_protection('ETH-USDT-SWAP', 'long', 2, 2600, 2400)
        self.assertTrue(ok, detail)
        self.assertEqual(self.http.calls('/api/v5/trade/order-algo')[0][1]['sz'], '1.5')
        self.assertEqual(len(self.http.calls('/api/v5/trade/orders-algo-pending')), 5)
        self.assertEqual(aft.time.sleep.call_args_list, [unittest.mock.call(0.5)] * 4)

    def test_failed_place_or_unverifiable_recheck_fails_closed(self):
        self.http.rows = []
        self.http.failures['/api/v5/trade/order-algo'] = {
            'code': '0', 'data': [{'sCode': '51000', 'sMsg': 'rejected'}]}
        ok, detail = aft.ensure_cloud_position_protection('ETH-USDT-SWAP', 'long', 2, 2600, 2400)
        self.assertFalse(ok)
        self.assertIn('51000', detail)
        self.assertEqual(len(self.http.calls('/api/v5/trade/orders-algo-pending')), 1)
        self.http.failures.clear()
        self.http.requests.clear()
        self.http.pending = [[]] * 5
        ok, detail = aft.ensure_cloud_position_protection('ETH-USDT-SWAP', 'long', 2, 2600, 2400)
        self.assertFalse(ok)
        self.assertIn('could not be verified', detail)
        self.assertEqual(len(self.http.calls('/api/v5/trade/orders-algo-pending')), 5)

    def test_long_three_tier_ratchet_progression(self):
        f = {
            "instId": "ETH-USDT-SWAP",
            "name": "ETH",
            "price": 2500.0,
            "atr": 20.0,
            "precision": 2,
            "ctVal": 0.1,
            "type": "crypto",
            "market_data_valid": True,
        }
        curr_pos = {"pos": "2.0", "side": "long", "avgPx": "2500.0", "upl": 0.0}
        trackers = {}
        executed_actions = []

        # 1. Initial State: entry 2500, ATR 20, initial wide stop = 2500 - 20*1.4 = 2472.0
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:00:00", executed_actions)
        self.assertFalse(closed)
        t = trackers["ETH-USDT-SWAP_long"]
        self.assertEqual(t["trailingStopPx"], 2472.0)

        # 1.5. Price rises to 2517 (profit = +17.0 >= 0.55R = 15.4) -> Triggers Tier 0.5 Halfway Risk-Cut (-0.35R = 2490.2)
        f["price"] = 2517.0
        curr_pos["upl"] = 3.4
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:10:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("半程减险", t["stage_desc"])
        self.assertGreaterEqual(t["trailingStopPx"], 2490.0)
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 2. Price rises to 2525 (profit = +25.0 >= 0.80R = 22.4) -> Triggers Tier 1 Breakeven (+0.30% cushion)
        f["price"] = 2525.0
        curr_pos["upl"] = 5.0
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:15:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("已推保本无风险", t["stage_desc"])
        # 2500 * 1.003 = 2507.5
        self.assertGreaterEqual(t["trailingStopPx"], 2507.5)
        # 双腿方案下 [TP1 腿, 余仓腿] 两条委托的止损均同步上移（2 次 amend-algos）
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 3. Price rises to 2550 (profit = +50.0 >= 1.25R = 35.0) -> Triggers Tier 2 Chandelier Wave Profit Lock
        f["price"] = 2550.0
        curr_pos["upl"] = 10.0
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:30:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("锁定大波段利润", t["stage_desc"])
        # Chandelier: max(2500 + 0.65*20 = 2513, 2550 - 1.1*20 = 2528.0)
        self.assertGreaterEqual(t["trailingStopPx"], 2528.0)
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 4. Price surges to 2560 (profit 60.0 >= 1.35R=37.8), then pulls back to 2546 (pullback 14.0 >= 0.55*ATR=11.0, above floor 2538)
        # Should trigger Tier 3 Kinetic Momentum Pullback Exit
        f["price"] = 2560.0
        aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:45:00", executed_actions)
        self.assertEqual(t["highWaterMark"], 2560.0)

        f["price"] = 2546.0
        curr_pos["upl"] = 9.2
        with patch("scripts.ai_factor_trader.record_trade"):
            closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 11:00:00", executed_actions)
            self.assertTrue(closed)
            self.assertEqual(reason, "已移动止盈")
            self.assertEqual(self.http.calls("/api/v5/trade/close-position")[-1][1]["posSide"], "long")

    def test_short_three_tier_ratchet_progression(self):
        f = {
            "instId": "ETH-USDT-SWAP",
            "name": "ETH",
            "price": 2500.0,
            "atr": 20.0,
            "precision": 2,
            "ctVal": 0.1,
            "type": "crypto",
            "market_data_valid": True,
        }
        curr_pos = {"pos": "2.0", "side": "short", "avgPx": "2500.0", "upl": 0.0}
        trackers = {}
        executed_actions = []

        # 1. Initial State: entry 2500, ATR 20, initial wide stop = 2500 + 20*1.4 = 2528.0
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:00:00", executed_actions)
        self.assertFalse(closed)
        t = trackers["ETH-USDT-SWAP_short"]
        self.assertEqual(t["trailingStopPx"], 2528.0)

        # 1.5. Price drops to 2483 (profit = +17.0 >= 0.55R = 15.4) -> Triggers Tier 0.5 Halfway Risk-Cut (+0.35R = 2509.8)
        f["price"] = 2483.0
        curr_pos["upl"] = 3.4
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:10:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("半程减险", t["stage_desc"])
        self.assertLessEqual(t["trailingStopPx"], 2510.0)
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 2. Price drops to 2475 (profit = +25.0 >= 0.80R = 22.4) -> Triggers Tier 1 Breakeven (-0.30% cushion)
        f["price"] = 2475.0
        curr_pos["upl"] = 5.0
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:15:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("已推保本无风险", t["stage_desc"])
        # 2500 * (1 - 0.003) = 2492.5
        self.assertLessEqual(t["trailingStopPx"], 2492.5)
        # 双腿方案下 [TP1 腿, 余仓腿] 两条委托的止损均同步下移（2 次 amend-algos）
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 3. Price plunges to 2450 (profit = +50.0 >= 1.25R = 35.0) -> Triggers Tier 2 Chandelier Wave Profit Lock
        f["price"] = 2450.0
        curr_pos["upl"] = 10.0
        before = len(self.http.calls("/api/v5/trade/amend-algos"))
        closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:30:00", executed_actions)
        self.assertFalse(closed)
        self.assertIn("锁定大波段利润", t["stage_desc"])
        # Chandelier: min(2500 - 0.65*20 = 2487, 2450 + 1.1*20 = 2472.0)
        self.assertLessEqual(t["trailingStopPx"], 2472.0)
        self.assertEqual(len(self.http.calls("/api/v5/trade/amend-algos")), before + 2)

        # 4. Price plunges to 2440 (profit 60.0 >= 1.35R=37.8), then rebounds to 2454 (rebound 14.0 >= 0.55*ATR=11.0, below floor 2462)
        # Should trigger Tier 3 Kinetic Momentum Pullback Exit for Short
        f["price"] = 2440.0
        aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 10:45:00", executed_actions)
        self.assertEqual(t["lowWaterMark"], 2440.0)

        f["price"] = 2454.0
        curr_pos["upl"] = 9.2
        with patch("scripts.ai_factor_trader.record_trade"):
            closed, reason = aft.manage_position_tp_and_trailing(f, curr_pos, trackers, "2026-09-07 11:00:00", executed_actions)
            self.assertTrue(closed)
            self.assertEqual(reason, "已移动止盈")
            self.assertEqual(self.http.calls("/api/v5/trade/close-position")[-1][1]["posSide"], "short")


class CloudOcoHttpBoundaryTests(unittest.TestCase):
    """US-007 终审边界：冻结假 DEMO 凭证，patch okx_rest 模块绑定的 urlopen，
    让 ensure_cloud_position_protection / sync_cloud_algo_stop 全链路真实执行到
    HTTP 边界——断言端点、签名头、x-simulated-trading 与请求体形状（ordType=oco、
    newSlTriggerPx/newSlOrdPx）。毫秒级，零联网。"""

    def setUp(self):
        self.http = install_http(self, aft)
        from scripts.okx_runtime import freeze_environment, unfreeze_environment
        freeze_environment({
            "ASTRA_OKX_ENV": "demo",
            "OKX_DEMO_API_KEY": "AK-demo", "OKX_DEMO_SECRET_KEY": "SK-demo",
            "OKX_DEMO_PASSPHRASE": "PP-demo",
        })
        self.addCleanup(unfreeze_environment)
        self.captured = []

    def _fake(self, rows_for):
        import json
        def urlopen(req, timeout=None):
            self.captured.append(req)
            url = req.full_url
            rows = rows_for(url, req)
            m = MagicMock()
            m.read.return_value = json.dumps({"code": "0", "data": rows}).encode()
            m.__enter__.return_value = m
            m.__exit__.return_value = False
            return m
        return urlopen

    def _headers(self, req):
        return {k.lower(): v for k, v in req.header_items()}

    def test_coverage_gap_places_v5_algo_oco_then_verifies(self):
        import json
        rows_covered = [{
            "algoId": "777", "instId": "SOL-USDT-SWAP", "state": "effective",
            "posSide": "long", "side": "sell", "reduceOnly": "true", "sz": "4",
            "actualSz": "4", "tpTriggerPx": "106", "slTriggerPx": "101",
        }]
        calls = {"n": 0}
        def rows_for(url, req):
            calls["n"] += 1
            if "/api/v5/trade/order-algo" in url:
                return [{"algoId": "777", "sCode": "0"}]
            # first pending query: no coverage; subsequent: full coverage
            return [] if calls["n"] == 1 else rows_covered
        with patch.object(aft.okx_rest, "urlopen", side_effect=self._fake(rows_for)), \
             patch.object(aft.time, "sleep"):
            ok, detail = aft.ensure_cloud_position_protection("SOL-USDT-SWAP", "long", 4.0, 106, 101)
        self.assertTrue(ok, detail)
        self.assertIn("repaired and verified", detail)
        get0, post1 = self.captured[0], self.captured[1]
        self.assertIn("/api/v5/trade/orders-algo-pending", get0.full_url)
        self.assertIn("instType=SWAP", get0.full_url)
        self.assertIn("ordType=oco", get0.full_url)
        h = self._headers(post1)
        self.assertEqual(h["ok-access-key"], "AK-demo")
        self.assertEqual(h["x-simulated-trading"], "1")
        self.assertIn("ok-access-sign", h)
        body = json.loads(post1.data.decode())
        self.assertEqual(post1.get_method(), "POST")
        self.assertEqual(body["ordType"], "oco")
        self.assertEqual(body["instId"], "SOL-USDT-SWAP")
        self.assertEqual(body["side"], "sell")
        self.assertEqual(body["posSide"], "long")
        self.assertEqual(body["tdMode"], "cross")
        self.assertEqual(str(body["reduceOnly"]).lower(), "true")
        self.assertEqual(str(body["cxlOnClosePos"]).lower(), "true")
        self.assertEqual(str(body["sz"]), "4")
        self.assertEqual(str(body["tpTriggerPx"]), "106")
        self.assertEqual(str(body["slOrdPx"]), "-1")
        self.assertIn("instId=SOL-USDT-SWAP", get0.full_url)

    def test_ratchet_amend_hits_v5_amend_algos_with_market_sl_px(self):
        import json
        rows_live = [{
            "algoId": "algo_500", "instId": "ETH-USDT-SWAP", "state": "live",
            "posSide": "long", "slTriggerPx": "2400.0", "tpTriggerPx": "2600",
        }]
        def rows_for(url, req):
            if "/api/v5/trade/amend-algos" in url:
                return [{"algoId": "algo_500", "sCode": "0"}]
            return rows_live
        with patch.object(aft.okx_rest, "urlopen", side_effect=self._fake(rows_for)):
            res = aft.sync_cloud_algo_stop("ETH-USDT-SWAP", "long", 2500.0)
        self.assertTrue(res)
        get0, post1 = self.captured
        self.assertIn("/api/v5/trade/orders-algo-pending", get0.full_url)
        self.assertEqual(post1.get_method(), "POST")
        self.assertIn("/api/v5/trade/amend-algos", post1.full_url)
        body = json.loads(post1.data.decode())
        self.assertIsInstance(body, dict)
        self.assertEqual(body["instId"], "ETH-USDT-SWAP")
        self.assertEqual(body["algoId"], "algo_500")
        self.assertEqual(str(body["newSlTriggerPx"]), "2500")
        self.assertEqual(body["newSlOrdPx"], "-1")
        self.assertEqual(self._headers(post1)["x-simulated-trading"], "1")

    def test_missing_credentials_fail_closed_zero_http(self):
        from scripts.okx_runtime import unfreeze_environment, freeze_environment
        unfreeze_environment()
        freeze_environment({"ASTRA_OKX_ENV": "demo"})  # no keys at all
        self.captured.clear()
        with patch.object(aft.okx_rest, "urlopen", side_effect=AssertionError("network!")):
            ok1, detail1 = aft.ensure_cloud_position_protection("SOL-USDT-SWAP", "long", 4.0, 106, 101)
            ok2 = aft.sync_cloud_algo_stop("SOL-USDT-SWAP", "long", 100.0)
        self.assertFalse(ok1)
        self.assertIn("unable to verify", detail1)
        self.assertFalse(ok2)


if __name__ == "__main__":
    unittest.main()
