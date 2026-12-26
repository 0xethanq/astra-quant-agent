"""Modular API Routers for ASTRA Backend.
- `agent_overview.py` — Agent configuration and read-only diagnostics.
- `control_plane_models.py` — Control plane request contracts and state projections.
- `pool_health.py` — Project instrument coverage and quote freshness.
"""
from .auth import router as auth_router
from .system import router as system_router
from .exchanges import router as exchanges_router
from .risk import router as risk_router
from .strategy import router as strategy_router
from .strategy_hub import router as strategy_hub_router
from .llm import router as llm_router
from .gateway import router as gateway_router
from .dashboard import router as dashboard_router
from .plaza import router as plaza_router
from .agent import router as agent_router
from .control_plane import router as control_plane_router
from .memory import router as memory_router

__all__ = [
    "auth_router",
    "system_router",
    "exchanges_router",
    "risk_router",
    "strategy_router",
    "strategy_hub_router",
    "llm_router",
    "gateway_router",
    "dashboard_router",
    "plaza_router",
    "agent_router",
    "control_plane_router",
    "memory_router",
]
