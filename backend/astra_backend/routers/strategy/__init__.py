"""策略域路由聚合入口。
- `strategy_proposals.py` — Strategy draft proposals, causal analysis and opportunity reports.
"""
from __future__ import annotations

from fastapi import APIRouter

from astra_backend.routers.strategy import council, policy, prompts, workbench

router = APIRouter()

for _sub in (council, policy, prompts, workbench):
    router.include_router(_sub.router)

__all__ = ["router"]
