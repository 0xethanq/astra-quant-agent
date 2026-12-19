"""Best-effort model-call telemetry; never stores prompt or response content."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import time
from typing import Any

from astra_backend.logging_setup import get_stdout_logger
from astra_gateway.publisher import DB_PATH
from astra_gateway.store import GatewayStore

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

STORE_TZ = timezone.utc
BJ_TZ = timezone(timedelta(hours=8))


class ModelCallTelemetry:
    def __init__(self, caller: str, model: str, reasoning_effort: str, system_prompt: str, user_prompt: str):
        self.caller = caller
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.input_chars = len(system_prompt) + len(user_prompt)
        fingerprint_source = f"{system_prompt}\0{user_prompt}".encode("utf-8")
        self.prompt_fingerprint = hashlib.sha256(fingerprint_source).hexdigest()[:16]
        self.started_at = datetime.now(STORE_TZ).strftime("%Y-%m-%d %H:%M:%SZ")
        self.started = time.monotonic()

    def finish(self, status: str, response: dict[str, Any] | None = None, output_chars: int = 0, error: Exception | None = None) -> None:
        usage = (response or {}).get("usage", {}) if isinstance(response, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        input_tokens = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        output_tokens = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        total_tokens = usage.get("total_tokens") or (input_tokens + output_tokens)

        # 深度提取思维链推理 Token（OpenAI o1/o3, DeepSeek-R1, Gemini 2.5/3.x Thinking）
        reasoning_raw = (
            usage.get("reasoning_tokens")
            or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            or (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        )
        try:
            reasoning_tokens = int(reasoning_raw) if reasoning_raw is not None else 0
        except (TypeError, ValueError):
            reasoning_tokens = 0

        # 深度提取缓存 Token（顶层 cached_tokens、OpenAI prompt_tokens_details、Gemini input_tokens_details）
        cached_raw = (
            usage.get("cached_tokens")
            or (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            or (usage.get("input_tokens_details") or {}).get("cached_tokens")
        )
        # 缓存状态三态判定：hit（cached>0）/ miss（显式上报 0）/ unreported（响应未携带缓存字段）
        cache_reported = bool(usage.get("cache_reported")) or cached_raw is not None
        try:
            cached_tokens = int(cached_raw) if cached_raw is not None else 0
        except (TypeError, ValueError):
            cached_tokens = 0
        if status != "success":
            cache_status = ""
        elif not cache_reported:
            cache_status = "unreported"
        elif cached_tokens > 0:
            cache_status = "hit"
        else:
            cache_status = "miss"
        # 只留 usage 的**顶层键名**（诊断上游到底报了什么），绝不落任何内容。
        usage_keys = ",".join(sorted(str(key) for key in usage.keys()))[:200]

        record = {
            "caller": self.caller,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "status": status,
            "started_at": self.started_at,
            "duration_ms": max(0, round((time.monotonic() - self.started) * 1000)),
            "input_chars": self.input_chars,
            "output_chars": output_chars,
            "prompt_fingerprint": self.prompt_fingerprint,
            "prompt_transport": "python-direct",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "total_tokens": total_tokens,
            "cached_tokens": cached_tokens,
            "cache_status": cache_status,
            "usage_keys": usage_keys,
            "error_type": type(error).__name__ if error else "",
        }

        # 实时打印：命中 / 上报未命中 / 上游未上报，三态分开，不再出现伪 0
        if cache_status == "hit" and input_tokens:
            cache_rate = round(cached_tokens / input_tokens * 100, 1)
            _out_log.info(
                "[LLM Telemetry] 🎯 命中前缀缓存: %s tokens (%s%% | %s | %s)",
                cached_tokens,
                cache_rate,
                self.caller,
                self.model,
            )
        elif cache_status == "miss" and input_tokens:
            _out_log.info(
                "[LLM Telemetry] ⏱️ 上游上报未命中 | 输入: %s tokens (缓存: 0) | 输出: %s tokens | 耗时: %sms | %s",
                input_tokens,
                output_tokens,
                record["duration_ms"],
                self.model,
            )
        elif cache_status == "unreported" and input_tokens:
            _out_log.info(
                "[LLM Telemetry] ℹ️ 上游未上报缓存指标（当前路由不返回缓存字段） | 输入: %s tokens | 输出: %s tokens | 耗时: %sms | %s",
                input_tokens,
                output_tokens,
                record["duration_ms"],
                self.model,
            )
        elif input_tokens:
            _out_log.info(
                "[LLM Telemetry] ℹ️ 调用完成 | 输入: %s tokens | 输出: %s tokens | 耗时: %sms | %s",
                input_tokens,
                output_tokens,
                record["duration_ms"],
                self.model,
            )
        if isinstance(usage.get("truncated"), bool) and usage["truncated"]:
            _out_log.warning(
                "[LLM Telemetry] ⚠️ 响应被截断（finish/status 非完成态）| %s | %s | usage_keys=%s",
                self.caller,
                self.model,
                usage_keys,
            )

        # 记录最近一次真实调用时间（诊断用）：预热策略已改为默认 off / jit 按槽位触发，
        # 不再依赖这个计时器，但它仍能回答"上次真调用是多久之前"。
        try:
            from astra_gateway import cache_warmer
            cache_warmer._last_warmup_time = time.time()
        except Exception as exc:
            _logger.debug("Skipped updating cache_warmer._last_warmup_time: %s", exc)

        try:
            GatewayStore(DB_PATH).record_model_call(record)
        except Exception as exc:
            _logger.debug("Skipped recording model_call telemetry: %s", exc)
