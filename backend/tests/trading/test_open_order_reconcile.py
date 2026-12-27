# -*- coding: utf-8 -*-
"""US-006 行为级回归：重启接管存量挂单——周期级挂单对账。

封闭三律：
律① 一切交易所调用停在 HTTP 边界——patch `scripts.okx_rest.urlopen`
    （import 时绑定别名，patch 位置即生效位置），零真实网络、零真实凭证、零真实下单。
律② 凭证注入用真实 freeze_environment(假键)，测试受控环境对象。
律③ 不触碰 astra_backend/**、frontend/**、okx_runtime.py、registry、data/**、.env；
    本地意图文件路径 patch 到 tempfile，绝不写真实 data/**。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import scripts.ai_factor_trader as trader
import scripts.okx_rest as okx_rest
from astra_backend.trace_store import TraceStore
from scripts.okx_runtime import current_environment, freeze_environment, unfreeze_environment

DEMO_ENV = {
    "ASTRA_OKX_ENV": "demo",
    "OKX_DEMO_API_KEY": "DEMO_AK", "OKX_DEMO_SECRET_KEY": "DEMO_SK", "OKX_DEMO_PASSPHRASE": "DEMO_PP",
}


def _response(code="0", msg="", data=None):
    body = json.dumps({"code": code, "msg": msg, "data": data if data is not None else []}).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _req_method_path(request):
    url = request.full_url
    return request.get_method(), url.split("okx.com", 1)[1]


class _Router:
    """按 (method, path 前缀) 分发的假 urlopen，记录全部请求。"""

    def __init__(self, handlers):
        self.handlers = handlers  # {(method, path_prefix): data | Exception}
        self.calls = []

    def __call__(self, request, *args, **kwargs):
        method, path = _req_method_path(request)
        self.calls.append((method, path))
        for (m, prefix), outcome in self.handlers.items():
            if m == method and path.startswith(prefix):
                if isinstance(outcome, Exception):
                    raise outcome
                return _response(data=outcome)
        return _response(code="50011", msg="unexpected route")


PENDING_PATH = "/api/v5/trade/orders-pending"
CANCEL_PATH = "/api/v5/trade/cancel-order"


class _EnvFreezeMixin:
    def setUp(self):
        freeze_environment(dict(DEMO_ENV))
        self.addCleanup(unfreeze_environment)
        tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp.close()
        # ⚠️ 第一百三十四刀：`NamedTemporaryFile` 关掉后是**0 字节**文件，而
        # `json.load` 对 0 字节抛 JSONDecodeError ⇒ 门面 loader 现在会把"读不出来"
        # 判为 fail-closed（不撤单 + 禁本周期新开仓）。本夹具的语义是"暂无意图"，
        # 故显式写入合法空列表 `[]`（0 字节另有专测，见 UnreadableIntentsFailClosedTest）。
        with open(tmp.name, "w", encoding="utf-8") as f:
            json.dump([], f)
        self.intent_file = tmp.name
        self._patcher = patch.object(trader, "OPEN_INTENT_FILE", self.intent_file)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        tmp_t = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp_t.close()
        with open(tmp_t.name, "w", encoding="utf-8") as f:
            json.dump({}, f)
        self._tracker_patcher = patch.object(trader, "POSITION_TRACKER_FILE", tmp_t.name)
        self._tracker_patcher.start()
        self.addCleanup(self._tracker_patcher.stop)

    def _write_intents(self, intents):
        with open(self.intent_file, "w", encoding="utf-8") as f:
            json.dump(intents, f)


class ReconcileOpenOrdersTests(_EnvFreezeMixin, unittest.TestCase):
    """reconcile_pending_orders：接管 / 撤销 + reason 溯源 / fail-closed。"""

    def _run(self, handlers, trackers=None, now_ms=None):
        handlers = {("POST", CANCEL_PATH): [{"sCode": "0"}], **handlers}
        router = _Router(handlers)
        buf = io.StringIO()
        with patch.object(okx_rest, "urlopen", router), redirect_stdout(buf):
            ok, kept = trader.reconcile_pending_orders(trackers=trackers, now_ms=now_ms)
        return ok, kept, buf.getvalue(), router

    def test_1_intent_match_keeps_order_with_zero_cancel(self):
        """意图归属：同合约同方向未过期 → 接管保留，零撤单调用。"""
        self._write_intents([{"instId": "BTC-USDT-SWAP", "side": "buy", "ts": 1000}])
        pending = [{"instId": "BTC-USDT-SWAP", "ordId": "o1", "side": "buy", "state": "live"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending}, now_ms=2000)
        self.assertTrue(ok)
        self.assertEqual(kept, {"o1"})
        self.assertIn("接管挂单 instId=BTC-USDT-SWAP ordId=o1", out)
        self.assertTrue(all(m == "GET" for m, _ in router.calls), "意图归属不得触发撤单")

    def test_2_orphan_cancelled_with_structured_reason_log(self):
        """孤儿单：无本地意图 → 撤销 + 结构化 reason 溯源日志。"""
        pending = [{"instId": "LINK-USDT-SWAP", "ordId": "o9", "side": "sell", "state": "live"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending})
        self.assertTrue(ok)
        self.assertEqual(kept, set())
        self.assertIn("[挂单对账] 撤销孤儿单 instId=LINK-USDT-SWAP ordId=o9 side=sell 原因=无对应意图", out)
        self.assertIn(("POST", CANCEL_PATH), router.calls)

    def test_3_read_failure_is_fail_closed_not_clearall(self):
        """读取失败（网络/签名）→ ok=False fail-closed 禁新下单，且不清库（零撤单）。"""
        router = _Router({("GET", PENDING_PATH): OSError("network down")})
        buf = io.StringIO()
        with patch.object(okx_rest, "urlopen", router), redirect_stdout(buf):
            ok, kept = trader.reconcile_pending_orders(trackers={})
        self.assertFalse(ok, "对账读取失败必须 fail-closed")
        self.assertEqual(kept, set())
        self.assertIn("fail-closed", buf.getvalue())
        self.assertIn("warn", buf.getvalue())
        self.assertEqual([(m, p.split("?")[0]) for m, p in router.calls], [("GET", PENDING_PATH)], "读取失败不得清库撤单")

    def test_4_empty_pending_is_normal_cycle(self):
        """空挂单：正常放行（ok=True），零撤单调用。"""
        ok, kept, out, router = self._run({("GET", PENDING_PATH): []})
        self.assertTrue(ok)
        self.assertEqual(kept, set())
        self.assertTrue(all(m == "GET" for m, _ in router.calls))

    def test_5_tracker_attribution_keeps_order(self):
        """追踪器归属：持仓追踪器同合约同方向 → 接管保留（无需意图文件）。"""
        trackers = {"ETH-USDT-SWAP_short": {"instId": "ETH-USDT-SWAP", "posSide": "short"}}
        pending = [{"instId": "ETH-USDT-SWAP", "ordId": "o7", "side": "sell", "state": "partially_filled"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending}, trackers=trackers)
        self.assertTrue(ok)
        self.assertEqual(kept, {"o7"})
        self.assertIn("接管挂单 instId=ETH-USDT-SWAP ordId=o7 side=sell 原因=追踪器归属", out)
        self.assertTrue(all(m == "GET" for m, _ in router.calls))

    def test_6_stale_intent_order_cancelled_as_expired(self):
        """意图失效：意图存在但超过 TTL → 撤旧，原因=周期意图已失效。"""
        self._write_intents([{"instId": "ADA-USDT-SWAP", "side": "buy", "ts": 0}])
        pending = [{"instId": "ADA-USDT-SWAP", "ordId": "o5", "side": "buy", "state": "live"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending}, now_ms=trader.OPEN_INTENT_TTL_MS + 10)
        self.assertTrue(ok)
        self.assertEqual(kept, set())
        self.assertIn("[挂单对账] 撤销孤儿单 instId=ADA-USDT-SWAP ordId=o5 side=buy 原因=周期意图已失效", out)
        self.assertIn(("POST", CANCEL_PATH), router.calls)

    def test_7_side_mismatch_cancelled_with_reason(self):
        """方向不一致：意图存在但方向相反 → 撤销，原因=方向不一致。"""
        self._write_intents([{"instId": "BTC-USDT-SWAP", "side": "buy", "ts": 1000}])
        pending = [{"instId": "BTC-USDT-SWAP", "ordId": "o3", "side": "sell", "state": "live"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending}, now_ms=2000)
        self.assertTrue(ok)
        self.assertIn("原因=方向不一致", out)
        self.assertIn(("POST", CANCEL_PATH), router.calls)

    def test_8_cancel_failure_is_fail_closed(self):
        """撤销孤儿单自身失败（网络/签名）→ ok=False fail-closed。"""
        pending = [{"instId": "LINK-USDT-SWAP", "ordId": "o2", "side": "sell", "state": "live"}]
        router = _Router({("GET", PENDING_PATH): pending, ("POST", CANCEL_PATH): OSError("sign error")})
        buf = io.StringIO()
        with patch.object(okx_rest, "urlopen", router), redirect_stdout(buf):
            ok, kept = trader.reconcile_pending_orders(trackers={})
        self.assertFalse(ok)
        self.assertIn("fail-closed", buf.getvalue())

    def test_9_record_intent_then_reconcile_roundtrip(self):
        """闭环：record_open_intent 落盘 → 重启后 reconcile 依意图接管。"""
        trader.record_open_intent("BTC-USDT-SWAP", "buy", ts_ms=5000)
        pending = [{"instId": "BTC-USDT-SWAP", "ordId": "o11", "side": "buy", "state": "live"}]
        ok, kept, out, router = self._run({("GET", PENDING_PATH): pending}, now_ms=6000)
        self.assertTrue(ok)
        self.assertEqual(kept, {"o11"})
        self.assertIn("原因=意图归属", out)
        # 落盘格式可回读
        with open(self.intent_file, "r", encoding="utf-8") as f:
            rows = json.load(f)
        self.assertEqual(rows[0]["instId"], "BTC-USDT-SWAP")

    def test_10_pending_read_hits_orders_pending_endpoint_signed(self):
        """对账读取必须走 GET /api/v5/trade/orders-pending 直签通道。"""
        ok, _, _, router = self._run({("GET", PENDING_PATH): []})
        self.assertTrue(ok)
        self.assertEqual(router.calls[0][0], "GET")
        self.assertTrue(router.calls[0][1].split("?")[0].endswith(PENDING_PATH))
        self.assertIn("instType=SWAP", router.calls[0][1])


    def test_unreadable_trace_or_account_never_cancels(self):
        order = {"instId": "BTC-USDT-SWAP", "side": "buy", "ordId": "101"}
        for target in ("astra_backend.trace_store.get_trace_store", "scripts.okx_runtime.current_environment"):
            with self.subTest(target=target), patch(target, side_effect=OSError("unavailable")), \
                    patch.object(okx_rest, "cancel_order") as cancel:
                self.assertEqual(trader.reconcile_pending_orders(trackers={}, pending=[order]), (False, set()))
                cancel.assert_not_called()

    def test_trace_conflict_or_write_failure_defers_all_cancellations_until_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "trace.db"
            store = TraceStore(db)
            scope = dict(account_key=current_environment().identity, venue="okx", environment="demo")
            store.upsert_order_intent(
                **scope, client_order_id="cid", intent_id="intent", cycle_id="cycle",
                inst_id="BTC-USDT-SWAP", side="buy", order_type="limit", state="ambiguous",
                venue_order_id="101", requested_sz=4,
            )
            orphan = {"instId": "ETH-USDT-SWAP", "side": "buy", "ordId": "orphan"}
            partial = {"instId": "BTC-USDT-SWAP", "side": "buy", "ordId": "101", "clOrdId": "cid",
                       "state": "partially_filled", "accFillSz": "2", "avgPx": "101"}
            with patch("astra_backend.trace_store.get_trace_store", return_value=store), \
                    patch.object(okx_rest, "cancel_order") as cancel:
                ok, _ = trader.reconcile_pending_orders(trackers={}, pending=[orphan, {**partial, "ordId": "999"}])
                self.assertFalse(ok)
                with patch.object(store, "apply_order_execution", side_effect=OSError("disk full")):
                    ok, _ = trader.reconcile_pending_orders(trackers={}, pending=[orphan, partial])
                    self.assertFalse(ok)
                with patch.object(store, "apply_order_execution", return_value=False), \
                        patch.object(okx_rest, "orders_history", return_value=[]), \
                        patch.object(okx_rest, "order_details", return_value=None):
                    ok, _ = trader.reconcile_pending_orders(trackers={}, pending=[orphan])
                    self.assertFalse(ok)
                cancel.assert_not_called()
            restarted = TraceStore(db)
            with patch("astra_backend.trace_store.get_trace_store", return_value=restarted), \
                    patch.object(okx_rest, "cancel_order") as cancel:
                self.assertEqual(trader.reconcile_pending_orders(trackers={}, pending=[orphan, partial]),
                                 (True, {"101"}))
                cancel.assert_called_once_with("ETH-USDT-SWAP", "orphan")
            row, = restarted.find_order_executions(**scope, client_order_ids=["cid"])
            self.assertEqual((row["state"], row["filled_sz"]), ("partially_filled", 2))

    def test_exact_lookup_rescues_pending_order_without_client_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(Path(tmp) / "trace.db")
            scope = dict(account_key=current_environment().identity, venue="okx", environment="demo")
            store.upsert_order_intent(
                **scope, client_order_id="cid", intent_id="intent", cycle_id="cycle",
                inst_id="BTC-USDT-SWAP", side="buy", order_type="limit", state="ambiguous",
            )
            pending = {"instId": "BTC-USDT-SWAP", "side": "buy", "ordId": "301", "state": "live"}
            with patch("astra_backend.trace_store.get_trace_store", return_value=store):
                ok, kept, _, router = self._run({
                    ("GET", PENDING_PATH): [pending],
                    ("GET", "/api/v5/trade/orders-history"): [],
                    ("GET", "/api/v5/trade/order?instId=BTC-USDT-SWAP&clOrdId=cid"): [{**pending, "clOrdId": "cid"}],
                })
            self.assertTrue(ok)
            self.assertEqual(kept, {"301"})
            self.assertTrue(all(method == "GET" for method, _ in router.calls))
            row, = store.find_order_executions(**scope, client_order_ids=["cid"])
            self.assertEqual((row["venue_order_id"], row["state"]), ("301", "live"))

    def test_submitted_close_recovers_once_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "trace.db"
            scope = dict(account_key=current_environment().identity, venue="okx", environment="demo")
            TraceStore(db).upsert_order_intent(
                **scope, client_order_id="close1", intent_id="close", cycle_id="cycle",
                inst_id="BTC-USDT-SWAP", side="sell", order_type="market_close", intent_kind="close",
                state="submitted", requested_sz=3,
            )
            restarted = TraceStore(db)
            filled = {"instId": "BTC-USDT-SWAP", "ordId": "501", "clOrdId": "close1",
                      "side": "sell", "state": "filled", "accFillSz": "3", "avgPx": "101"}
            with patch("astra_backend.trace_store.get_trace_store", return_value=restarted):
                ok, _, _, router = self._run({
                    ("GET", PENDING_PATH): [],
                    ("GET", "/api/v5/trade/orders-history"): [],
                    ("GET", "/api/v5/trade/order?instId=BTC-USDT-SWAP&clOrdId=close1"): [filled],
                })
                self.assertTrue(ok)
                self.assertTrue(all(method == "GET" for method, _ in router.calls))
                ok, _, _, second = self._run({("GET", PENDING_PATH): []})
                self.assertTrue(ok)
                self.assertEqual(len(second.calls), 1)
            row, = restarted.find_order_executions(**scope, client_order_ids=["close1"])
            self.assertEqual((row["state"], row["venue_order_id"], row["filled_sz"]), ("filled", "501", 3))

    def test_late_cleanup_preserves_pending_slots_when_reconciliation_failed(self):
        from scripts.trader.cycle_orchestrator import cancel_pending_limits_stage

        cancel = MagicMock()
        load = MagicMock(side_effect=OSError("unreadable"))
        for blocked in (True, False):
            result = cancel_pending_limits_stage(
                entries_blocked=blocked, pending_inst_ids={"BTC-USDT-SWAP"}, all_factors=[{}],
                executed_actions=[], reserved_slot_count=2, reserved_long_count=1, reserved_short_count=1,
                okx_rest=okx_rest, account=current_environment().identity, load_intents_fn=load,
                cancel_fn=cancel, order_pos_side_fn=MagicMock(),
            )
            self.assertEqual(result, ([], {"BTC-USDT-SWAP"}, 2, 1, 1))
        load.assert_called_once()
        cancel.assert_not_called()

    def test_missing_orders_use_exchange_evidence_and_keep_partial_fill_after_cancel(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TraceStore(Path(tmp) / "trace.db")
            inst_id = "BTC-USDT-SWAP"
            now_ms = int(time.time() * 1000)
            account = current_environment().identity
            for cid, oid, state, owner in (
                ("cid-partial", "101", "live", account),
                ("cid-fill", "102", "accepted", account),
                ("cid-unknown", "103", "ambiguous", account),
                ("cid-other", "104", "live", "different-account"),
                ("cid-direct", None, "ambiguous", account),
            ):
                store.upsert_order_intent(
                    client_order_id=cid, intent_id=cid, cycle_id="cycle", account_key=owner,
                    venue="okx", environment="demo", inst_id=inst_id, side="buy", order_type="limit",
                    state=state, venue_order_id=oid, planned_px=100, requested_sz=4,
                )
            pending = {"instId": inst_id, "side": "buy", "ordId": "101",
                       "state": "partially_filled", "accFillSz": "2", "avgPx": "101"}
            with patch("astra_backend.trace_store.get_trace_store", return_value=store):
                ok, kept, _, _ = self._run(
                    {("GET", PENDING_PATH): [pending],
                     ("GET", "/api/v5/trade/orders-history"): [],
                     ("GET", "/api/v5/trade/order"): []},
                    trackers={f"{inst_id}_long": {}}, now_ms=now_ms + 1000,
                )
                self.assertTrue(ok)
                self.assertEqual(kept, {"101"})
                partial = store.find_order_executions(
                    account_key=account, venue="okx", environment="demo", order_ids={"101"},
                )[0]
                self.assertEqual((partial["state"], partial["filled_sz"], partial["fill_px"]),
                                 ("partially_filled", 2, 101))
                complete = {**pending, "ordId": "102", "state": "filled", "accFillSz": "4",
                            "avgPx": "99", "feeCcy": "USDT", "fee": "-0.5"}
                direct = {**complete, "ordId": "105", "clOrdId": "cid-direct"}
                ok, kept, _, router = self._run(
                    {("GET", PENDING_PATH): [],
                     ("GET", "/api/v5/trade/orders-history"): [{**pending, "state": "canceled", "accFillSz": "0"}, complete],
                     ("GET", f"/api/v5/trade/order?instId={inst_id}&clOrdId=cid-direct"): [direct],
                     ("GET", "/api/v5/trade/order"): []},
                    now_ms=now_ms + 2000,
                )
                self.assertTrue(ok)
                self.assertEqual(kept, set())
                self.assertEqual(sum(path.startswith("/api/v5/trade/orders-history") for _, path in router.calls), 1)
                self.assertFalse(any("104" in path for _, path in router.calls))

            rows = store.find_order_executions(
                account_key=account, venue="okx", environment="demo", order_ids={"101", "102", "103", "104", "105"},
            )
            result = {(row["inst_id"], row["venue_order_id"]): row for row in rows}
            canceled = result[(inst_id, "101")]
            self.assertEqual((canceled["state"], canceled["filled_sz"], canceled["fill_px"]), ("canceled", 2, 101))
            filled = result[(inst_id, "102")]
            self.assertEqual((filled["state"], filled["filled_sz"], filled["fee_usdt"]), ("filled", 4, -0.5))
            self.assertAlmostEqual(filled["slippage_bps"], -100)
            self.assertEqual(result[(inst_id, "103")]["state"], "unresolved")
            self.assertNotIn((inst_id, "104"), result)
            self.assertEqual(result[(inst_id, "105")]["state"], "filled")
            self.assertFalse(store.apply_order_execution("cid-partial", state="live", filled_sz=0))


class SubmitListingGateTests(_EnvFreezeMixin, unittest.TestCase):
    """US-007 接线：下单前环境维合约存在性对账（拒单 / fail-open）。"""

    def setUp(self):
        super().setUp()
        from astra_backend.exchanges import listing
        listing._CACHE.clear()  # 隔离 TTL 缓存：每组用例独立的目录态
        # 2026-09-28 三所平权：`submit` 分发前会对直签所跑共用入场闸门（池/敞口/模式）。
        # 闸门取适配器算 max_open 与模式 ⇒ 换零网络替身，免得用例被真实触网带跑。
        from tests.venue_gate_stub import direct_venue_gate_adapter
        _gate = direct_venue_gate_adapter()
        _gate.__enter__()
        self.addCleanup(lambda: _gate.__exit__(None, None, None))

    def _okx_router(self, ok_order=True):
        handlers = {
            ("GET", "/api/v5/market/ticker"): [{"instId": "SUI-USDT-SWAP", "last": "1.0"}],
            ("POST", "/api/v5/trade/order"): [{
                "sCode": "0", "sMsg": "", "ordId": "9007199254740999",
                "clOrdId": "", "tag": "CLI", "ts": "1789000000000"}],
            ("POST", "/api/v5/trade/orders-algo-pending"): [{
                "sCode": "0", "sMsg": "", "algoId": "42",
                "algoClOrdId": "", "ts": "1789000000000"}],
        }
        if not ok_order:
            handlers[("POST", "/api/v5/trade/order")] = [{
                "sCode": "1", "sMsg": "mock reject", "ordId": "", "clOrdId": "", "tag": "", "ts": "0"}]
        return _Router(handlers)

    def test_11_listing_gate_rejects_delisted_contract(self):
        """已下架合约（SUI 案）→ 拒单 + reason 透传，且零下单请求出网。"""
        listing_router = _Router({
            ("GET", "/api/v5/public/instruments"): [
                {"instId": "BTC-USDT-SWAP", "state": "live"}],  # 目录里没有 SUI
        })
        okx = self._okx_router()
        buf = io.StringIO()
        with patch.object(okx_rest, "urlopen", okx),              patch("astra_backend.exchanges.listing.urlopen", listing_router),              patch.object(trader, "fetch_ticker", return_value=None),              redirect_stdout(buf):
            ok, reason = trader.submit_protected_limit_order(
                "SUI-USDT-SWAP", "sell", "short", 1.0, 1.0, 0.9, 1.1)
        self.assertFalse(ok)
        self.assertIn("合约对账拒绝", reason)
        self.assertIn("沙盒未上市", buf.getvalue())  # demo 环境措辞（SUI 案：目录无此合约）
        posts = [p for m, p in okx.calls if m == "POST"]
        self.assertEqual(posts, [])  # 零下单请求

    def test_12_listing_gate_fail_open_still_places_order(self):
        """目录拉取失败 → fail-open 放行，正常下单流程不受阻塞。"""
        listing_router = _Router({
            ("GET", "/api/v5/public/instruments"): OSError("network down"),
        })
        okx = self._okx_router()
        buf = io.StringIO()
        # 本用例验的是**合约目录** fail-open，与下单模式无关 ⇒ 钉死限价模式。
        # 它在下面刻意把 `fetch_ticker` 打成 None（现价不可用），而市价单
        # 必须按现价锚定保护价、读不到就 fail-closed 拒单 —— 那是设计如此，
        # 不该被这个"目录闸"用例当成回归（2026-09 实测：不钉档位即红）。
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}), \
             patch.object(okx_rest, "urlopen", okx), \
             patch("astra_backend.exchanges.listing.urlopen", listing_router), \
             patch.object(trader, "fetch_ticker", return_value=None), \
             redirect_stdout(buf), \
             self.assertWarns(UserWarning):  # listing 模块 fail-open 时发 warn
            ok, reason = trader.submit_protected_limit_order(
                "SUI-USDT-SWAP", "buy", "long", 1.0, 100.0, 107.0, 97.0)
        self.assertTrue(ok, f"reason={reason}")
        self.assertTrue(any(m == "POST" and "/api/v5/trade/order" in p for m, p in okx.calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
