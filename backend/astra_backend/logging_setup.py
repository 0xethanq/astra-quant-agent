"""Structured logging, request-id context, and secret redaction for ASTRA backend."""
from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

from astra_backend.config import env_bool, env_str
from astra_backend.redact import mask

REQUEST_ID_VAR: ContextVar[str] = ContextVar("astra_request_id", default="")

_SECRET_PAIR_RE = re.compile(
    r'(?i)\b(api[_-]?key|secret[_-]?key|passphrase|password|session[_-]?token|'
    r'admin[_-]?token|setup[_-]?token|bot[_-]?token|client[_-]?secret|'
    r'access[_-]?token|x-astra-session|x-astra-admin-token)\b'
    r'(\s*[:=]\s*["\']?)([^\s"\',;}{]{6,})(["\']?)'
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_SK_KEY_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{10,})\b")
_WEBHOOK_KEY_RE = re.compile(r"(?i)(/api/webhooks/|hook/|key=)([A-Za-z0-9._-]{8,})")


def redact_sensitive_text(text: str) -> str:
    """Redact credentials, Bearer tokens, API keys, and webhook secrets from log strings."""
    if not text:
        return ""
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)}{mask(m.group(2))}", text)
    out = _SK_KEY_RE.sub(lambda m: mask(m.group(1)), out)
    out = _WEBHOOK_KEY_RE.sub(lambda m: f"{m.group(1)}{mask(m.group(2))}", out)
    out = _SECRET_PAIR_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{mask(m.group(3))}{m.group(4)}",
        out,
    )
    return out


class RedactingTextFormatter(logging.Formatter):
    """Human-readable log formatter with request_id injection and secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        req_id = REQUEST_ID_VAR.get() or "-"
        return f"[{req_id}] {redact_sensitive_text(rendered)}"


class RedactingJsonFormatter(logging.Formatter):
    """Single-line JSON log formatter with request_id injection and secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": REQUEST_ID_VAR.get() or "",
            "message": redact_sensitive_text(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact_sensitive_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    """Configure root logging once based on ASTRA_LOG_FORMAT and ASTRA_LOG_LEVEL."""
    root = logging.getLogger()
    fmt_kind = env_str("ASTRA_LOG_FORMAT", "text").strip().lower()
    level_name = env_str("ASTRA_LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)

    formatter: logging.Formatter = (
        RedactingJsonFormatter()
        if fmt_kind == "json"
        else RedactingTextFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )

    existing = [h for h in root.handlers if getattr(h, "_astra_managed", False)]
    if existing:
        for handler in existing:
            handler.setFormatter(formatter)
        root.setLevel(level)
        return

    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, "_astra_managed", True)
    handler.setFormatter(formatter)
    if not root.handlers:
        root.addHandler(handler)
    root.setLevel(level)


class _DynamicStdoutHandler(logging.Handler):
    """Write redacted log lines to current sys.stdout so redirect_stdout/daemon logs stay compatible."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = redact_sensitive_text(self.format(record))
            stream = sys.stdout
            if stream is not None:
                stream.write(msg + "\n")
        except Exception:
            self.handleError(record)


class _DynamicStderrHandler(logging.Handler):
    """Write redacted log lines to current sys.stderr so redirect_stderr callers capture alerts."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = redact_sensitive_text(self.format(record))
            stream = sys.stderr
            if stream is not None:
                stream.write(msg + "\n")
        except Exception:
            self.handleError(record)


def get_stdout_logger(name: str) -> logging.Logger:
    """Return a logger that emits redacted messages to current sys.stdout."""
    log = logging.getLogger(name)
    if not any(isinstance(h, _DynamicStdoutHandler) for h in log.handlers):
        handler = _DynamicStdoutHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def get_stderr_logger(name: str) -> logging.Logger:
    """Return a logger that emits redacted messages to current sys.stderr."""
    log = logging.getLogger(f"{name}.stderr")
    if not any(isinstance(h, _DynamicStderrHandler) for h in log.handlers):
        handler = _DynamicStderrHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def agent_debug_event(event: str, **fields: Any) -> None:
    """Emit structured local diagnostic log when ASTRA_AGENT_DEBUG_LOGS=1."""
    if not env_bool("ASTRA_AGENT_DEBUG_LOGS", False):
        return
    payload = {"event": event, "request_id": REQUEST_ID_VAR.get() or "", **fields}
    logging.getLogger("astra.agent_debug").info(
        "[agent-debug] %s",
        redact_sensitive_text(json.dumps(payload, ensure_ascii=False, default=str)),
    )
