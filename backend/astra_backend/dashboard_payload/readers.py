"""仪表盘载荷通用本地文件读取器（文件缺失或解析失败时按约定回退默认值，不依赖 dashboard_cache）。"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.sqlite_kit import open_sqlite

__all__ = ["read_json", "read_text", "read_text_lines", "count_sqlite_trades"]
_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def _warn_unreadable(path: str | os.PathLike[str], what: str, exc: BaseException) -> None:
    """面板侧读取失败的**统一披露**。一行，且点明"空不等于没有"。"""
    _out_log.warning(
        "[面板] warn %s %s读不出来/损坏（%r） ⇒ 该区块显示为默认/空值，请勿据此判断\"没有数据\"",
        os.path.basename(os.fspath(path)),
        what,
        exc,
    )


def read_json(path: str | os.PathLike[str], default: Any) -> Any:
    """读 JSON → `default`。"""
    text = os.fspath(path)
    if not os.path.exists(text):
        return default
    try:
        with open(text, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception as exc:      # noqa: BLE001 - 面板不得因一个文件炸掉整个载荷
        _warn_unreadable(text, "", exc)
        return default


def read_text(path: str | os.PathLike[str], default: str = "") -> str:
    """读文本全文 → `default`（失败语义同 `read_json`：缺失静默，读不出来必披露）。"""
    text = os.fspath(path)
    if not os.path.exists(text):
        return default
    try:
        with open(text, "r", encoding="utf-8") as handle:
            return handle.read()
    except Exception as exc:      # noqa: BLE001
        _warn_unreadable(text, "文本", exc)
        return default


def read_text_lines(
    path: str | os.PathLike[str], limit: int, strip: bool = True
) -> list[str]:
    """读文本末尾 limit 行 → `[]`。

    strip=True 时丢弃空行（对齐 astra_backend/dashboard_cache.py 原日志读取语义：
    `[l.strip() for l in lines[-60:] if l.strip()]`）。

    （面板的"没有日志"与"日志读不出来"从此可区分）。
    """
    text = os.fspath(path)
    if not os.path.exists(text):
        return []
    try:
        with open(text, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception as exc:      # noqa: BLE001
        _warn_unreadable(text, "文本", exc)
        return []
    tail = lines[-limit:] if limit > 0 else []
    if strip:
        return [line.strip() for line in tail if line.strip()]
    return [line.rstrip("\n") for line in tail]

def load_json_dict_disclosed(path: str | os.PathLike[str]) -> tuple[dict, str]:
    """读取 JSON 字典并返回 `(数据, 错误文本)`：文件缺失返回 `({}, "")`，读取失败打印告警。"""
    text = os.fspath(path)
    if not os.path.exists(text):
        return {}, ""
    try:
        with open(text, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as exc:      # noqa: BLE001 - 面板侧不得因一个文件炸掉整个载荷
        reason = f"追踪/状态文件读不出来: {exc!r}"
        _out_log.warning(
            "[面板] warn %s %s（相关字段将显示为空，请勿据此判断\"没有数据\"）",
            os.path.basename(text),
            reason,
        )
        return {}, reason
    if not isinstance(data, dict):
        reason = f"顶层应为 dict，实为 {type(data).__name__}"
        _out_log.warning("[面板] warn %s %s（形状不对 ⇒ 字段显示为空）", os.path.basename(text), reason)
        return {}, reason
    return data, ""


def count_sqlite_trades(db_path: str | os.PathLike[str]) -> int:
    """Read-only trade row count for dashboard summaries; logs warning on failure."""
    text = os.fspath(db_path)
    if not os.path.exists(text):
        return 0
    try:
        with open_sqlite(text, timeout=5.0, readonly=True) as conn:
            row = conn.execute("SELECT count(*) FROM trades").fetchone()
            return int(row[0]) if row else 0
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Failed to read trade count from %s: %s", text, exc)
        return 0
