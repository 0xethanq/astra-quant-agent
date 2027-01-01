"""策略域路由聚合入口。
- `insights.py` — account evidence, experiments and recovery drills.
- `shadow.py` — multi-strategy parallel shadow portfolio toggle, selection, budget, and arm resets.
- `strategy_proposals.py` — Strategy draft proposals, causal analysis and opportunity reports.
"""
from __future__ import annotations

from fastapi import APIRouter

from astra_backend.routers.strategy import council, insights, policy, prompts, shadow, workbench

router = APIRouter()

for _sub in (council, policy, prompts, workbench, shadow, insights):
    router.include_router(_sub.router)

__all__ = ["router"]
