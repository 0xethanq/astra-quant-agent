"""下单提交（`submit_protected_limit_order`）的三道"拒单"与多所路由（第二百二十七刀）。

这个函数是**钱离开账户前的最后一道程序**。本刀钉住它拒单的每一条理由，以及多所路由的成败：

- **选所路由 / 预算预留失败** ⇒ 本轮不下单（并带上理由）；不带 `venue_ctx` 只 warn（非 AI 通路）；
- **核心安全复验**（几何/R:R）不过 ⇒ 拒单 + **释放预留**（预留不释放会白占额度）；
- **价格锚定**三连拒：BUY 限价**穿价**高于现价超阈值（会即时成交于意外价、SL 锚点失真 ⇒
  开-秒平循环放血）、SELL 反向穿价、与现价距离**荒谬**（>50%）⇒ 判定幻觉报价；取价失败不阻断；
- **多所路由**（gate/binance）：通过统一原生执行路由；路由器说失败 ⇒ 释放预留并如实回报；
  异常 ⇒ 释放预留并回报异常；
- OKX 直下：**发单前尽量对齐杠杆档位**（失败仅 warn —— 保护腿/张数/几何已定，杠杆只影响保证金效率）；
  交易所返回**无可核验订单号** ⇒ 拒单并释放预留。
"""

import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.trader.order_submit import submit_protected_limit_order
from tests.venue_gate_stub import direct_venue_gate_adapter as _direct_venue_gate_adapter

INST = "BTC-USDT-SWAP"


class _Okx:
    def __init__(self, *, rows=None, raises=None, lev_raises=False):
        self._rows = [{"ordId": "okx-1"}] if rows is None else rows
        self._raises = raises
        self.lev_raises = lev_raises
        self.orders = []
        self.leverage_calls = []

    def set_leverage(self, inst_id, lever, *, mgn_mode, pos_side):
        if self.lev_raises:
            raise RuntimeError("档位设置失败")
        self.leverage_calls.append((inst_id, lever))

    def place_order(self, inst_id, side, size, **kw):
        if self._raises is not None:
            raise self._raises
        self.orders.append((inst_id, side, size, kw))
        return self._rows


class TestTierOrderGuards(unittest.TestCase):
    def test_probe_uses_post_only_and_waits_for_exchange_leverage_confirmation(self):
        rig = Rig(price=99_000, sl=98_000, tp=101_500)
        context = {"confidence_tier": "low", "execution_style": "post_only_maker", "leverage": 2}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market"}):
            accepted, reason = rig.run(venue_ctx=dict(context))
            self.assertFalse(accepted)
            self.assertIn("tier_leverage_not_confirmed", reason)
            self.assertFalse(rig.okx.orders)
            rig.okx.set_leverage = lambda *args, **kwargs: [{"lever": "2"}]
            accepted, reason = rig.run(venue_ctx=dict(context))
        self.assertTrue(accepted, reason)
        self.assertEqual(rig.okx.orders[0][3]["ord_type"], "post_only")


class TestDemoRangeOrders(unittest.TestCase):
    plan = {"demo_range_plan": {"anchor": 92000, "min_rr": 1.8}}

    def test_demo_range_uses_post_only_even_in_market_mode(self):
        rig = Rig(simulated=True, price=96000, tp=108000, sl=91000, ticker="100000")
        rig.okx.ticker = lambda _inst, **_kw: {"last": "100000", "bidPx": "99999", "askPx": "100001"}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market"}):
            ok, why = rig.run(venue_ctx=dict(self.plan))
        self.assertTrue(ok, why)
        self.assertEqual(rig.okx.orders[0][3]["ord_type"], "post_only")
        self.assertEqual(rig.okx.orders[0][3]["px"], 96000)

    def test_demo_range_requires_demo_and_a_non_marketable_quote(self):
        for simulated, book in ((False, None), (True, None), (True, {"last": "99999", "bidPx": "99998", "askPx": "100000"})):
            with self.subTest(simulated=simulated, book=book):
                rig = Rig(simulated=simulated)
                if book:
                    rig.okx.ticker = lambda _inst, **_kw: book
                ok, _ = rig.run(venue_ctx=dict(self.plan))
                self.assertFalse(ok)
                self.assertFalse(rig.okx.orders)
                self.assertFalse(rig.okx.leverage_calls)


class _Reg:
    def native_symbol_pure(self, base, venue):
        return f"{base}_{venue.upper()}"


class Rig:
    def __init__(self, *, routing=None, price=100000.0, tp=105000.0, sl=95000.0,
                 ticker="100000", simulated=False, okx=None, venue="okx"):
        self.released = []
        self.recorded = []
        self.confirmed = []
        self.printed = []
        self.okx = okx or _Okx()
        self.routing = routing or {"ok": True, "reservation": "res-1", "venue": venue}
        self.price, self.tp, self.sl = price, tp, sl
        self.ticker = ticker
        self.simulated = simulated
        self.venue = venue
        self.geometry = (True, "", 1.0)      # 核心安全复验：默认放行，可按用例改
        self.listing_ok = True               # 合约对账（US-007）：默认放行
        self.listing_reason = ""
        self.listing_raises = None
        self.geometry_calls = []

    def run(self, *, venue_ctx=None, src=None, pos_side="long", **over):
        params = dict(
            confirm_signal_reservation=lambda r: self.confirmed.append(r),
            record_open_intent=lambda i, s: self.recorded.append((i, s)),
            release_signal_reservation=lambda r, why: self.released.append((r, why)),
            route_and_reserve_signal=lambda *a, **k: self.routing,
            MAX_LEVERAGE=20, MIN_LEVERAGE=1, canonical_base=lambda i: i.split("-")[0],
            current_environment=lambda: SimpleNamespace(
                simulated=self.simulated, mode="demo" if self.simulated else "live"),
            fetch_ticker=lambda i: {"last": self.ticker},
            okx_rest=self.okx,
            # 2026-09-28：OKX 边界从**保证金**换算张数（与币安/Gate 同口径）
            quantize_size=lambda raw, step: (float(int(raw / (step or 1)) * (step or 1))
                                             if raw > 0 else 0.0),
            venue_registry=_Reg())
        params.update(over)
        # ⚠️ 隔离**真实**的 listing gate 与几何复验：
        # ① 真目录里没有我造的 `BTC_OKX` ⇒ 它会 fail-closed 拒单（那是它工作正常，
        #    本发现的旁证是它真的会拦）；
        # ② 真 `validate_quote_geometry_and_rr` 的返回元数与本文件的桩不同。
        # 本文件要测的是**其后**的价格锚定 / 多所路由 / 直下闸门，故此处按 ok 隔离。
        _listing = (patch("astra_backend.exchanges.listing.ensure_contract_listed",
                          side_effect=self.listing_raises) if self.listing_raises
                    else patch("astra_backend.exchanges.listing.ensure_contract_listed",
                               return_value=SimpleNamespace(ok=self.listing_ok,
                                                            reason=self.listing_reason)))
        with _listing, \
             patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   side_effect=lambda *a, **k: (self.geometry_calls.append(a),
                                                self.geometry)[1]), \
             _direct_venue_gate_adapter():
            return submit_protected_limit_order(
                INST, "buy" if pos_side == "long" else "sell", pos_side, 3.0,
                self.price, self.tp, self.sl, venue_ctx=venue_ctx, **params)


class TestEntryWatchOrders(unittest.TestCase):
    def test_stop_written_after_decision_blocks_an_old_confirmation(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "stop_cooldown.json"
            state.write_text(json.dumps({f"{INST}_long": {
                "ts": now - 300, "reason": "硬止损", "environment": "demo", "account": "demo-okx",
            }}), encoding="utf-8")
            env = SimpleNamespace(mode="demo", simulated=True, identity="demo-okx")
            for created, should_submit in ((now - 400, False), (now - 200, True)):
                with self.subTest(created=created):
                    rig = Rig(simulated=True, price=99_950, tp=108_000, sl=95_000)
                    rig.okx.ticker = lambda *a, **kw: {"last": 100_000, "bidPx": 99_999, "askPx": 100_001}
                    ctx = {
                        "schema_version": "llm_portfolio_v2", "execution_style": "post_only_maker",
                        "entry_watch_guard": {
                            "created_ms": created * 1000, "confirmed_ms": (now - 100) * 1000,
                            "valid_until_ms": (now + 60) * 1000, "action": "BUY_LONG",
                            "invalidation_price": 97_000, "entry_limit": 101_000,
                        },
                    }
                    accepted, detail = rig.run(
                        venue_ctx=ctx, stop_cooldown_file=state, current_environment=lambda: env,
                        record_open_intent=lambda *a, **k: None,
                    )
                    self.assertEqual(accepted, should_submit, detail)
                    if not accepted:
                        self.assertEqual(detail, "entry_watch_reentry_needs_fresh_close")
                        self.assertEqual(rig.okx.orders, [])

    def test_breakout_boundary_is_required_and_frozen_for_the_confirmed_order(self):
        for boundary, should_submit in ((0, False), (96_500, True)):
            with self.subTest(boundary=boundary):
                rig = Rig(price=99_950, tp=108_000, sl=95_000)
                rig.okx.ticker = lambda *a, **kw: {"last": 100_000, "bidPx": 99_999, "askPx": 100_001}
                ctx = {
                    "schema_version": "llm_portfolio_v2", "playbook": "squeeze_breakout",
                    "execution_style": "post_only_maker",
                    "entry_plan": {"strategy_version": "v2-test", "breakout_level": boundary},
                }
                saved = []
                accepted, detail = rig.run(
                    venue_ctx=ctx,
                    current_environment=lambda: SimpleNamespace(mode="live", simulated=False, identity="account"),
                    record_open_intent=lambda *a, **k: saved.append(k["entry_plan"]),
                )
                self.assertEqual(accepted, should_submit, detail)
                if accepted:
                    self.assertEqual(saved[0]["scenario_exit"]["invalidation_price"], boundary)
                else:
                    self.assertEqual(detail, "breakout_boundary_missing_or_invalid")
                    self.assertEqual(saved, [])

    def test_confirmation_deadline_and_price_band_are_checked_at_submission(self):
        now_ms = int(time.time() * 1000)
        for expires_ms, entry_limit, last, expected in (
            (now_ms + 60_000, 101_000, "100000", True),
            (now_ms - 1, 101_000, "100000", False),
            (now_ms + 60_000, 99_900, "100000", False),
            (now_ms + 60_000, 101_000, "102000", False),
        ):
            with self.subTest(expires_ms=expires_ms, entry_limit=entry_limit, last=last):
                rig = Rig(price=99_950, tp=108_000, sl=95_000, ticker=last)
                rig.okx.ticker = lambda _inst, **_kw: {
                    "last": last, "bidPx": str(int(last) - 1), "askPx": str(int(last) + 1),
                }
                ctx = {
                    "execution_style": "post_only_maker",
                    "entry_watch_guard": {
                        "action": "BUY_LONG", "valid_until_ms": expires_ms,
                        "invalidation_price": 97_000, "entry_limit": entry_limit,
                    },
                }
                ok, reason = rig.run(venue_ctx=ctx)
                self.assertEqual(ok, expected, reason)
                if ok:
                    self.assertEqual(rig.okx.orders[0][3]["ord_type"], "post_only")
                else:
                    self.assertEqual(reason, "entry_watch_quote_or_deadline")
                    self.assertEqual(rig.okx.orders, [])
                    self.assertTrue(rig.released)


class InitialTakeProfitExecutionTest(unittest.TestCase):
    def test_market_reanchor_keeps_the_target_tied_to_absolute_resistance(self):
        book = Rig(price=100000, sl=95000, tp=116000, ticker="102000")
        ctx = {"initial_tp_plan": {"atr_4h": 2000, "levels": [116000]}, "tick_size": "0.1"}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market", "ASTRA_MIN_RISK_REWARD": "1.6"}):
            accepted, reason = book.run(venue_ctx=ctx)
        self.assertTrue(accepted, reason)
        self.assertEqual(book.okx.orders[0][3]["attach_tp"], 115700)
        self.assertEqual(ctx["entry_plan"]["initial_tp"]["level"], 116000)
        self.assertEqual(ctx["submitted_tp"], 115700)

    def test_market_reanchor_rejects_a_target_too_close_after_price_moves(self):
        book = Rig(price=100000, sl=95000, tp=112000, ticker="104000")
        ctx = {"initial_tp_plan": {"atr_4h": 2000, "levels": [112000]}, "tick_size": "0.1"}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market", "ASTRA_MIN_RISK_REWARD": "1.6"}):
            accepted, reason = book.run(venue_ctx=ctx)
        self.assertFalse(accepted)
        self.assertIn("最近4H阻力", reason)
        self.assertEqual(book.okx.orders, [])
        self.assertEqual(book.released, [("res-1", "初始止盈复验拒绝")])


class RoutingGateTest(unittest.TestCase):
    def test_routing_refusal_blocks_the_order(self):
        rig = Rig(routing={"ok": False, "error": "预算不足"})
        ok, why = rig.run(venue_ctx={"notional_usdt": 100, "margin_usdt": 50, "intent_id": "i1"})
        self.assertFalse(ok)
        self.assertIn("预算不足", why)
        self.assertEqual(rig.okx.orders, [], "路由拒绝 ⇒ 一单都不许发")
        self.assertEqual(rig.confirmed, [])

    def test_missing_venue_ctx_only_warns(self):
        """非 AI 信号通路不带 ctx：只 warn 不闸门（保留 US-007 契约）。"""
        rig = Rig()
        with patch("sys.stdout") as out:
            rig.run(venue_ctx=None)
        self.assertEqual(len(rig.okx.orders), 1, "通用通路仍可下单")
        self.assertTrue(rig.confirmed, "成功要确认预留（此时应为 None）")

    def test_reservation_is_confirmed_on_success(self):
        rig = Rig()
        ok, order_id = rig.run(venue_ctx={"notional_usdt": 100, "margin_usdt": 50})
        self.assertTrue(ok)
        self.assertEqual(order_id, "okx-1")
        self.assertEqual(rig.confirmed, ["res-1"], "成功后必须确认预留（否则额度白占）")
        self.assertEqual(rig.recorded, [(INST, "buy")], "成功要记录开仓意图")


class SafetyReverificationTest(unittest.TestCase):
    def test_geometry_failure_rejects_and_releases(self):
        rig = Rig()
        rig.geometry = (False, "R:R 不足", 0.5)
        ok, why = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertFalse(ok)
        self.assertIn("核心安全复验拒绝", why)
        self.assertEqual(rig.released, [("res-1", "核心安全复验拒绝")],
                         "拒单必须释放预留（不释放＝白占额度）")
        self.assertEqual(rig.okx.orders, [])


class PriceAnchorGateTest(unittest.TestCase):
    def test_entry_guard_releases_reservation_if_quote_loses_breakout(self):
        rig = Rig(price=100000, ticker="99500")
        ctx = {"entry_guard": {"low": 99700, "high": 103000}}
        accepted, reason = rig.run(venue_ctx=ctx)
        self.assertFalse(accepted)
        self.assertIn("行情保护", reason)
        self.assertEqual(rig.okx.orders, [])
        self.assertEqual(rig.released, [("res-1", reason)])

    """LLM 幻觉价锚定：几何/R:R 只验三者关系，从不比对现价 ⇒ 这里补上现价比对。"""

    def _run_with(self, *, price, pos_side="long"):
        rig = Rig(price=price, ticker="100000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1}
        # 本类验的是**限价单**的穿价闸（"BUY 挂在现价上方即拒"）。市价单不按计划价
        # 成交、路径上会先把三价重锚到现价，穿价闸对它本就不适用 ⇒ 必须钉死限价模式，
        # 否则运维一切到 market，本类用例会因为"市价单不判穿价"而红（设计如此）。
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}), \
             patch("astra_backend.exchanges.listing.ensure_contract_listed",
                   return_value=SimpleNamespace(ok=True, reason="")), \
             patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   return_value=(True, "", 1.0)), \
             _direct_venue_gate_adapter():
            return rig, submit_protected_limit_order(
                INST, "buy" if pos_side == "long" else "sell", pos_side, 3.0, price,
                105000.0, 95000.0, venue_ctx=ctx,
                confirm_signal_reservation=rig.confirmed.append,
                record_open_intent=lambda i, s: rig.recorded.append((i, s)),
                release_signal_reservation=lambda r, why: rig.released.append((r, why)),
                route_and_reserve_signal=lambda *a, **k: rig.routing,
                MAX_LEVERAGE=20, MIN_LEVERAGE=1, canonical_base=lambda i: i.split("-")[0],
                current_environment=lambda: SimpleNamespace(simulated=False, mode="live"),
                fetch_ticker=lambda i: {"last": "100000"}, okx_rest=rig.okx,
                quantize_size=lambda raw, step: (float(int(raw / (step or 1)) * (step or 1))
                                                 if raw > 0 else 0.0),
                venue_registry=_Reg())

    def test_buy_above_market_beyond_cross_threshold_is_rejected(self):
        """BUY 限价高于现价 ⇒ 即时成交于意外价、SL 锚点失真。"""
        rig, (ok, why) = self._run_with(price=101000.0)
        self.assertFalse(ok)
        self.assertIn("价格锚定拒绝", why)
        self.assertIn("穿价幻觉", why)
        self.assertEqual(rig.released, [("res-1", "价格锚定拒绝")])
        self.assertEqual(rig.okx.orders, [])

    def test_sell_below_market_beyond_cross_threshold_is_rejected(self):
        rig, (ok, why) = self._run_with(price=99000.0, pos_side="short")
        self.assertFalse(ok)
        self.assertIn("穿价幻觉", why)

    def test_absurdly_far_price_is_rejected(self):
        """与现价距离超荒谬阈值 ⇒ 同样判为幻觉（回踩远挂单在 50% 内仍放行）。"""
        rig, (ok, why) = self._run_with(price=40000.0)
        self.assertFalse(ok)
        self.assertIn("荒谬阈值", why)

    def test_far_but_plausible_pullback_is_allowed(self):
        rig, (ok, why) = self._run_with(price=97000.0)
        self.assertTrue(ok, f"回踩方向的远挂单是合法策略，不该被闸掉：{why}")


class OkxDirectTest(unittest.TestCase):
    def test_leverage_alignment_is_attempted_before_order(self):
        rig = Rig()
        with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   return_value=(True, "", 1.0)):
            ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1, "leverage": 5})
        self.assertTrue(ok)
        self.assertEqual(rig.okx.leverage_calls, [(INST, 5)],
                         "发单前应尽量把档位对齐到 AI 裁决的杠杆")

    def test_leverage_alignment_failure_does_not_block_the_order(self):
        okx = _Okx(lev_raises=True)
        rig = Rig(okx=okx)
        with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   return_value=(True, "", 1.0)):
            ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1, "leverage": 5})
        self.assertTrue(ok, "设档失败不该阻断（保护腿/张数/几何已定）")
        self.assertEqual(len(okx.orders), 1)

    def test_response_without_order_id_is_rejected(self):
        okx = _Okx(rows=[{}])
        rig = Rig(okx=okx)
        with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   return_value=(True, "", 1.0)):
            ok, why = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertFalse(ok)
        self.assertIn("verifiable order id", why)
        self.assertEqual(rig.confirmed, [], "没有可核验订单号 ⇒ 不许确认预留")

    def test_order_exception_releases_the_reservation(self):
        okx = _Okx(raises=RuntimeError("交易所 500"))
        rig = Rig(okx=okx)
        with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                   return_value=(True, "", 1.0)):
            ok, why = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertFalse(ok)
        self.assertIn("交易所 500", why)
        self.assertEqual(rig.released, [("res-1", "下单异常")])

    def test_order_mode_market_submits_market_order_with_none_px(self):
        okx = _Okx()
        rig = Rig(okx=okx)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertTrue(ok)
        self.assertEqual(len(okx.orders), 1)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "market", "市价单模式下必须发送 ord_type='market'")
        self.assertIsNone(kw["px"], "市价单模式下 px 必须为 None")
        self.assertIsNotNone(kw["attach_tp"], "市价单模式下止盈腿必须继续绑定")
        self.assertIsNotNone(kw["attach_sl"], "市价单模式下止损腿必须继续绑定")

    def test_market_order_reanchors_brackets_to_the_live_price(self):
        """市价单的保护价必须锚在**现价**，而不是"计划限价"。

        反例（本用例防的形态）：计划是回踩挂单（100000，现价 110000）。市价单在
        110000 成交，若止盈仍留在计划推导出的 105000，则**止盈价低于成交价** ——
        做多的「止盈」成了亏损价，成交瞬间触发（开-秒平放血）。
        """
        okx = _Okx()
        rig = Rig(okx=okx, price=100000.0, tp=105000.0, sl=95000.0, ticker="110000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        fill = 110000.0
        self.assertGreater(kw["attach_tp"], fill,
                           f"做多止盈 {kw['attach_tp']} 必须高于真实成交价 {fill}")
        self.assertLess(kw["attach_sl"], fill,
                        f"做多止损 {kw['attach_sl']} 必须低于真实成交价 {fill}")
        # 盈亏比 1:2（t=+5%/s=-5%）必须原样保持
        self.assertAlmostEqual((kw["attach_tp"] - fill) / (fill - kw["attach_sl"]), 1.0,
                               places=6, msg="市价单不得改动盈亏比")
        # 实际提交值必须回写进 `venue_ctx` —— 上游通知靠它说真话（2026-09 缺陷四）。
        self.assertEqual(ctx["submitted_px"], kw["px"] if kw["px"] is not None else 110000.0)
        self.assertEqual(ctx["submitted_tp"], kw["attach_tp"],
                         "回写值必须与实际发给交易所的一致（通知不能再说计划值）")
        self.assertEqual(ctx["submitted_sl"], kw["attach_sl"])
        self.assertNotEqual(ctx["submitted_tp"], 105000.0, "回写的仍是计划值 = 缺陷未修")
        self.assertNotEqual(ctx["submitted_sl"], 95000.0, "回写的仍是计划值 = 缺陷未修")

    def test_smart_mode_near_market_submits_market_and_reanchors(self):
        """smart 模式：贴近现价（<= 0.35%）时即时走市价并重锚保护价。"""
        okx = _Okx()
        rig = Rig(okx=okx, price=99800.0, tp=104800.0, sl=94800.0, ticker="100000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1, "confidence": 72.0}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "smart"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "market")
        self.assertIsNone(kw["px"])

    def test_smart_mode_high_confidence_within_1_2_pct_submits_market(self):
        """smart 模式：高置信度（>= 82%）且距离 <= 0.6% 时走市价；1.0% 以上保持限价节省手续费滑点。"""
        okx = _Okx()
        rig = Rig(okx=okx, price=99500.0, tp=104500.0, sl=94500.0, ticker="100000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1, "confidence": 85.0}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "smart"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "market")

        okx2 = _Okx()
        rig2 = Rig(okx=okx2, price=99100.0, tp=104100.0, sl=94100.0, ticker="100000")
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "smart"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok2, why2 = rig2.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1, "confidence": 85.0})
        self.assertTrue(ok2, why2)
        self.assertEqual(okx2.orders[0][3]["ord_type"], "limit")

    def test_smart_mode_deep_pullback_places_limit_order(self):
        """smart 模式：深回踩（> 1.2%）挂 Maker 限价单等待打折成交。"""
        okx = _Okx()
        rig = Rig(okx=okx, price=97000.0, tp=102000.0, sl=92000.0, ticker="100000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1, "confidence": 85.0}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "smart"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "limit")
        self.assertEqual(kw["px"], 97000.0)

    def test_smart_mode_missing_market_price_falls_back_to_limit(self):
        """smart 模式：现价不可用时 fail-closed 回退限价单（不走市价锚定拒单）。"""
        okx = _Okx()
        rig = Rig(okx=okx, price=99800.0, tp=104800.0, sl=94800.0, ticker="")
        ctx = {"notional_usdt": 1, "margin_usdt": 1, "confidence": 85.0}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "smart"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "limit")
        self.assertEqual(kw["px"], 99800.0)

    def test_market_order_without_live_price_is_refused(self):
        """现价读不到 ⇒ 拒单（fail-closed）。退回计划价下单正是要消除的反挂形态。"""
        okx = _Okx()
        rig = Rig(okx=okx, price=100000.0, tp=105000.0, sl=95000.0, ticker="")
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "market"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertFalse(ok, "缺现价时市价单必须被拒")
        self.assertIn("市价锚定", why)
        self.assertEqual(okx.orders, [], "拒单时一单都不许发")
        self.assertTrue(rig.released, "拒单必须释放信号预留")

    def test_limit_mode_keeps_the_planned_prices_untouched(self):
        """对照：限价模式**不动**三价（重锚只在市价路径生效）。

        用一个**不穿价**的限价（现价 110000、计划 100000 —— 做多的回踩远挂单，
        合法策略），断言挂出的 `px/tp/sl` 就是计划原值。
        """
        okx = _Okx()
        rig = Rig(okx=okx, price=100000.0, tp=105000.0, sl=95000.0, ticker="110000")
        ctx = {"notional_usdt": 1, "margin_usdt": 1}
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}):
            with patch("scripts.order_risk.validate_quote_geometry_and_rr",
                       return_value=(True, "", 1.0)):
                ok, why = rig.run(venue_ctx=ctx)
        self.assertTrue(ok, why)
        _, _, _, kw = okx.orders[0]
        self.assertEqual(kw["ord_type"], "limit")
        self.assertEqual(kw["px"], 100000.0, "限价单必须按计划价挂，不得被市价重锚改动")
        self.assertEqual(kw["attach_tp"], 105000.0)
        self.assertEqual(kw["attach_sl"], 95000.0)
        # 限价档也回写，但值与计划逐位相同 ⇒ 通知的既有行为零变更
        self.assertEqual((ctx["submitted_px"], ctx["submitted_tp"], ctx["submitted_sl"]),
                         (100000.0, 105000.0, 95000.0))


if __name__ == "__main__":
    unittest.main()

class DemoRescaleTest(unittest.TestCase):
    """demo 沙盒与真实盘价差 >5% 时按沙盒价**重算**报价与保护价（否则必然废单）。

    重算后还要**再验一遍几何边界**：long 的 SL 必须低于入场、TP 必须高于入场（short 反之），
    否则就地按比例推回来。
    """

    def _run(self, *, price, tp, sl, ticker, pos_side="long"):
        rig = Rig(price=price, tp=tp, sl=sl, ticker=ticker, simulated=True)
        rig.geometry = (True, "", 1.0)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}):
            return rig, rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1},
                                pos_side=pos_side)

    def test_long_prices_are_rescaled_to_the_demo_market(self):
        rig, (ok, _) = self._run(price=100000.0, tp=105000.0, sl=95000.0, ticker="95000")
        self.assertTrue(ok)
        _, _, _, kw = rig.okx.orders[0]
        self.assertAlmostEqual(kw["px"], 95000.0, places=4,
                               msg="入场价要按沙盒价重算（否则单子挂在真实盘根本不会成交）")
        self.assertLess(kw["attach_sl"], kw["px"], "重算后 SL 仍必须在入场下方")
        self.assertGreater(kw["attach_tp"], kw["px"], "重算后 TP 仍必须在入场上方")

    def test_long_inverted_brackets_after_rescale_are_pushed_back(self):
        """重算把 TP 压到入场下方 ⇒ 必须按比例推回（否则保护方向反了）。"""
        rig, (ok, _) = self._run(price=100000.0, tp=96000.0, sl=95000.0, ticker="95000")
        self.assertTrue(ok)
        _, _, _, kw = rig.okx.orders[0]
        self.assertGreater(kw["attach_tp"], kw["px"], f"TP 被推回入场上方：{kw}")
        self.assertLess(kw["attach_sl"], kw["px"])

    def test_short_brackets_are_mirrored(self):
        rig, (ok, _) = self._run(price=100000.0, tp=100000.0, sl=100000.0,
                                 ticker="95000", pos_side="short")
        self.assertTrue(ok)
        _, _, _, kw = rig.okx.orders[0]
        self.assertGreater(kw["attach_sl"], kw["px"], "空头 SL 必须在入场上方")
        self.assertLess(kw["attach_tp"], kw["px"], "空头 TP 必须在入场下方")

    def test_small_divergence_does_not_rescale(self):
        """价差在阈值内不改价。（现价取在**上方**：BUY 限价低于现价才不算穿价。）"""
        rig, (ok, _) = self._run(price=100000.0, tp=105000.0, sl=95000.0, ticker="101000")
        self.assertTrue(ok)
        _, _, _, kw = rig.okx.orders[0]
        self.assertAlmostEqual(kw["px"], 100000.0, places=4, msg="价差在阈值内不该改价")


class GarbageLeverageInCtxTest(unittest.TestCase):
    def test_garbage_leverage_is_treated_as_absent(self):
        """`venue_ctx` 里的杠杆是垃圾值 ⇒ 视同没给（不设档、不抛）。"""
        rig = Rig()
        ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1, "leverage": "abc"})
        self.assertTrue(ok)
        self.assertEqual(rig.okx.leverage_calls, [], "垃圾杠杆值不许拿去设档")

class ListingGateTest(unittest.TestCase):
    """环境维合约对账（US-007）：已下架/未上市 ⇒ fail-closed 拒单并释放预留。"""

    def test_delisted_contract_is_rejected(self):
        rig = Rig()
        rig.listing_ok, rig.listing_reason = False, "合约已下架"
        ok, why = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertFalse(ok)
        self.assertIn("合约对账拒绝", why)
        self.assertEqual(rig.released, [("res-1", "合约对账拒绝")])
        self.assertEqual(rig.okx.orders, [], "下架合约绝不许下单")

    def test_listing_gate_unavailable_does_not_block(self):
        """对账**不可用**（目录拉不到）⇒ 只 warn 放行（对账是增强不是闸门）。"""
        rig = Rig()
        rig.listing_raises = RuntimeError("目录服务挂了")
        ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertTrue(ok, "对账不可用不该阻断下单")


class RescaleFailureTraceTest(unittest.TestCase):
    def test_rescale_failure_is_traced_and_does_not_block(self):
        """重算过程出异常 ⇒ **不阻断**，但必须**出声**（原来这里是静默 `pass`）。

        实测行为（如实钉住）：异常发生在**重算中途** ⇒ 入场价已改成沙盒价、而 tp/sl 仍是原值；
        所幸**不可绕过的几何复验在其后**仍会跑，不一致的报价在那里被拒（下面第二条断言钉这一点）。
        """
        import io
        from contextlib import redirect_stdout
        rig = Rig(price=100000.0, tp="不是数字", sl=95000.0, ticker="95000", simulated=True)
        buf = io.StringIO()
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}):
            with redirect_stdout(buf):
                ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertTrue(ok, "重算失败不该阻断下单")
        self.assertIn("沙盒报价重算失败", buf.getvalue(),
                      "失败必须留痕：原来静默 pass 会让「重算出 bug」毫无痕迹地过去")
        _, _, _, kw = rig.okx.orders[0]
        self.assertEqual(kw["px"], 95000.0, "中途失败：入场价已按沙盒价改过")
        self.assertTrue(rig.geometry_calls,
                        "即便重算中途失败，**核心安全复验也必须仍然跑到**（不可绕过）")


class LongStopPushBackTest(unittest.TestCase):
    def test_long_stop_above_entry_after_rescale_is_pushed_below(self):
        """重算把 SL 推到入场上方 ⇒ 必须按比例压回下方（否则多头的止损方向反了）。"""
        rig = Rig(price=100000.0, tp=105000.0, sl=101000.0, ticker="95000", simulated=True)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit"}):
            ok, _ = rig.run(venue_ctx={"notional_usdt": 1, "margin_usdt": 1})
        self.assertTrue(ok)
        _, _, _, kw = rig.okx.orders[0]
        self.assertLess(kw["attach_sl"], kw["px"], f"SL 要被压回入场下方：{kw}")


class _OkxWithTicker(_Okx):
    def __init__(self, *, exec_ticker, **kw):
        super().__init__(**kw)
        self._exec_ticker = exec_ticker

    def ticker(self, inst_id, *, env=None):
        del inst_id, env
        return dict(self._exec_ticker)


class VenueTickerDriftGateTest(unittest.TestCase):
    def test_demo_divergence_above_threshold_rejects_and_releases_reservation(self):
        okx = _OkxWithTicker(exec_ticker={"last": "0.1061", "bidPx": "0.1060", "askPx": "0.1062"})
        rig = Rig(price=0.11056, tp=0.1150, sl=0.1080, ticker="0.11056", simulated=True, okx=okx)
        rig.geometry = (True, "", 1.0)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit", "ASTRA_MAX_VENUE_PRICE_DRIFT_PCT": "0.005"}):
            ok, why = rig.run(venue_ctx={"notional_usdt": 100, "margin_usdt": 50})
        self.assertFalse(ok)
        self.assertIn("模拟盘行情偏离拒绝", why)
        self.assertEqual(okx.orders, [])
        self.assertEqual(rig.released, [("res-1", "模拟盘行情偏离拒绝")])

    def test_demo_wide_spread_rejects_order(self):
        okx = _OkxWithTicker(exec_ticker={"last": "100.0", "bidPx": "99.7", "askPx": "100.3"})
        rig = Rig(price=100.0, tp=105.0, sl=95.0, ticker="100.0", simulated=True, okx=okx)
        rig.geometry = (True, "", 1.0)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit", "ASTRA_MAX_VENUE_SPREAD_PCT": "0.003"}):
            ok, why = rig.run(venue_ctx={"notional_usdt": 100, "margin_usdt": 50})
        self.assertFalse(ok)
        self.assertIn("盘口点差过大拒绝", why)
        self.assertEqual(okx.orders, [])
        self.assertEqual(rig.released, [("res-1", "盘口点差过大拒绝")])

    def test_within_drift_uses_exec_venue_ticker_for_cross_guard(self):
        # Mainnet=100.2, Demo=100.0 (0.2% drift <= 0.5%); BUY limit 100.6 crosses Demo 100.0 by 0.6% > 0.5%
        okx = _OkxWithTicker(exec_ticker={"last": "100.0", "bidPx": "99.99", "askPx": "100.01"})
        rig = Rig(price=100.6, tp=105.0, sl=95.0, ticker="100.2", simulated=True, okx=okx)
        rig.geometry = (True, "", 1.0)
        with patch.dict(os.environ, {"ASTRA_ORDER_MODE": "limit", "ASTRA_MAX_PRICE_CROSS_PCT": "0.005"}):
            ok, why = rig.run(venue_ctx={"notional_usdt": 100, "margin_usdt": 50})
        self.assertFalse(ok)
        self.assertIn("穿价幻觉", why)
        self.assertEqual(okx.orders, [])

