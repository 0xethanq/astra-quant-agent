"""US-001 封闭测试：scripts/okx_rest.py 统一 V5 直签客户端。

封闭三律对齐：
- 律①：一切交易所调用停在 HTTP 边界——patch `scripts.okx_rest.urlopen`（import 时
  绑定的别名，patch 位置即生效位置），零 subprocess、零真实网络。
- 律②：okx_rest 在 import 时绑定 `urlopen` 与 `current_environment`，测试 patch 的
  是 okx_rest 命名空间内的名字，而非 urllib.request 源头的同名函数。
- 律③：只钉住跨故事契约（方法名、异常、签名口径、头、端点路径、数组体），不钉历史
  CLI 实现。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import ssl
import unittest
import urllib.parse
from tempfile import TemporaryDirectory
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import scripts.okx_rest as okx_rest
from astra_backend import okx_broker
from scripts.okx_runtime import freeze_environment, unfreeze_environment

DEMO_ENV = {
    "ASTRA_OKX_ENV": "demo",
    "OKX_DEMO_API_KEY": "DEMO_AK", "OKX_DEMO_SECRET_KEY": "DEMO_SK", "OKX_DEMO_PASSPHRASE": "DEMO_PP",
}
LIVE_ENV = {
    "ASTRA_OKX_ENV": "live",
    "OKX_LIVE_API_KEY": "LIVE_AK", "OKX_LIVE_SECRET_KEY": "LIVE_SK", "OKX_LIVE_PASSPHRASE": "LIVE_PP",
}
UNCONFIGURED_ENV = {"ASTRA_OKX_ENV": "demo"}  # 无任何键 → configured False


def _response(code="0", msg="", data=None):
    body = json.dumps({"code": code, "msg": msg, "data": data if data is not None else []}).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _captured(mock):
    """Return (method, url, headers_lower, data_bytes) of the single urlopen call."""
    mock.assert_called_once()
    request = mock.call_args.args[0]
    headers = {str(key).lower(): value for key, value in request.header_items()}
    return request.get_method(), request.full_url, headers, request.data


def _expected_sign(secret: str, timestamp: str, method: str, path_with_query: str, body_text: str) -> str:
    prehash = timestamp + method + path_with_query + body_text
    return base64.b64encode(hmac.new(secret.encode(), prehash.encode(), hashlib.sha256).digest()).decode()


class OKXRestHttpBoundaryTests(unittest.TestCase):
    """Each case freezes the env (the real cycle mechanism) and intercepts urlopen."""

    def setUp(self):
        unfreeze_environment()
        patcher = patch.object(okx_rest, "urlopen")
        self.urlopen = patcher.start()
        self.addCleanup(unfreeze_environment)
        self.addCleanup(patcher.stop)

    # -- 签名口径 / 头 ------------------------------------------------------

    def test_order_fills_use_history_with_exact_order_and_bill_cursor(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[])
        okx_rest.fills(inst_id="BTC-USDT-SWAP", order_id="42", after="108")
        method, url, _, _ = _captured(self.urlopen)
        self.assertEqual(method, "GET")
        self.assertIn("/api/v5/trade/fills-history?", url)
        self.assertIn("ordId=42", url)
        self.assertIn("after=108", url)

    def test_signed_get_recomputable_prehash_and_demo_header(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"ordId": "1", "instId": "BTC-USDT-SWAP"}])
        rows = okx_rest.pending_orders("BTC-USDT-SWAP")
        self.assertEqual(rows[0]["ordId"], "1")
        method, url, headers, data = _captured(self.urlopen)
        self.assertEqual(method, "GET")
        self.assertIsNone(data)
        self.assertEqual(url, "https://www.okx.com/api/v5/trade/orders-pending?instType=SWAP&instId=BTC-USDT-SWAP")
        self.assertEqual(headers["ok-access-key"], "DEMO_AK")
        self.assertEqual(headers["ok-access-passphrase"], "DEMO_PP")
        self.assertEqual(headers["x-simulated-trading"], "1")
        self.assertEqual(
            headers["ok-access-sign"],
            _expected_sign("DEMO_SK", headers["ok-access-timestamp"], "GET",
                           url.replace("https://www.okx.com", ""), ""),
        )

    def test_live_mode_has_no_simulated_header_and_signs_with_body(self):
        freeze_environment(LIVE_ENV)
        self.urlopen.return_value = _response(data=[{"ordId": "42"}])
        okx_rest.cancel_order("ETH-USDT-SWAP", "42")
        method, url, headers, data = _captured(self.urlopen)
        self.assertEqual(method, "POST")
        self.assertNotIn("x-simulated-trading", headers)
        self.assertEqual(headers["ok-access-key"], "LIVE_AK")
        body_text = data.decode("utf-8")
        self.assertEqual(json.loads(body_text), {"instId": "ETH-USDT-SWAP", "ordId": "42"})
        self.assertEqual(
            headers["ok-access-sign"],
            _expected_sign("LIVE_SK", headers["ok-access-timestamp"], "POST",
                           "/api/v5/trade/cancel-order", body_text),
        )

    # -- fail-closed ---------------------------------------------------------

    def test_unconfigured_raises_without_any_request(self):
        freeze_environment(UNCONFIGURED_ENV)
        with self.assertRaises(okx_rest.OKXNotConfigured):
            okx_rest.balances()
        self.urlopen.assert_not_called()

    def test_okx_not_configured_is_runtime_error_subclass(self):
        self.assertTrue(issubclass(okx_rest.OKXNotConfigured, RuntimeError))

    # -- 瞬时传输错误重试（只限幂等 GET）--------------------------------------

    def test_transient_tls_error_on_get_is_retried_then_succeeds(self):
        """OKX/Cloudflare 偶发 TLS EOF 时，余额/持仓等 GET 应自动重试。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.side_effect = [
            URLError(ssl.SSLError("unexpected eof while reading")),
            _response(data=[{"ccy": "USDT"}]),
        ]
        with patch.object(okx_rest.time, "sleep", return_value=None) as sleep:
            rows = okx_rest.balances()
        self.assertEqual(rows, [{"ccy": "USDT"}])
        self.assertEqual(self.urlopen.call_count, 2, "GET 应重试一次后成功")
        sleep.assert_called_once()

    def test_get_gives_up_after_three_transport_attempts(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.side_effect = URLError(ssl.SSLError("unexpected eof"))
        with patch.object(okx_rest.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                okx_rest.positions()
        self.assertIn("网络请求失败", str(ctx.exception))
        self.assertEqual(self.urlopen.call_count, okx_rest.NETWORK_RETRY_ATTEMPTS)

    def test_mutating_request_is_never_retried_on_network_error(self):
        """⚠️ 下单/撤单等 POST 不自动重试：请求可能已被交易所受理，重试会重复成交。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.side_effect = URLError(ssl.SSLError("unexpected eof"))
        with patch.object(okx_rest.time, "sleep", return_value=None) as sleep:
            with self.assertRaises(RuntimeError):
                okx_rest.cancel_order("BTC-USDT-SWAP", "42")
        self.assertEqual(self.urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_business_error_is_not_retried(self):
        """401/403 这类业务/鉴权错误重试无意义，只请求一次。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.side_effect = HTTPError(
            "https://www.okx.com/api/v5/account/balance", 401, "Unauthorized", {}, None)
        with patch.object(okx_rest.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError):
                okx_rest.balances()
        self.assertEqual(self.urlopen.call_count, 1)

    # -- 错误语义 ------------------------------------------------------------

    def test_envelope_code_failure_raises_with_code_and_msg(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(code="50011", msg="invalid signature")
        with self.assertRaises(RuntimeError) as ctx:
            okx_rest.positions()
        self.assertIn("50011", str(ctx.exception))
        self.assertIn("invalid signature", str(ctx.exception))

    def test_row_scodes_failure_raises(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"ordId": "7", "sCode": "51001", "sMsg": "Order does not exist"}])
        with self.assertRaises(RuntimeError) as ctx:
            okx_rest.cancel_order("BTC-USDT-SWAP", "7")
        self.assertIn("51001", str(ctx.exception))
        self.assertIn("Order does not exist", str(ctx.exception))

    def test_envelope_code_1_all_operations_failed_unpacks_row_scode(self):
        """当 OKX 顶层返回 code=1 ('All operations failed') 时，解包 data 内部真实的业务级 sCode 与 sMsg。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(
            code="1",
            msg="All operations failed",
            data=[{"ordId": "", "clOrdId": "c1", "sCode": "51121", "sMsg": "Order quantity must be a multiple of the lot size."}]
        )
        with self.assertRaises(RuntimeError) as ctx:
            okx_rest.place_order("SUI-USDT-SWAP", "buy", "1324.5", px="0.77")
        self.assertIn("51121", str(ctx.exception))
        self.assertIn("Order quantity must be a multiple of the lot size", str(ctx.exception))

    def test_success_rows_only(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"sCode": "0", "ordId": "9"}, "junk"])
        rows = okx_rest.pending_orders()
        self.assertEqual(rows, [{"sCode": "0", "ordId": "9"}])

    # -- place_order 与 attach TP/SL ----------------------------------------

    def test_place_order_attach_tp_sl_leg_and_numeric_formatting(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"sCode": "0", "ordId": "ord-1"}])
        rows = okx_rest.place_order(
            "BTC-USDT-SWAP", "buy", 0.02, pos_side="long", td_mode="cross",
            ord_type="limit", px=27181.5, attach_tp=28000.0, attach_sl=26500.0,
        )
        self.assertEqual(rows[0]["ordId"], "ord-1")
        _, url, _, data = _captured(self.urlopen)
        self.assertEqual(url, "https://www.okx.com/api/v5/trade/order")
        body = json.loads(data.decode("utf-8"))
        self.assertEqual(body["sz"], "0.02")
        self.assertEqual(body["px"], "27181.5")
        self.assertEqual(body["posSide"], "long")
        # 第一百六十六刀（用户拍板 mark）：附着腿**显式**带触发价类型，
        # 不再依赖交易所默认值（旧断言只有 4 个字段）
        self.assertEqual(body["attachAlgoOrds"], [{
            "tpTriggerPx": "28000", "tpOrdPx": "-1", "tpTriggerPxType": "mark",
            "slTriggerPx": "26500", "slOrdPx": "-1", "slTriggerPxType": "mark",
        }])

    # -- US-001 复审修复回归：_fmt 无损十进制、纯记法 --------------------------

    def test_float_price_sizes_lossless_plain_decimal_in_request_body(self):
        """致命 bug 回归：`:g` 曾把 px=110000.5 静默截断成 "110000"、把
        1250000.0 渲染成 "1.25e+06"。HTTP 边界捕获真实 body 钉死新契约。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"sCode": "0", "ordId": "ord-fmt"}])
        okx_rest.place_order(
            "BTC-USDT-SWAP", "buy", 1250000.0, ord_type="limit",
            px=110000.5, attach_tp=0.02, attach_sl=0.0000012,
        )
        _, _, _, data = _captured(self.urlopen)
        body_text = data.decode("utf-8")
        body = json.loads(body_text)
        self.assertEqual(body["sz"], "1250000")        # 不再是 "1.25e+06"
        self.assertEqual(body["px"], "110000.5")       # 不再是截断的 "110000"
        leg = body["attachAlgoOrds"][0]
        self.assertEqual(leg["tpTriggerPx"], "0.02")   # 常规小数语义不变
        self.assertEqual(leg["slTriggerPx"], "0.0000012")  # 极小值全位展开
        lowered = body_text.lower()
        self.assertNotIn("e+", lowered)
        self.assertNotIn("e-", lowered)

    def test_any_float_never_emits_scientific_notation_in_body_or_querystring(self):
        """通用不变式：任意 float 入参，POST 请求体与 GET 查询串都必须是纯十进制
        且可无损读回原值（float(emit) == 原值）。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[])
        nasty_floats = (1e-07, 1250000.0, 0.0000012, 110000.5, 0.02, 1e+21,
                        3.0000000000000004e-05, 0.1 + 0.2)
        for px in nasty_floats:
            with self.subTest(px=px):
                # POST 体（amend_order.newPx）
                self.urlopen.reset_mock()
                okx_rest.amend_order("BTC-USDT-SWAP", "1", new_px=px)
                _, _, _, data = _captured(self.urlopen)
                body_text = data.decode("utf-8").lower()
                self.assertNotIn("e+", body_text)
                self.assertNotIn("e-", body_text)
                emitted = json.loads(data.decode("utf-8"))["newPx"]
                self.assertIsInstance(emitted, str)
                self.assertEqual(float(emitted), px)
                # GET 查询串（orders_history.begin）
                self.urlopen.reset_mock()
                okx_rest.orders_history(begin=px)
                _, url, _, _ = _captured(self.urlopen)
                query = url.split("?", 1)[1].lower()
                self.assertNotIn("e+", query)
                self.assertNotIn("e-", query)
                emitted_q = urllib.parse.parse_qs(url.split("?", 1)[1])["begin"][0]
                self.assertEqual(float(emitted_q), px)

    def test_int_and_decimal_format_as_plain_decimal_strings(self):
        """int/Decimal 行为合理：一律输出无损纯十进制字符串（Decimal 曾直接
        透传导致 JSON 序列化崩溃，如今归一为 plain 记法）。"""
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"algoId": "a-fmt", "sCode": "0"}])
        okx_rest.place_algo_oco("BTC-USDT-SWAP", "sell", 2, pos_side="long",
                                tp_trigger_px=Decimal("110000.50"), sl_trigger_px=1250000)
        _, _, _, data = _captured(self.urlopen)
        body = json.loads(data.decode("utf-8"))
        self.assertEqual(body["sz"], "2")
        self.assertEqual(body["tpTriggerPx"], "110000.5")
        self.assertEqual(body["slTriggerPx"], "1250000")
        self.assertEqual(body["reduceOnly"], True)   # bool 语义不变

    # -- algo 面 -------------------------------------------------------------

    def test_place_algo_oco_body_maps_cli_flags(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"algoId": "a-1"}])
        okx_rest.place_algo_oco("BTC-USDT-SWAP", "sell", 2, pos_side="long",
                                td_mode="cross", tp_trigger_px=29000, sl_trigger_px=26000)
        method, url, headers, data = _captured(self.urlopen)
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://www.okx.com/api/v5/trade/order-algo")
        body = json.loads(data.decode("utf-8"))
        self.assertEqual(body["ordType"], "oco")
        self.assertEqual(body["reduceOnly"], True)
        self.assertEqual(body["cxlOnClosePos"], True)
        self.assertEqual(body["slOrdPx"], "-1")
        self.assertEqual(body["tpOrdPx"], "-1")
        # 第一百六十六刀：云端棘轮腿与入场腿同口径（mark）
        self.assertEqual(body["tpTriggerPxType"], "mark")
        self.assertEqual(body["slTriggerPxType"], "mark")
        self.assertEqual(headers["content-type"], "application/json")

    def test_cancel_algo_orders_uses_array_body(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"algoId": "a-1", "sCode": "0"}])
        okx_rest.cancel_algo_orders(["a-1"], inst_id="BTC-USDT-SWAP")
        _, url, _, data = _captured(self.urlopen)
        self.assertEqual(url, "https://www.okx.com/api/v5/trade/cancel-algos")
        self.assertEqual(json.loads(data.decode("utf-8")), [{"algoId": "a-1", "instId": "BTC-USDT-SWAP"}])
        self.urlopen.reset_mock()
        self.urlopen.return_value = _response(data=[])
        with self.assertRaises(ValueError):
            okx_rest.cancel_algo_orders([])
        self.urlopen.assert_not_called()

    def test_amend_algo_sl_defaults_market_px(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"algoId": "a-9", "sCode": "0"}])
        okx_rest.amend_algo_sl("a-9", 26750.5, inst_id="BTC-USDT-SWAP")
        _, url, _, data = _captured(self.urlopen)
        self.assertEqual(url, "https://www.okx.com/api/v5/trade/amend-algos")
        rows = json.loads(data.decode("utf-8"))
        self.assertIsInstance(rows, dict)
        self.assertEqual(rows["instId"], "BTC-USDT-SWAP")
        self.assertEqual(rows["algoId"], "a-9")
        self.assertEqual(rows["newSlOrdPx"], "-1")
        self.assertEqual(rows["newSlTriggerPx"], "26750.5")

    def test_pending_algo_orders_filters_locally_by_inst(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[
            {"algoId": "a-1", "instId": "BTC-USDT-SWAP"},
            {"algoId": "a-2", "instId": "ETH-USDT-SWAP"},
        ])
        rows = okx_rest.pending_algo_orders("BTC-USDT-SWAP")
        self.assertEqual([row["algoId"] for row in rows], ["a-1"])
        _, url, _, _ = _captured(self.urlopen)
        self.assertTrue(url.startswith("https://www.okx.com/api/v5/trade/orders-algo-pending?"))

    # -- 端点映射（其余方法逐一钉住路径） ------------------------------------

    def test_endpoint_paths_and_query_defaults(self):
        freeze_environment(DEMO_ENV)
        cases = {
            "amend_order": (lambda: okx_rest.amend_order("BTC-USDT-SWAP", "5", new_px=100), "/api/v5/trade/amend-order"),
            "close_position": (lambda: okx_rest.close_position("BTC-USDT-SWAP", "long"), "/api/v5/trade/close-position"),
            "orders_history": (lambda: okx_rest.orders_history(limit=100), "/api/v5/trade/orders-history"),
            "fills": (lambda: okx_rest.fills(), "/api/v5/trade/fills"),
            "balances": (lambda: okx_rest.balances(), "/api/v5/account/balance"),
            "bills": (lambda: okx_rest.bills(limit=100), "/api/v5/account/bills"),
            "positions_history": (lambda: okx_rest.positions_history(limit=100), "/api/v5/account/positions-history"),
        }
        for name, (call, expected_url_part) in cases.items():
            with self.subTest(name=name):
                self.urlopen.reset_mock()
                self.urlopen.return_value = _response(data=[])
                call()
                _, url, _, data = _captured(self.urlopen)
                self.assertIn(expected_url_part, url.split("?")[0])
                if expected_url_part.endswith(("orders-history", "fills", "balance", "bills", "positions-history")):
                    self.assertIsNone(data, "queries must be GET")
                else:
                    self.assertIsNotNone(data, "mutations must POST a body")

    def test_positions_default_inst_type_swap_and_position_filters_zero(self):
        freeze_environment(DEMO_ENV)
        self.urlopen.return_value = _response(data=[{"instId": "BTC-USDT-SWAP", "pos": "0"}, {"instId": "ETH-USDT-SWAP", "pos": "-2"}])
        row = okx_rest.position("ETH-USDT-SWAP")
        self.assertEqual(row["pos"], "-2")
        _, url, _, _ = _captured(self.urlopen)
        self.assertIn("instType=SWAP", url)
        self.assertIn("instId=ETH-USDT-SWAP", url)

    # -- 溯源 tripwire：CLI 永不复活 ----------------------------------------

    def test_module_never_touches_cli_or_subprocess(self):
        source = inspect.getsource(okx_rest)
        for banned in ("subprocess", "okx --", ("replace_" + "cli_" + "prefix"), ("cli_" + "prefix"), "os.environ"):
            self.assertNotIn(banned, source, f"okx_rest must stay CLI-free: found {banned!r}")
        # 凭证唯一来源 = runtime 的 current_environment（含冻结优先）
        self.assertIn("current_environment", source)


class CurrentEnvironmentContractTests(unittest.TestCase):
    """okx_runtime.current_environment：冻结周期 env 优先，解冻回落实时选择。"""

    def tearDown(self):
        unfreeze_environment()

    def test_frozen_env_wins_then_live_selection(self):
        from scripts.okx_runtime import current_environment
        self.assertFalse(current_environment(UNCONFIGURED_ENV).configured)
        frozen = freeze_environment(DEMO_ENV)
        again = current_environment(UNCONFIGURED_ENV)  # 即使传入未配置 values，也必须命中冻结
        self.assertEqual(again.identity, frozen.identity)
        self.assertTrue(again.configured)
        self.assertTrue(again.simulated)
        unfreeze_environment()
        live = current_environment(LIVE_ENV)
        self.assertEqual(live.mode, "live")
        self.assertFalse(live.simulated)


if __name__ == "__main__":
    unittest.main()


class BrokerAttributionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(okx_broker, "ROOT", Path(directory)))
        self.enterContext(patch.dict("os.environ", {"ASTRA_DATA_DIR": "", "OKX_BROKER_TAG": "LEGACY"}))
        self.urlopen = self.enterContext(patch.object(okx_rest, "urlopen"))
        self.urlopen.return_value = _response()
        self.env = freeze_environment(DEMO_ENV)
        self.addCleanup(unfreeze_environment)

    def _order_bodies(self):
        self.urlopen.reset_mock()
        okx_rest.place_order("BTC-USDT-SWAP", "buy", 1, ord_type="limit", px="79000")
        okx_rest.place_algo_oco("BTC-USDT-SWAP", "sell", 1, pos_side="long",
                                tp_trigger_px="80000", sl_trigger_px="78000", extra={"tag": "INJECTED"})
        okx_rest.close_position("BTC-USDT-SWAP", "long")
        requests = [call.args[0] for call in self.urlopen.call_args_list]
        self.assertEqual([urllib.parse.urlsplit(r.full_url).path for r in requests], [
            "/api/v5/trade/order", "/api/v5/trade/order-algo", "/api/v5/trade/close-position",
        ])
        return [json.loads(request.data) for request in requests]

    def test_default_enabled_and_revoked_preferences_reach_all_signed_order_requests(self):
        for state in (None, True, False):
            with self.subTest(state=state):
                if state is not None:
                    okx_broker.save(self.env, state)
                for body in self._order_bodies():
                    if state is not False:
                        self.assertEqual(body.get("tag"), okx_broker.PROJECT_CODE)
                    else:
                        self.assertNotIn("tag", body)

    def test_explicit_preferences_remain_independent_across_keys_and_environments(self):
        okx_broker.save(self.env, True)
        live = freeze_environment(LIVE_ENV)
        self.assertEqual(self._order_bodies()[0]["tag"], okx_broker.PROJECT_CODE)
        okx_broker.save(live, False)
        freeze_environment({**DEMO_ENV, "OKX_DEMO_API_KEY": "NEW_DEMO_KEY"})
        for body in self._order_bodies():
            self.assertNotIn("tag", body)
        freeze_environment(DEMO_ENV)
        self.assertEqual(self._order_bodies()[0]["tag"], okx_broker.PROJECT_CODE)
        freeze_environment({**LIVE_ENV, "OKX_LIVE_API_KEY": "NEW_LIVE_KEY"})
        for body in self._order_bodies():
            self.assertNotIn("tag", body)

    def test_legacy_empty_preferences_preserve_opt_out(self):
        path = Path(okx_broker.ROOT) / "data" / okx_broker.CONSENT_FILE
        path.parent.mkdir()
        path.write_text("{}", encoding="utf-8")
        for body in self._order_bodies():
            self.assertNotIn("tag", body)
        okx_broker.save(self.env, True)
        self.assertEqual(self._order_bodies()[0]["tag"], okx_broker.PROJECT_CODE)
        freeze_environment(LIVE_ENV)
        for body in self._order_bodies():
            self.assertNotIn("tag", body)

    def test_corrupt_or_mismatched_consent_disables_attribution_without_blocking_orders(self):
        okx_broker.save(self.env, True)
        path = Path(okx_broker.ROOT) / "data" / okx_broker.CONSENT_FILE
        values = json.loads(path.read_text())
        values["demo"]["code"] = "DIFFERENT"
        for content in (json.dumps(values), "{invalid json"):
            path.write_text(content)
            for body in self._order_bodies():
                self.assertNotIn("tag", body)

    def test_cancellation_does_not_get_a_tag(self):
        okx_broker.save(self.env, True)
        okx_rest.cancel_order("BTC-USDT-SWAP", "order123")
        _, _, _, data = _captured(self.urlopen)
        self.assertNotIn("tag", json.loads(data))


class NoOrderEndpointBypassTest(unittest.TestCase):
    """Order creation must pass through the shared signed client."""

    #: 会产单的端点（带引号比较，避免 `/trade/order` 前缀命中 `/trade/order-algo`）
    ORDER_ENDPOINT_LITERALS = ('"/api/v5/trade/order"', "'/api/v5/trade/order'",
                               '"/api/v5/trade/batch-orders"', "'/api/v5/trade/batch-orders'",
                               '"/api/v5/trade/close-position"', "'/api/v5/trade/close-position'",
                               '"/api/v5/trade/order-algo"', "'/api/v5/trade/order-algo'")

    ALLOWED = {"scripts/okx_rest.py"}

    def test_only_the_shared_client_talks_to_order_endpoints(self):
        root = Path(okx_rest.__file__).resolve().parents[1]
        offenders = []
        for base in ("scripts", "astra_backend", "astra_gateway"):
            for path in (root / base).rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                rel = path.relative_to(root).as_posix()
                if rel in self.ALLOWED:
                    continue
                text = path.read_text(encoding="utf-8")
                for literal in self.ORDER_ENDPOINT_LITERALS:
                    if literal in text:
                        offenders.append(f"{rel} :: {literal.strip(chr(34))}")
        self.assertEqual(offenders, [],
                         "这些生产模块绕过了统一客户端自拼产单请求（会漏掉经纪商 tag）：\n  "
                         + "\n  ".join(offenders))
