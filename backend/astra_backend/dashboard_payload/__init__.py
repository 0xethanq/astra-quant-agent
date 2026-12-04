"""仪表盘载荷装配子包（各数据域纯装配函数，不反向依赖 dashboard_cache）。"""
from __future__ import annotations

from astra_backend.dashboard_payload.readers import read_json, read_text, read_text_lines

__all__ = ["read_json", "read_text", "read_text_lines"]
