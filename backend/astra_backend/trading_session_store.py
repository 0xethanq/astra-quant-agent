"""交易时段配置持久化（data/trading_session.json）：缺省或损坏时返回默认配置，写入采用原子替换；归一化与判定逻辑位于 scripts/trader/session.py。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from astra_backend.time_utils import DEFAULT_BUSINESS_TIMEZONE, get_business_timezone_name

ROOT = Path(__file__).resolve().parents[1]
TRADING_SESSION_FILE = ROOT / "data" / "trading_session.json"

#: 出厂默认（未启用 ⇒ 全天候运行）。与 `scripts/trader/session.py::DEFAULT_SESSION` 同源。
try:
    from scripts.trader.session import DEFAULT_SESSION
except Exception:                                    # pragma: no cover - 兜底：独立运行/极早期 import
    DEFAULT_SESSION = {
        "enabled": False,
        "mode_outside": "manage_only",
        "timezone": DEFAULT_BUSINESS_TIMEZONE,
        "windows": [],
    }


def default_session() -> dict[str, Any]:
    """默认配置的**副本**（绝不返回内部字典本体，防调用方就地改写污染全局）。"""
    base = dict(DEFAULT_SESSION)
    base["timezone"] = get_business_timezone_name()
    base["windows"] = [dict(w) for w in DEFAULT_SESSION.get("windows") or []]
    return base


def load_trading_session() -> dict[str, Any]:
    """读配置。缺文件/坏 JSON/形状不对 ⇒ 默认（未启用）。**绝不抛异常**。

    与 `schedule_store.load_schedule` 同款浅合并：未知键保留，便于前后端版本错开时
    不丢字段（真正写回时由 `save_trading_session` 决定写什么）。
    """
    if not TRADING_SESSION_FILE.exists():
        return default_session()
    try:
        payload = json.loads(TRADING_SESSION_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default_session()
    if not isinstance(payload, dict):
        return default_session()
    return {**default_session(), **payload}


def save_trading_session(session: dict[str, Any]) -> None:
    """原子写配置（`mkstemp` + `fsync` + `os.replace`）。

    ⚠️ 本函数**不做归一化也不补默认值** —— 传什么写什么（归一化由调用方用
    `session.py` 完成），这样"路由校验口径"与"运行时判定口径"共用同一份实现。
    """
    TRADING_SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".trading-session-", suffix=".tmp",
                                     dir=str(TRADING_SESSION_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(session, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, TRADING_SESSION_FILE)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
