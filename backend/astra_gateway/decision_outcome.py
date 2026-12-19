"""Cycle result carried separately from the trader process exit status."""
from __future__ import annotations

import json

from astra_backend.logging_setup import get_stdout_logger

PREFIX = "[trader decision] "
_out_log = get_stdout_logger(__name__)


def emit_decision_outcome(status: str, reason: str = "") -> None:
    _out_log.info("%s%s", PREFIX, json.dumps({"status": status, "reason": reason}, ensure_ascii=False))


def read_decision_outcome(detail: str) -> dict | None:
    for line in reversed(detail.splitlines()):
        if line.startswith(PREFIX):
            try:
                value = json.loads(line[len(PREFIX):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def model_failure_reason(error: str) -> str:
    message = str(error).lower()
    if any(token in message for token in ("insufficient credit", "insufficient_quota", "http 402", "余额不足")):
        return "model_credits_exhausted"
    if any(token in message for token in ("http 504", "http 524", "timeout", "超时", "截止时间")):
        return "model_timeout"
    if any(token in message for token in ("http 401", "http 403", "密钥未配置", "api key")):
        return "model_authentication"
    if any(token in message for token in ("invalid portfolioplanv2", "response root", "json")):
        return "invalid_plan"
    return "model_error"
