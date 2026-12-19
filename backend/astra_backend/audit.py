"""Append-only audit log for all authenticated admin actions."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
import logging

from astra_backend.config import env_path

_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
AUDIT_FILE = ROOT / "logs" / "astra_admin_audit.jsonl"


def _audit_file() -> Path:
    """在调用期解析审计日志路径，支持通过 `ASTRA_AUDIT_FILE` 环境变量覆盖默认位置。"""
    return env_path("ASTRA_AUDIT_FILE", AUDIT_FILE)


def record(action: str, status: str, detail: dict[str, Any] | None = None,
           ip: str | None = None, user_agent: str | None = None) -> None:
    """写入一条审计记录（包含客户端 `ip` 与 `user_agent` 来源追踪字段）。"""
    target = _audit_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    from astra_backend.time_utils import now_business
    now = now_business()
    payload = {
        "timestamp": now.isoformat(timespec="seconds"),
        "action": action,
        "status": status,
        "detail": detail or {},
    }
    if ip:
        payload["actor_ip"] = str(ip)[:64]
    if user_agent:
        payload["user_agent"] = str(user_agent)[:200]
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")


def recent(limit: int = 50) -> list[dict[str, Any]]:
    target = _audit_file()
    if not target.exists():
        return []
    lines = target.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)):]
    records: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return records
