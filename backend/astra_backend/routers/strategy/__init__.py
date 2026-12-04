"""策略域路由聚合入口：按 council -> policy -> prompts 原顺序挂载子路由。"""
from __future__ import annotations

from fastapi import APIRouter

from astra_backend.routers.strategy import council, policy, prompts

router = APIRouter()

for _sub in (council, policy, prompts):
    router.include_router(_sub.router)

__all__ = ["router"]
