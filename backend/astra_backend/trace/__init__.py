"""全链路归因 SQLite 仓储子包（门面保留在 `astra_backend/trace_store.py`）。

| 模块 | 职责 |
|---|---|
| `schema.py` | 表结构 DDL、列白名单、路径解析与快照压缩编解码 |
| `decision_repo.py` | 决策周期与入围决策项（`decision_cycles` / `decision_items`）写入与查询 |
| `order_intent_repo.py` | 订单意图状态机（`order_intents`）与持仓生命周期写操作 |
| `market_context.py` | 账户决策时点因子与本地行情对照 |
| `query_repo.py` | 未平/已平仓查询与跨周期、跨持仓全链路归因拼接 |
"""
from __future__ import annotations

from astra_backend.trace import decision_repo, market_context, order_intent_repo, query_repo, schema

__all__ = [
    "decision_repo",
    "market_context",
    "order_intent_repo",
    "query_repo",
    "schema",
]
