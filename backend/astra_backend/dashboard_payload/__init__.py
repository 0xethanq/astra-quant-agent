"""仪表盘载荷装配子包（各数据域纯装配函数，不反向依赖 dashboard_cache）。ledger_page.py 提供台账查询和汇总。news.py 提供公开事件查询。bills.py 提供分页账单拉取。"""
from __future__ import annotations

from astra_backend.dashboard_payload.readers import read_json, read_text, read_text_lines

__all__ = ["read_json", "read_text", "read_text_lines"]
