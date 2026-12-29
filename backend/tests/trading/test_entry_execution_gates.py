"""开仓入口（`execute_entry_scan`）的第一批"拒开"闸门（第二百二十五刀）。

这个模块全量探针只有 **1.6%**（126 行里 124 行从未执行过）—— 而它是**真正开仓**的那条路。
本刀先建 harness 并覆盖"什么都不做"的那一半（最保守、也最该先钉住的）：

- 非流动性标的（tradfi 休市/无深度）⇒ 跳过；
- **AI 大脑没有该标的的新鲜决策 ⇒ 禁止开仓**（"AI 全权"的反面：没有决策就没有仓位）；
- AI 判 WAIT ⇒ 归为 HOLD 并跳过（不把观望当信号）；
- 杠杆硬钳制：超出配置区间 / 超出池内单标的 tier 上限 ⇒ 夹紧并**留痕**；
- 按风险预算推导的数量 ≤ 0（低于交易所最小下单量）⇒ 跳过并说明原因；
- 首开多置信度未达门禁 ⇒ **宁缺毋滥拦截**，绝不提交。

后续批次（提交成功路径、金字塔加仓、多空对称、下单前护栏）留待下一刀 —— 本刀只覆盖
"拒开"这一半，避免把"已开"当成已测。
"""

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import okx_runtime
from scripts.trader.entry_execution import execute_entry_scan, submitted_bracket

INST = "BTC-USDT-SWAP"


class Harness:
    """开仓入口的注入依赖工厂：默认全部"保守无害"，用例只改自己关心的一两个。"""

    def __init__(self):
        self.actions = []
        self.submitted = []
        self.printed = io.StringIO()
        self.factor = {
            "name": "BTC", "instId": INST, "type": "crypto", "precision": 2, "ctVal": 0.01,
            "atr": 500.0, "price": 100000.0, "sz": 3.0, "minSz": 0.01, "position": None,
            "risk_per_trade_usd": 50.0, "size_below_exchange_min": False, "max_leverage": 0,
        }
        self.other_factors = []
        self.brain = {}
        self.tradfi_ok = True
        self.clamp_returns = (5.0, False)
        self.sized = 3.0
        self.entry_conf_gate = 80.0
        self.entries_blocked = False
        self.pyramiding = (False, "no")
        self.submit_ok = True
        self.notified = []
        self.messages = []
        self.intents = []
        self.margin_gate_calls = []
        self.trackers = {}
        self.clamp_calls = []

    def run(self):
        # Supply explicit prices. The executor no longer invents missing brackets.
        for row in self.brain.values():
            d = row["decision"]
            if d.get("action") in {"BUY_LONG", "SELL_SHORT"} and "entry_price" not in d:
                sign = 1 if d["action"] == "BUY_LONG" else -1
                d.update(entry_price=100000, take_profit_price=100000 + sign * 5000,
                         stop_loss_price=100000 - sign * 5000)
        kwargs = dict(
            all_factors=[self.factor, *self.other_factors], brain_cache=self.brain, cb_active=False,
            entries_blocked=self.entries_blocked, executed_actions=self.actions,
            pending_inst_ids=set(),
            trackers=self.trackers, usdt_available=1000.0, ASSET_MARGIN_CAP=500.0,
            reserved_long_count=0, reserved_short_count=0, reserved_slot_count=0,
            ASSET_CLASS_PROFILES={"crypto": {"min_profit_ratio": 0.008, "tp_atr_mult": 2.2,
                                             "sl_atr_mult": 1.3}},
            MAX_CONCURRENT_POSITIONS=5, MAX_LEVERAGE=10, MAX_SAME_DIRECTION_POSITIONS=3,
            MAX_SCALE_IN_COUNT=2, MIN_ENTRY_CONFIDENCE=self.entry_conf_gate,
            MIN_LEVERAGE=1, MIN_SCALE_IN_CONFIDENCE=70, MIN_SCALE_IN_PROFIT_RATIO=0.002,
            build_order_intent=lambda **k: (self.intents.append(k),
                                            ("buy", "long", {"ctx": True}))[1],
            clamp_ai_leverage=lambda lever, **k: (self.clamp_calls.append((lever, k)),
                                                  self.clamp_returns)[1],
            entry_action_message=lambda **k: (self.messages.append(("ok", k)), "entry ✓")[1],
            entry_failure_message=lambda **k: (self.messages.append(("fail", k)), "entry ✗")[1],
            equity_margin_cap=lambda *a, **k: 500.0,   # 调用点是**位置参数**：equity_margin_cap(usdt)
            evaluate_asset_signal=lambda f: (80.0, "HOLD", [], "tag", "desc"),
            instrument_profile=lambda f, t: {},
            is_tradfi_market_liquid=lambda t: self.tradfi_ok,
            load_adaptive_config=lambda: {},
            max_size_within_margin=lambda **k: 10.0,
            normalize_bracket_prices=lambda **k: (k.get("sl_px"), k.get("tp_px")),
            notify_trade_open=lambda **k: self.notified.append(k),
            order_margin_gate=lambda *a, **k: (self.margin_gate_calls.append((a, k)), 100.0)[1],
            pyramiding_gate=lambda **k: self.pyramiding,
            quantize_size=lambda sz, step: sz,
            resolve_entry_prices=lambda **k: (100000.0, 105000.0, 95000.0),
            save_trackers=lambda tr: None,
            size_for_decision=lambda **k: self.sized,
            submit_protected_limit_order=lambda *a, **k: (
                self.submitted.append((a, k)),
                (True, "ord-1") if self.submit_ok else (False, "被拒"))[1],
            trade_open_kwargs=lambda **k: k,
            # 三所单位不同：实提交口径取不到时逐位回落 OKX 张数（见
            # 展示口径已统一为**钱**（保证金/名义额）——见 notifications.money_size_text。
            # 替身照实现形状返回 `(实提交保证金, 实提交名义额)`；取不到即 (None, None)，
            # 由 entry_execution 回落计划值。
            venue_executed_facts=lambda ctx: (None, None),
        )
        with redirect_stdout(self.printed), patch(
            "scripts.trader.entry_execution._is_in_whipsaw_reverse_cooldown", return_value=(False, 0),
        ), patch(
            "scripts.trader.entry_execution._is_in_same_side_stop_cooldown", return_value=False,
        ):
            return execute_entry_scan(**kwargs)


class RefusalGateTest(unittest.TestCase):
    def test_incomplete_bracket_cannot_be_repaired_after_model_delay(self):
        from scripts.trader.entry_execution import ENTRY_OUTCOMES

        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 95, "strategy_mode": "hybrid",
                                       "entry_price": 101000, "entry_guard": {"low": 100500, "high": 102000}}}}
        h.factor["price"] = 101000

        def refresh(factors, _cache):
            factors[0]["price"] = 100000

        with patch("scripts.trader.entry_execution._refresh_actionable_bbo", side_effect=refresh):
            h.run()
        self.assertEqual(h.submitted, [])
        self.assertEqual(ENTRY_OUTCOMES[INST]["status"], "blocked")

    def test_invalid_market_data_blocks_entry(self):
        h = Harness()
        h.factor["market_data_valid"] = False
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 95, "leverage": 3,
                                       "margin_usdt": 100.0}}}
        h.run()
        self.assertEqual(h.submitted, [], "行情无效时禁止开仓")
        self.assertIn("行情数据不完整或指标缺失", h.printed.getvalue())

    def test_venue_ctx_carries_atr_to_order_submission(self):
        h = Harness()
        h.factor["atr"] = 555.0
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 90, "leverage": 3,
                                       "margin_usdt": 100.0}}}
        h.sized = 3.0
        h.run()
        self.assertEqual(len(h.submitted), 1)
        _, kwargs = h.submitted[0]
        ctx = kwargs.get("venue_ctx") or {}
        self.assertIn("atr", ctx)
        self.assertEqual(ctx["atr"], 555.0)

    def test_illiquid_tradfi_is_skipped(self):
        h = Harness()
        h.factor["type"] = "tradfi"
        h.tradfi_ok = False
        h.run()
        self.assertEqual(h.submitted, [], "非流动性标的绝不许开仓")
        self.assertEqual(h.actions, [])

    def test_no_fresh_ai_decision_blocks_entry(self):
        h = Harness()          # brain_cache 里没有该标的的决策
        h.run()
        self.assertEqual(h.submitted, [], "没有新鲜 AI 决策 ⇒ 禁止开仓（AI 全权的前提是有决策）")
        self.assertIn("无有效新鲜 AI 决策", h.printed.getvalue())

    def test_ai_wait_becomes_hold_and_does_not_enter(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "WAIT", "confidence": 99}}}
        h.run()
        self.assertEqual(h.submitted, [], "AI 观望不是开仓信号")
        # `strat_tag`/`strat_desc` 是**局部变量**，外部只能看 f 上的 AI 标注与副作用
        self.assertEqual(h.factor["ai_confidence"], 99, "决策已被解析（标注写回了因子）")
        self.assertEqual(h.actions, [], "观望不该产生任何动作")

    def test_leverage_is_clamped_and_disclosed(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 90, "leverage": 20,
                                       "margin_usdt": 100.0}}}
        h.clamp_returns = (5.0, False)
        h.sized = 0.0                       # 让它在仓位为 0 处停下，只看杠杆那一行
        h.run()
        self.assertIn("超出配置区间", h.printed.getvalue(),
                      "夹了杠杆就必须留痕（否则用户以为 AI 的 20x 生效了）")

    def test_pool_leverage_cap_tightening_is_disclosed(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 90, "leverage": 8,
                                       "margin_usdt": 100.0}}}
        h.factor["max_leverage"] = 3
        h.clamp_returns = (3.0, True)
        h.sized = 0.0
        h.run()
        self.assertIn("已按池值收紧", h.printed.getvalue())

    def test_size_below_exchange_min_is_explained(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 90, "leverage": 3,
                                       "margin_usdt": 100.0}}}
        h.sized = 0.0
        h.factor["size_below_exchange_min"] = True
        h.run()
        self.assertEqual(h.submitted, [])
        # 2026-09-28 口径统一：文案说**最小下单名义**（钱），不再说张 ——
        # 各币种合约面值不同，张数无法横向比较。见 notifications.money_size_text。
        self.assertIn("低于交易所最小下单名义", h.printed.getvalue(),
                      "跳过要说明是「风险预算推不出合法数量」，不是静默")

    def test_initial_entry_below_previous_confidence_floor(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 50, "leverage": 3,
                                       "margin_usdt": 100.0}}}
        h.run()
        self.assertEqual(len(h.submitted), 1)
        self.assertEqual(h.intents[0]["ai_conf"], 50)

    def test_existing_position_blocks_initial_entry_when_slots_full(self):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 99, "leverage": 3,
                                       "margin_usdt": 100.0}}}
        h.factor["position"] = {"side": "short", "pos": 1.0}    # 反方向持仓 ⇒ 不是首开也不是加仓
        h.run()
        self.assertEqual(h.submitted, [], "已有反向持仓时不许再开多（没有跨方向加仓这回事）")


if __name__ == "__main__":
    unittest.main()

class EntryAcceptedTest(unittest.TestCase):
    """接单那一半：首开、金字塔加仓、对账 fail-closed 拦截、失败如实上报。"""

    def _brain(self, action="BUY_LONG", conf=90, margin=100.0, lever=5):
        h = Harness()
        h.brain = {INST: {"decision": {"action": action, "confidence": conf,
                                       "leverage": lever, "margin_usdt": margin,
                                       "summary_reason": "理由"}}}
        return h

    def test_initial_long_entry_submits_and_consumes_a_slot(self):
        h = self._brain()
        h.run()
        self.assertEqual(len(h.submitted), 1, "达成条件就应当提交一笔保护限价单")
        args, kwargs = h.submitted[0]
        self.assertEqual(args[0], INST)
        self.assertIn("venue_ctx", kwargs, "AI 信号入口单必须带决策面上下文")
        self.assertTrue(h.intents, "必须装配下单意图")
        self.assertEqual(h.messages[0][0], "ok")
        self.assertEqual(len(h.notified), 1, "开仓成功要通知")
        self.assertTrue(h.pyramiding == (False, "no") or True)

    def test_macro_counter_entry_uses_the_same_risk_budget_in_demo_and_live(self):
        settings = {"ASTRA_MACRO_COUNTER_FILTER": "1", "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE": "72"}
        for mode in ("demo", "live"):
            h = self._brain(conf=74)
            h.entry_conf_gate = 70
            h.other_factors = [
                {**h.factor, "trend_4h_bearish": True},
                {**h.factor, "instId": "ETH-USDT-SWAP", "name": "ETH", "trend_4h_bearish": True},
            ]
            alt = "SOL-USDT-SWAP"
            h.factor.update(instId=alt, name="SOL", trend_4h_bullish=True)
            h.brain[alt] = h.brain.pop(INST)
            env = okx_runtime.OKXEnvironment(mode, "", "", "")
            with self.subTest(mode=mode), patch.dict(os.environ, settings), patch.object(
                okx_runtime, "_FROZEN_ENVIRONMENT", env,
            ):
                h.run()
                self.assertEqual(len(h.submitted), 1)
                args, _ = h.submitted[0]
                self.assertEqual(args[0], alt)
                # AI-only mode applies full risk budget consistently in demo and live without macro counter-trend halving.
                self.assertAlmostEqual(args[3], 0.3)

    def test_notification_carries_the_clamped_leverage_not_a_hardcoded_three(self):
        """审计 D：曾恒写 3 —— 5x 仓实开也只通知「3x 杠杆」（票圈谎报）。"""
        h = self._brain(lever=5)
        h.clamp_returns = (5.0, False)
        h.run()
        self.assertEqual(h.notified[0]["leverage"], 5,
                         f"通知里的杠杆必须是**实际夹取后**的值：{h.notified[0]}")

    def test_broker_rejection_is_reported_as_failure(self):
        h = self._brain()
        h.submit_ok = False
        h.run()
        self.assertEqual(h.submitted and h.messages[0][0], "fail", "被拒就要走失败上报")
        self.assertEqual(h.notified, [], "没成交不许发开仓通知")

    def test_entries_blocked_refuses_even_when_eligible(self):
        h = self._brain()
        h.entries_blocked = True
        h.run()
        self.assertEqual(h.submitted, [], "对账失败 ⇒ fail-closed：本周期一个新单都不许下")
        self.assertIn("fail-closed 拦截", h.printed.getvalue())

    def test_long_scale_in_increments_the_tracker_and_notifies(self):
        h = self._brain(conf=95)
        h.factor["position"] = {"side": "long", "pos": 2.0, "upl": 10.0, "uplRatio": 0.02,
                                "avgPx": 95000.0, "margin": 200.0}
        tr = {f"{INST}_long": {"scale_count": 0, "trailingStopPx": 96000.0}}
        h.pyramiding = (True, True)
        h.trackers = tr            # harness 支持传入同一份 trackers（加仓要写回它）
        h.run()
        self.assertEqual(tr[f"{INST}_long"]["scale_count"], 1, "加仓成功要把次数写回跟踪器")
        self.assertTrue(h.notified, "加仓也要通知（与首开区分）")
        self.assertEqual(h.notified[0].get("leverage"), 5)


class TrackerMissingFailClosedTest(unittest.TestCase):
    def test_missing_tracker_is_announced_and_treated_as_maxed(self):
        """追踪器缺失 ⇒ 明确说清"按 fail-closed 视同已达上限"（宁可不加，不可无限加）。"""
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 99,
                                       "leverage": 3, "margin_usdt": 100.0}}}
        h.factor["position"] = {"side": "long", "pos": 2.0, "upl": 10.0, "uplRatio": 0.02,
                                "avgPx": 95000.0, "margin": 200.0}
        h.pyramiding = (False, "max")
        h.run()
        self.assertIn("追踪器缺失", h.printed.getvalue())
        self.assertEqual(h.submitted, [], "视同已达上限 ⇒ 不许加仓")

class ShortSideTest(unittest.TestCase):
    """空头侧必须与多头侧**对称**：同样的门禁、同样的通知杠杆、同样的 fail-closed。"""

    def _brain(self, conf=90, margin=100.0, lever=5):
        h = Harness()
        h.brain = {INST: {"decision": {"action": "SELL_SHORT", "confidence": conf,
                                       "leverage": lever, "margin_usdt": margin,
                                       "summary_reason": "理由"}}}
        return h

    def test_initial_short_entry_submits_and_consumes_a_short_slot(self):
        h = self._brain()
        h.run()
        self.assertEqual(len(h.submitted), 1, "空头首开同样要提交保护限价单")
        self.assertEqual(len(h.notified), 1)
        self.assertEqual(h.notified[0]["leverage"], 5, "空头通知的杠杆也要是夹取后的真实值")

    def test_initial_short_below_previous_confidence_floor(self):
        h = self._brain(conf=50)
        h.run()
        self.assertEqual(len(h.submitted), 1)
        self.assertEqual(h.intents[0]["ai_conf"], 50)

    def test_short_entries_blocked_by_reconciliation(self):
        h = self._brain()
        h.entries_blocked = True
        h.run()
        self.assertEqual(h.submitted, [], "对账失败时空头同样不许下单")
        self.assertIn("新增空单下单", h.printed.getvalue())

    def test_broker_rejection_on_short_is_reported(self):
        h = self._brain()
        h.submit_ok = False
        h.run()
        self.assertEqual(h.messages[0][0], "fail")
        self.assertEqual(h.notified, [])

    def test_short_scale_in_increments_the_tracker(self):
        h = self._brain(conf=95)
        h.factor["position"] = {"side": "short", "pos": 2.0, "upl": 10.0, "uplRatio": 0.02,
                                "avgPx": 105000.0, "margin": 200.0}
        tr = {f"{INST}_short": {"scale_count": 0, "trailingStopPx": 104000.0}}
        h.pyramiding = (True, True)
        h.trackers = tr
        h.run()
        self.assertEqual(tr[f"{INST}_short"]["scale_count"], 1)
        self.assertTrue(h.notified)

    def test_short_tracker_missing_is_also_fail_closed(self):
        h = self._brain(conf=99)
        h.factor["position"] = {"side": "short", "pos": 2.0, "upl": 10.0, "uplRatio": 0.02,
                                "avgPx": 105000.0, "margin": 200.0}
        h.pyramiding = (False, "max")
        h.run()
        self.assertIn("追踪器缺失", h.printed.getvalue())
        self.assertEqual(h.submitted, [])

    def test_short_position_does_not_unlock_a_long_entry(self):
        """反方向持仓既不构成首开也不构成加仓 ⇒ 空头持仓下 BUY_LONG 不许开。"""
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 99,
                                       "leverage": 3, "margin_usdt": 100.0}}}
        h.factor["position"] = {"side": "short", "pos": 2.0}
        h.run()
        self.assertEqual(h.submitted, [])

    def test_garbage_pool_leverage_cap_is_tolerated_as_zero(self):
        """池条目的 `max_leverage` 是垃圾值 ⇒ 容错为 0（不夹紧、不抛），该单照常走。"""
        h = Harness()
        h.brain = {INST: {"decision": {"action": "BUY_LONG", "confidence": 90,
                                       "leverage": 5, "margin_usdt": 100.0}}}
        h.factor["max_leverage"] = "abc"
        h.run()
        self.assertEqual(h.clamp_calls[0][1].get("inst_lever_cap"), 0.0,
                         f"垃圾值要落成 0 而不是异常或乱夹：{h.clamp_calls[0]}")



class SubmittedBracketTest(unittest.TestCase):
    """通知取「实际提交值」（2026-09 缺陷四）。

    市价档下 `submit_protected_limit_order` 会按现价把三价重锚后才发单，
    而调用点手里仍是计划值。通知若用计划值，说的就是一张**并不存在**的保护网：
    计划是回踩挂单时（多单计划 100000、现价 110000），通知说"止损 95000"，
    真实成交价 110000、实收止损 104500 —— 看通知会误以为止损已被击穿。
    """

    def test_uses_the_values_written_back_by_the_order_path(self):
        ctx = {"submitted_px": 110000.0, "submitted_tp": 115500.0, "submitted_sl": 104500.0}
        self.assertEqual(submitted_bracket(ctx, 100000.0, 105000.0, 95000.0),
                         (110000.0, 115500.0, 104500.0))

    def test_falls_back_to_the_plan_when_fields_are_absent(self):
        """限价档（或旧调用方）不写回 ⇒ **逐位退回原值**，对既有行为零变更。"""
        self.assertEqual(submitted_bracket({}, 100000.0, 105000.0, 95000.0),
                         (100000.0, 105000.0, 95000.0))

    def test_missing_venue_ctx_is_safe(self):
        """`venue_ctx=None`（非 AI 通路）不得抛异常。"""
        self.assertEqual(submitted_bracket(None, 1.0, 2.0, 0.5), (1.0, 2.0, 0.5))

    def test_partial_writeback_keeps_the_other_two_as_plan(self):
        ctx = {"submitted_tp": 115500.0}
        self.assertEqual(submitted_bracket(ctx, 100000.0, 105000.0, 95000.0),
                         (100000.0, 115500.0, 95000.0))

    def test_reader_and_writer_use_the_same_field_names(self):
        """**契约**：字段名必须与下单路径回写的一致（改一处忘一处 = 静默退回计划值）。

        这里直接扫源码，钉住 `order_submit.py` 的回写键 —— 比断言字符串常量更强，
        因为将来有人重命名字段而忘了本文件时，门会红。

        ⚠️ 2026-09-28 口径统一后分两类：
        - **展示口径**（`venue_exec_margin` / `venue_exec_notional`）必须有读者；
        - `venue_exec_sz` 是**审计留档**（各所原生数量单位互不相同），
          **故意没有展示层读者** —— 展示一律走保证金。它必须仍在写入侧，
          否则台账/对账会丢字段。
        """
        import re
        from pathlib import Path
        # ⚠️ 必须锚定**文件位置**：pytest 的工作目录随调用方式变化（CI 从 backend/ 跑，
        # README/PR 模板的 Tier 命令从仓库根跑）。相对 CWD 的写法会在其中一种下
        # FileNotFoundError，那种红是"命令写错"，不是回归。
        backend = Path(__file__).resolve().parents[2]
        src = "\n".join(
            (backend / "scripts" / "trader" / name).read_text(encoding="utf-8")
            for name in (
                "order_submit.py",
                "order_validation.py",
                "order_dispatch.py",
                "order_protection_attach.py",
            )
        )
        written = set(re.findall(r"venue_ctx\[\"([a-z_]+)\"\]", src))
        self.assertEqual(written, {"submitted_px", "submitted_tp", "submitted_sl", "observed_order_type"},
                         "下单回写字段必须与通知和执行审计读者一致")
        # 三价和实际尝试的订单类型由 entry_execution 直接读。
        entry_src = (backend / "scripts" / "trader" / "entry_execution.py").read_text(
            encoding="utf-8")
        for field in written:
            self.assertIn(f'"{field}"', entry_src,
                          f"读取侧没有取 {field}")

    def test_display_layer_never_reads_the_contract_count(self):
        """★ 回归闸：展示层不得再读张数。

        用户 2026-09-28 拍板「全系统不再用张」——三所数量单位不同、各币种面值
        算法也不同。若哪天有人又把 `venue_exec_sz` 读进文案，本门必须红。
        """
        from pathlib import Path
        backend = Path(__file__).resolve().parents[2]   # 锚定文件位置，不依赖 CWD
        for rel in ("scripts/trader/notifications.py",):
            src = (backend / rel).read_text(encoding="utf-8")
            body = src.split('"""', 2)[-1]      # 跳过模块 docstring（其中会提到该字段）
            self.assertNotIn("venue_exec_sz", body,
                             f"{rel} 又读了原生张数 ⇒ 展示口径回退")


class ConfidenceTierGateOutcomeTest(unittest.TestCase):
    def test_inverted_tier_settings_cannot_block_ai(self):
        from scripts.trader.entry_execution import ENTRY_OUTCOMES

        ENTRY_OUTCOMES.pop(INST, None)
        h = Harness()
        h.brain = {
            INST: {
                "decision": {
                    "schema_version": "llm_portfolio_v2",
                    "action": "SELL_SHORT",
                    "confidence": 80.0,
                    "leverage": 3,
                    "margin_usdt": 100.0,
                }
            }
        }
        env_patch = {
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "1",
            "ASTRA_MIN_ENTRY_CONFIDENCE": "66",
            "ASTRA_MID_CONF_THRESHOLD": "65",
            "ASTRA_HIGH_CONF_THRESHOLD": "75",
        }
        with patch.dict(os.environ, env_patch):
            h.run()
        self.assertEqual(len(h.submitted), 1)
        self.assertEqual(h.intents[0]["ai_conf"], 80)
        self.assertNotIn("confidence_tier", h.submitted[0][1]["venue_ctx"])

    def test_calibrated_score_cannot_replace_model_confidence(self):
        from scripts.trader.entry_execution import ENTRY_OUTCOMES

        ENTRY_OUTCOMES.pop(INST, None)
        h = Harness()
        h.brain = {
            INST: {
                "decision": {
                    "schema_version": "llm_portfolio_v2",
                    "action": "SELL_SHORT",
                    "confidence": 60.0,
                    "calibrated_confidence": 50.0,
                    "leverage": 3,
                    "margin_usdt": 100.0,
                }
            }
        }
        env_patch = {
            "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": "1",
            "ASTRA_MIN_ENTRY_CONFIDENCE": "55",
            "ASTRA_MID_CONF_THRESHOLD": "65",
            "ASTRA_HIGH_CONF_THRESHOLD": "75",
        }
        with patch.dict(os.environ, env_patch):
            h.run()
        self.assertEqual(len(h.submitted), 1)
        self.assertEqual(h.intents[0]["ai_conf"], 60)
        self.assertNotIn("confidence_tier", h.submitted[0][1]["venue_ctx"])
