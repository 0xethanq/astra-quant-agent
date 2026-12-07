"""主脑批次的 LLM 派发与决策落盘（brain/dispatch.py）收口 —— 第 312 刀。

本模块是 `execute_batch_ai_brain_cycle` 的**尾块**（173 行 `try`，纯搬家）：
LLM 请求 → 决策归一 → 缓存/历史/持仓指令三份落盘 → 周期健康记录。
它的全部 37 个自由名都是 kw-only 入参（门面调用期解析），所以本刀全部走注入，
不碰任何真实网络或磁盘。

## 本刀曾捕获并已在 v8.9.1 修复的生产缺陷

详见 `CouncilSuccessPathBugTests` —— 投委会**开启且辩论成功**时，此前 `content` 变量未被赋值，
导致第 250 行 `output_chars=len(content)` 触发 `UnboundLocalError`。现已在派发前置空并在
委员会返回 `brain_output` 时序列化填充 `content`，确保返回缓存且周期健康记为 `ok`。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import astra_backend.council_manager as council_manager  # noqa: E402
import astra_backend.file_locks as file_locks  # noqa: E402
from scripts.brain import dispatch  # noqa: E402
from scripts.factors.range_repricing import BAR_MS  # noqa: E402
from scripts.evolution.review_context import repair_json_object  # noqa: E402


class _Telemetry:
    def __init__(self):
        self.calls: list = []

    def finish(self, *args, **kwargs):
        self.calls.append((args, kwargs))


class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _no_lock(path):
    yield


def _plan(**fields):
    return {"schema_version": "llm_portfolio_v2", "decisions": {}, **fields}


_WAIT_RESPONSE = json.dumps(_plan())


class _Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.paths = {"cache": str(self.root / "cache.json"),
                      "history": str(self.root / "history.json"),
                      "pos": str(self.root / "pos_mgmt.json")}
        self.written: dict = {}
        self.health: list = []
        self.cancels: list = []
        self.normalized: list = []
        self.locked: list = []
        self.telemetry = _Telemetry()
        self.brain_output = _plan(macro_assessment="宏观中性震荡")
        self.council_cfg = {"enabled": False}
        self.council_result = None
        self.council_error = None
        self.debate_fn = None
        self.llm_result = (_WAIT_RESPONSE, None, {"total_tokens": 7}, None)

    # ---- 注入面 -----------------------------------------------------------
    def _atomic_write(self, path, payload):
        self.written[str(path)] = payload

    def _normalize(self, lst, active_inst_ids, safe_float=None):
        self.normalized.append((lst, active_inst_ids))
        return list(lst)

    def _health(self, *args):
        self.health.append(args)

    def _cancel(self, lst):
        self.cancels.append(lst)

    def _lock(self, path):
        self.locked.append(str(path))
        return _no_lock(path)

    def _debate(self, **kwargs):
        # 用例可通过 `debate_fn=` 注入自己的替身（**不能**在外面再 patch ——
        # `_patch_council` 会盖掉它，`patch.start()` 后启动的赢）
        if self.debate_fn is not None:
            return self.debate_fn(**kwargs)
        if self.council_error is not None:
            raise self.council_error
        return self.council_result

    def _llm(self, **kwargs):
        self.llm_kwargs = kwargs
        return self.llm_result

    def _patch_council(self):
        stack = [
            patch.object(council_manager, "load_council_config", lambda: dict(self.council_cfg)),
            patch.object(council_manager, "execute_council_debate", self._debate),
            patch.object(file_locks, "file_lock", self._lock),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    _HARNESS_FIELDS = ("brain_output", "council_cfg", "council_result", "council_error",
                       "llm_result", "debate_fn")

    def _run(self, **over):
        # 先摘掉 harness 级字段（它们不是被测算函数的参数）——
        # 直接混进去会 `TypeError: unexpected keyword argument`
        for field in self._HARNESS_FIELDS:
            if field in over:
                setattr(self, field, over.pop(field))
        self._patch_council()
        kw = {
            "AI_DECISION_CACHE_FILE": self.paths["cache"],
            "AI_DECISION_HISTORY_FILE": self.paths["history"],
            "AI_POSITION_MANAGEMENT_FILE": self.paths["pos"],
            "Any": object, "Dict": dict,
            "_build_effective_prompt_text": lambda **k: "FULL_PROMPT",
            "_build_history_record": lambda **k: {"history": True, "kw": k},
            "_normalize_position_management": self._normalize,
            "_record_cycle_health": self._health,
            "active_inst_ids": {"BTC-USDT-SWAP"}, "active_position_sides": {},
            "api_format": "openai", "api_key": "SECRET",
            "assemble_decision_cache": lambda **k: {"assembled": True, "kw": k},
            "atomic_write_json": self._atomic_write,
            "base_url": "https://api.example.com", "effective_system_prompt": "SYS",
            "effort": "high",
            "execute_brain_pending_cancels": self._cancel,
            "execute_llm_request": self._llm,
            "json": json, "model_name": "m1", "os": os, "packages": [],
            "policy_hash": "H", "policy_snapshot": {}, "policy_summary": "PS",
            "policy_version": "V", "prompt": "USER_PROMPT",
            "repair_json_object": repair_json_object, "runtime_context": {},
            "safe_float": lambda v: float(v or 0), "telemetry": self.telemetry,
            "thinking_timeout": 30.0, "time": time, "time_str": "T",
            "urllib": urllib,
        }
        if "llm_result" not in over and self.brain_output is not None:
            self.llm_result = (json.dumps(_plan(**self.brain_output)), None,
                               {"total_tokens": 7}, None)
        kw.update(over)
        self.kw = kw
        return dispatch.dispatch_llm_and_persist_decisions(**kw)


class CrossCycleEntryWatchTests(_Harness):
    def test_wait_persists_both_sides_then_only_confirmed_side_can_open(self):
        inst_id = "BTC-USDT-SWAP"
        start = 100 * BAR_MS
        ctx = {"account_key": "demo-account", "venue": "okx", "environment": "demo"}
        strategy = {"id": "strategy-1", "mode": "llm_portfolio_v2"}
        package = {"instId": inst_id, "price": 100, "data_quality": "valid"}
        long_watch = {
            "action": "BUY_LONG", "trigger_price": 104, "invalidation_price": 94,
            "entry_limit": 107, "ttl_bars": 2,
        }
        short_watch = {
            "action": "SELL_SHORT", "trigger_price": 96, "invalidation_price": 106,
            "entry_limit": 93, "ttl_bars": 2,
        }
        long_entry = {
            "action": "BUY_LONG", "confidence": 90, "playbook": "trend_continuation",
            "entry_price": 104, "stop_loss_price": 98, "take_profit_price": 118,
        }

        def run(decision, now_ms, current_package=package, **overrides):
            return self._run(
                brain_output=_plan(decisions={inst_id: decision}),
                time=SimpleNamespace(time=lambda: now_ms / 1000),
                runtime_context=ctx, strategy=overrides.get("strategy", strategy),
                packages=[current_package], active_inst_ids=set(),
                assemble_decision_cache=lambda **kw: {inst_id: {"decision": kw["decisions_dict"][inst_id]}},
                atomic_write_json=lambda path, value: Path(path).write_text(json.dumps(value), encoding="utf-8"),
            )[inst_id]

        with patch.object(dispatch, "_record_dispatch_trace", return_value=None):
            seed = run({"action": "WAIT", "entry_watches": [long_watch, short_watch]}, start + 1_000)
            self.assertEqual(len(seed["entry_watches"]["plans"]), 2)
            waiting = run(long_entry, start + 2_000)
            self.assertEqual(waiting["decision"]["action"], "WAIT")
            self.assertIn("waiting", self.llm_kwargs["messages"][1]["content"])

            confirmed = {**package, "price": 104.5, "entry_watch_closes": [(start, 104)]}
            active = run(long_entry, start + BAR_MS + 1_000, confirmed)
            guard = active["decision"]["entry_watch_guard"]
            self.assertEqual(guard["action"], "BUY_LONG")
            self.assertEqual(active["decision"]["execution_style"], "post_only_maker")
            self.assertEqual(guard["valid_until_ms"], start + 2 * BAR_MS)
            self.assertIn("ready", self.llm_kwargs["messages"][1]["content"])

            # The last candle is missing and a previous confirmation cannot stand in for it.
            missing = run(long_entry, start + 2 * BAR_MS + 1_000, confirmed)
            self.assertEqual(missing["decision"]["action"], "WAIT")
            self.assertIn("data_unavailable", self.llm_kwargs["messages"][1]["content"])

            breakdown = {
                **package, "price": 94.5, "entry_watch_closes": [(start, 104), (start + BAR_MS, 94)],
            }
            short_entry = {
                **long_entry, "action": "SELL_SHORT",
                "entry_price": 94, "stop_loss_price": 101, "take_profit_price": 80,
            }
            flipped = run(short_entry, start + 2 * BAR_MS + 1_500, breakdown)
            self.assertEqual(flipped["decision"]["action"], "SELL_SHORT")
            self.assertEqual(flipped["decision"]["entry_watch_guard"]["action"], "SELL_SHORT")
            self.assertEqual(len(flipped["entry_watches"]["plans"]), 1)

            # One account can switch pinned strategy without inheriting the old version's watches.
            other = run(long_entry, start + 2 * BAR_MS + 2_000, confirmed, strategy={**strategy, "id": "strategy-2"})
            self.assertEqual(other["decision"]["action"], "BUY_LONG")
            self.assertNotIn("entry_watch_guard", other["decision"])

            next_setup = start + 5 * BAR_MS
            run({"action": "WAIT", "entry_watches": [long_watch]}, next_setup + 1_000)
            stopped_ms = next_setup + 2_000
            (self.root / "stop_cooldown.json").write_text(json.dumps({
                f"{inst_id}_long": {
                    "ts": stopped_ms // 1000, "reason": "硬止损", "environment": "demo",
                    "account": "demo-account",
                },
            }), encoding="utf-8")
            old_signal = {**confirmed, "entry_watch_closes": [(next_setup, 104)]}
            blocked = run(long_entry, next_setup + BAR_MS + 1_000, old_signal)
            self.assertEqual(blocked["decision"]["gate_reason"], "entry_watch_reentry_needs_fresh_close")
            self.assertIn("stopped_ms", self.llm_kwargs["messages"][1]["content"])

            run({"action": "WAIT", "entry_watches": [long_watch]}, next_setup + BAR_MS + 2_000)
            still_waiting = run(long_entry, next_setup + BAR_MS + 3_000, old_signal)
            self.assertEqual(still_waiting["decision"]["action"], "WAIT")
            fresh_signal = {**confirmed, "entry_watch_closes": [(next_setup + BAR_MS, 104)]}
            reentry = run(long_entry, next_setup + 2 * BAR_MS + 1_000, fresh_signal)
            self.assertEqual(reentry["decision"]["action"], "BUY_LONG")
            self.assertGreater(reentry["decision"]["entry_watch_guard"]["created_ms"], stopped_ms)


class MalformedJsonRecoveryTests(_Harness, unittest.TestCase):
    """容错解析（2026-09-30）：一枚裸换行不该让**整个交易周期**停摆。

    修复前：`json.loads` 抛 ⇒ 外层 except ⇒ `_record_cycle_health("failed")` + 返回 None
    ⇒ 本轮**没有任何决策**（不做任何持仓调整/开仓裁决）。
    修复后：格式类错误就地修复并照常决策；**真坏**仍然 fail-closed 记录失败。

    ## 两个"会让用例变成摆设"的坑（都实测踩过，故写进注释）

    1. **必须同时传 `brain_output=None`**：`_run` 的条件是
       `if "llm_result" not in over and self.brain_output is not None:` —— 只传
       `llm_result=` 时它被 pop 走了，条件反而成立，`self.llm_result` 被
       `json.dumps(brain_output)` **静默覆盖成合法 JSON**；
    2. **裸控制字符不能在源码里写成 `\\n`**：`"...\\n..."` 是**合法 JSON 转义**，
       那样 `json.loads` 本来就成功，用例根本不触发修复路径。
       故下面的载荷用 `RAW_NEWLINE` 常量显式构造，并当场断言它确实**不是**合法 JSON。
    """

    #: 真实的裸换行（不是 `\n` 这个两字符转义）—— 正是生产日志里那种坏输出。
    RAW_NEWLINE = chr(10)

    def _assert_payload_is_genuinely_broken(self, payload: str) -> None:
        """自检：载荷必须真的让 `json.loads` 失败，否则本组用例又在空转。"""
        with self.assertRaises(ValueError, msg=f"载荷其实是合法 JSON，用例会空转: {payload!r}"):
            json.loads(payload.strip())

    def test_a_raw_control_char_no_longer_kills_the_whole_cycle(self):
        payload = '{"schema_version": "llm_portfolio_v2", "macro_assessment": "第一行' + self.RAW_NEWLINE + '第二行", "decisions": {}}'
        self._assert_payload_is_genuinely_broken(payload)
        out = self._run(brain_output=None,
                        llm_result=(payload, None, {"total_tokens": 7}, None))
        self.assertIsNotNone(out, "裸控制字符不应再让本轮返回 None")
        self.assertTrue(out["assembled"])
        self.assertNotIn("failed", [h[0] for h in self.health], f"不该记成周期失败: {self.health}")
        self.assertIn("ok", [h[0] for h in self.health], "应当记录为正常周期")

    def test_trailing_commas_and_prose_wrapping_are_recovered(self):
        payload = '好的，结论如下：' + self.RAW_NEWLINE + '{"schema_version": "llm_portfolio_v2", "macro_assessment": "中性", "decisions": {},}'
        self._assert_payload_is_genuinely_broken(payload)
        out = self._run(brain_output=None,
                        llm_result=(payload, None, {"total_tokens": 7}, None))
        self.assertIsNotNone(out)
        self.assertNotIn("failed", [h[0] for h in self.health])

    def test_genuinely_broken_json_still_fails_closed(self):
        """★ 反向牙齿：真坏必须仍然返回 None 并记录失败（行为与修复前一致）。"""
        payload = "not json at all"
        self._assert_payload_is_genuinely_broken(payload)
        out = self._run(brain_output=None, llm_result=(payload, None, {"total_tokens": 7}, None))
        self.assertIsNone(out, "真坏 JSON 不得被「修」成成功")
        self.assertEqual([h[0] for h in self.health], ["failed"], "必须记录周期失败且不记成功")


class CouncilDisabledTests(_Harness, unittest.TestCase):
    def test_default_status_says_the_backend_switch_is_off(self):
        out = self._run()
        self.assertTrue(out["assembled"])
        self.assertFalse(out["kw"]["council_status"]["ran"])

    def test_council_off_records_an_explicit_reason(self):
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        self._run(assemble_decision_cache=assemble)
        status = captured["council_status"]
        self.assertFalse(status["ran"])
        self.assertIn("未启用", status["reason"])
        self.assertIn("投委会开关关闭", status["reason"])

    def test_council_off_never_calls_the_debate(self):
        calls = []
        self._run(debate_fn=lambda **k: calls.append(k))
        self.assertEqual(calls, [])

    def test_unreachable_council_module_degrades_to_off(self):
        with patch.dict(sys.modules, {"astra_backend.council_manager": None}):
            out = self._run()
        self.assertEqual(out["kw"]["council_status"]["ran"], False)


class CouncilEnabledTests(_Harness, unittest.TestCase):
    def test_successful_debate_reports_transparency_metrics(self):
        self.council_cfg = {"enabled": True, "timeout_seconds": 120}
        self.council_result = (_plan(macro_assessment="M"),
                               {"total_duration_ms": 1234, "consensus_mode": "majority",
                                "advisors": {"a": {"status": "ok"}, "b": {"status": "ok"},
                                             "c": {"status": "error"}}})
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        self._run(assemble_decision_cache=assemble)
        status = captured["council_status"]
        self.assertTrue(status["ran"])
        self.assertEqual(status["duration_ms"], 1234)
        self.assertEqual(status["consensus_mode"], "majority")
        # 参谋计数：只有 status != "error" 的 dict 才算有效
        self.assertEqual(status["advisors_ok"], 2)
        self.assertEqual(status["advisors_total"], 3)

    def test_debate_timeout_is_taken_from_the_config(self):
        self.council_cfg = {"enabled": True, "timeout_seconds": 77}
        self.council_result = (_plan(), {"total_duration_ms": 1})
        seen = {}

        def debate(**kw):
            seen.update(kw)
            return self.council_result
        self._run(debate_fn=debate)
        self.assertEqual(seen["timeout"], 77.0)

    def test_missing_timeout_falls_back_to_240_seconds(self):
        self.council_cfg = {"enabled": True}
        self.council_result = (_plan(), {"total_duration_ms": 1})
        seen = {}

        def debate(**kw):
            seen.update(kw)
            return self.council_result
        self._run(debate_fn=debate)
        self.assertEqual(seen["timeout"], 240.0)

    def test_runtime_context_and_prompts_are_forwarded_to_the_desk_prompts(self):
        # 审计 P1-4d：席位提示词的占位符此前从不渲染 ⇒ 必须把运行上下文交进去
        self.council_cfg = {"enabled": True}
        self.council_result = (_plan(), {"total_duration_ms": 1})
        seen = {}

        def debate(**kw):
            seen.update(kw)
            return self.council_result
        self._run(debate_fn=debate, runtime_context={"account_balance": "100 USDT"})
        self.assertEqual(seen["market_prompt"], "USER_PROMPT")
        self.assertTrue(seen["original_system_prompt"].startswith("SYS"))
        self.assertIn("PortfolioPlanV2", seen["original_system_prompt"])
        self.assertTrue(seen["portfolio_v2"])
        self.assertEqual(seen["runtime_context"], {"account_balance": "100 USDT"})

    def test_failed_debate_degrades_to_single_model_with_the_reason_recorded(self):
        self.council_cfg = {"enabled": True}
        self.council_error = RuntimeError("仲裁超时")
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        # 降级后走单模型路径 ⇒ 必须让 execute_llm_request 可用
        self._run(assemble_decision_cache=assemble)
        status = captured["council_status"]
        self.assertFalse(status["ran"])
        self.assertIn("RuntimeError", status["reason"])
        self.assertIn("仲裁超时", status["reason"])

    def test_failed_debate_reason_is_truncated_to_300_chars(self):
        self.council_cfg = {"enabled": True}
        self.council_error = RuntimeError("x" * 500)
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        self._run(assemble_decision_cache=assemble)
        reason = captured["council_status"]["reason"]
        self.assertLessEqual(len(reason) - len("RuntimeError: "), 300)

    def test_debate_returning_none_falls_back_to_single_model(self):
        self.council_cfg = {"enabled": True}
        self.council_result = (None, {"total_duration_ms": 1})
        seen = []
        self._run(execute_llm_request=lambda **k: seen.append(k) or self.llm_result)
        self.assertEqual(len(seen), 1, "brain_output 为 None ⇒ 必须走单模型")


class LlmRequestTests(_Harness, unittest.TestCase):
    def test_injected_request_helper_is_preferred(self):
        called = []

        def llm(**kw):
            called.append(kw)
            return (_WAIT_RESPONSE, None, {"total_tokens": 5}, None)
        out = self._run(execute_llm_request=llm)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["model"], "m1")
        self.assertEqual(called[0]["api_format"], "openai")
        self.assertEqual(called[0]["reasoning_effort"], "high")
        self.assertEqual(called[0]["response_format"]["type"], "json_schema")
        self.assertEqual(called[0]["response_format"]["json_schema"]["name"], "portfolio_plan_v2")
        self.assertEqual([m["role"] for m in called[0]["messages"]], ["system", "user"])

    def test_raw_res_carries_the_usage_dict_when_one_was_returned(self):
        self._run()
        self.assertEqual(self.telemetry.calls[0][0], ("success", {"usage": {"total_tokens": 7}}))

    def test_non_dict_usage_leaves_raw_res_without_a_usage_key(self):
        self._run(execute_llm_request=lambda **k: (_WAIT_RESPONSE, None, None, None))
        self.assertEqual(self.telemetry.calls[0][0], ("success", {}))
        self.assertEqual(self.telemetry.calls[0][1]["output_chars"],
                         len(_WAIT_RESPONSE))

    def test_urllib_path_is_used_when_no_request_helper_is_available(self):
        seen = {}

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["headers"] = dict(req.headers)
            seen["data"] = json.loads(req.data.decode("utf-8"))
            seen["timeout"] = timeout
            return _Resp({"choices": [{"message": {"content": f"  {_WAIT_RESPONSE}  "}}]})

        with patch.object(urllib.request, "urlopen", opener):
            out = self._run(execute_llm_request=None)
        self.assertEqual(seen["url"], "https://api.example.com/chat/completions")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer SECRET")
        self.assertEqual(seen["timeout"], 30.0)
        self.assertIn("assembled", out)

    def test_reasoning_effort_is_omitted_for_none_and_auto(self):
        for effort in ("none", "auto"):
            with self.subTest(effort=effort):
                seen = {}

                def opener(req, timeout=None):
                    seen["data"] = json.loads(req.data.decode("utf-8"))
                    return _Resp({"choices": [{"message": {"content": "{}"}}]})
                with patch.object(urllib.request, "urlopen", opener):
                    self._run(execute_llm_request=None, effort=effort)
                self.assertNotIn("reasoning_effort", seen["data"])

    def test_reasoning_effort_is_included_for_a_real_effort(self):
        seen = {}

        def opener(req, timeout=None):
            seen["data"] = json.loads(req.data.decode("utf-8"))
            return _Resp({"choices": [{"message": {"content": "{}"}}]})
        with patch.object(urllib.request, "urlopen", opener):
            self._run(execute_llm_request=None, effort="medium")
        self.assertEqual(seen["data"]["reasoning_effort"], "medium")

    def test_markdown_fences_are_stripped(self):
        for wrapped in (f"```json\n{_WAIT_RESPONSE}\n```", f"```{_WAIT_RESPONSE}```", _WAIT_RESPONSE):
            with self.subTest(wrapped=wrapped):
                out = self._run(execute_llm_request=lambda **k: (
                    wrapped, None, {"total_tokens": 1}, None))
                self.assertEqual(out["kw"]["decisions_dict"], {})

    def test_non_object_root_is_rejected_and_becomes_a_failed_cycle(self):
        # `raise ValueError("LLM response root must be an object")` ⇒ 外层吞掉 ⇒ 返回 None
        self.assertIsNone(self._run(execute_llm_request=lambda **k: (
            "[1, 2, 3]", None, {"total_tokens": 1}, None)))
        self.assertEqual(self.telemetry.calls[0][0], ("failed",))

    def test_invalid_decision_shapes_fail_after_one_repair(self):
        calls = []
        response = json.dumps(_plan(decisions=["bad"], position_management="bad"))
        out = self._run(execute_llm_request=lambda **kw: (calls.append(kw) or response, None, {}, None))
        self.assertIsNone(out)
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.written)

    def test_legacy_plan_cannot_apply_pending_cancels(self):
        legacy = json.dumps({"decisions": {}, "pending_orders_management": [{"ordId": "old", "action": "CANCEL"}]})
        out = self._run(execute_llm_request=lambda **_: (legacy, None, {}, None))
        self.assertIsNone(out)
        self.assertFalse(self.cancels)
        self.assertFalse(self.written)

    def test_macro_summary_is_truncated_to_120(self):
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        self._run(brain_output={"decisions": {}, "macro_assessment": "长" * 400},
                  assemble_decision_cache=assemble)
        self.assertEqual(len(captured["macro_summary"]), 120)

    def test_default_macro_summary_is_used_when_absent(self):
        captured = {}

        def assemble(**kw):
            captured.update(kw)
            return {"ok": True}
        self._run(brain_output={"decisions": {}}, assemble_decision_cache=assemble)
        self.assertEqual(captured["macro_summary"], "宏观中性评估")

    def test_pending_cancels_run_only_for_a_list(self):
        self._run(brain_output={"decisions": {}, "pending_orders_management": [{"a": 1}]})
        self.assertEqual(self.cancels, [[{"a": 1}]])
        self.cancels.clear()
        self._run(brain_output={"decisions": {}, "pending_orders_management": "junk"})
        self.assertEqual(self.cancels, [])


class PersistenceTests(_Harness, unittest.TestCase):
    def test_cache_write_holds_the_cross_process_lock(self):
        # 审计③(2026-09-13)：整档覆盖必须与 trader 的读-改-写互斥
        self._run()
        self.assertEqual(self.locked, [self.paths["cache"]])
        self.assertIn(self.paths["cache"], self.written)

    def test_position_management_payload_shape(self):
        self._run()
        payload = self.written[self.paths["pos"]]
        self.assertEqual(payload["time_str"], "T")
        self.assertEqual(payload["policy_version"], "V")
        self.assertEqual(payload["policy_hash"], "H")
        self.assertEqual(payload["instructions"], [])
        self.assertIsInstance(payload["timestamp"], int)

    def test_history_entry_is_prepended_and_written(self):
        self._run()
        history = self.written[self.paths["history"]]
        self.assertEqual(len(history), 1)
        self.assertTrue(history[0]["history"])

    def test_history_is_capped_at_fifty_rounds(self):
        existing = [{"old": i} for i in range(80)]
        Path(self.paths["history"]).write_text(json.dumps(existing),
                                                             encoding="utf-8")
        self._run()
        history = self.written[self.paths["history"]]
        self.assertEqual(len(history), 50)
        self.assertTrue(history[0]["history"], "新记录必须在最前")

    def test_corrupt_history_file_is_treated_as_empty(self):
        Path(self.paths["history"]).write_text("{ not json", encoding="utf-8")
        self._run()
        self.assertEqual(len(self.written[self.paths["history"]]), 1)

    def test_full_prompt_text_is_built_from_the_injected_helper(self):
        seen = {}
        self._run(_build_effective_prompt_text=lambda **k: seen.update(k) or "FULL")
        self.assertTrue(seen["effective_system_prompt"].startswith("SYS"))
        self.assertIn("PortfolioPlanV2", seen["effective_system_prompt"])
        self.assertEqual(seen["prompt"], "USER_PROMPT")
        self.assertEqual(seen["policy_version"], "V")

    def test_history_record_receives_the_cache_and_packages(self):
        seen = {}
        self._run(_build_history_record=lambda **k: seen.update(k) or {"h": 1})
        self.assertIn("standard_cache", seen)
        self.assertIn("packages", seen)
        self.assertIn("council_status", seen)


class HealthAndReturnTests(_Harness, unittest.TestCase):
    def test_success_marks_health_ok_and_returns_the_cache(self):
        out = self._run()
        self.assertIn("assembled", out)
        self.assertEqual(self.health, [("ok",)])
        self.assertEqual(self.telemetry.calls[0][0],
                         ("success", {"usage": {"total_tokens": 7}}))
        self.assertIn("output_chars", self.telemetry.calls[0][1])

    def test_failure_marks_health_failed_with_the_message(self):
        def boom(**kw):
            raise RuntimeError("上游 500")
        out = self._run(execute_llm_request=boom)
        self.assertIsNone(out)
        self.assertEqual(self.health, [("failed", "上游 500")])
        self.assertEqual(self.telemetry.calls[0][0], ("failed",))
        self.assertIsInstance(self.telemetry.calls[0][1]["error"], RuntimeError)

    def test_any_exception_is_swallowed_into_a_none_return(self):
        # 该函数**从不抛**给调用方 —— 主脑批次失败不许把整轮交易循环打挂
        def boom(**kw):
            raise ValueError("whatever")
        self.assertIsNone(self._run(assemble_decision_cache=boom))

    def test_write_failure_also_returns_none(self):
        def boom(path, payload):
            raise OSError("disk full")
        self.assertIsNone(self._run(atomic_write_json=boom))
        self.assertEqual(self.health[0][0], "failed")


class CouncilSuccessPathBugTests(_Harness, unittest.TestCase):
    """v8.9.1 回归钉子：投委会开启且辩论成功时必须正常绑定 `content`、返回缓存并记录 ok。"""

    def _enable_council(self):
        self.council_cfg = {"enabled": True, "timeout_seconds": 60}
        self.council_result = (_plan(decisions={"BTC-USDT-SWAP": {"action": "WAIT"}},
                                     macro_assessment="由委员会给出"),
                               {"total_duration_ms": 42, "consensus_mode": "unanimous",
                                "advisors": {"a": {"status": "ok"}}})

    def test_council_success_returns_assembled_cache(self):
        self._enable_council()
        out = self._run()
        self.assertIsInstance(out, dict)
        self.assertTrue(out.get("assembled"))

    def test_council_success_is_recorded_as_ok_with_output_chars(self):
        self._enable_council()
        self._run()
        self.assertEqual(self.health, [("ok",)])
        self.assertEqual(len(self.telemetry.calls), 1)
        args, kwargs = self.telemetry.calls[0]
        self.assertEqual(args[0], "success")
        self.assertGreater(kwargs.get("output_chars", 0), 0)

    def test_the_cache_and_history_still_land_on_council_success(self):
        self._enable_council()
        self._run()
        self.assertIn(self.paths["cache"], self.written)
        self.assertIn(self.paths["pos"], self.written)
        self.assertIn(self.paths["history"], self.written)

    def test_the_single_model_path_is_unaffected(self):
        self.council_cfg = {"enabled": False}
        out = self._run()
        self.assertIn("assembled", out)
        self.assertEqual(self.health, [("ok",)])

    def test_content_is_initialized_before_single_model_guard(self):
        src = Path(dispatch.__file__).read_text(encoding="utf-8")
        self.assertIn("output_chars=len(content)", src)
        init_line = next(
            (i + 1 for i, line in enumerate(src.splitlines()) if line.strip() == 'content = ""'),
            None,
        )
        guard = next(i + 1 for i, line in enumerate(src.splitlines())
                     if "if brain_output is None:" in line)
        use = next(i + 1 for i, line in enumerate(src.splitlines())
                   if "output_chars=len(content)" in line)
        self.assertIsNotNone(init_line, "必须在单模型分支前预绑定 content")
        self.assertLess(init_line, guard)
        self.assertLess(guard, use)


if __name__ == "__main__":
    unittest.main()
