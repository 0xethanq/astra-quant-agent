"""Unified Sandbox and Backtest Subsystem for AstraQuant.

模块清单
--------
| 模块 | 职责 |
|---|---|
| `adapter.py` | 高保真内存仿真撮合与交易所协议适配器 (`SandboxExchangeAdapter`，撮合/触发内核在 `_execution_mixin.py`) |
| `cost_model.py` | 基于真实成交记录的分标的/分模式手续费与滑点校准模型 (`ExecutionCostModel`) |
| `data_warehouse.py` | 本地 SQLite K 线、资金费率、OI 与 LLM 回放缓存仓库 (`CandleWarehouse`) |
| `replay.py` | 严格无前视 Point-in-Time 回测回放引擎 (`PointInTimeReplayEngine`) |
| `_market_mixin.py` | Point-in-time sandbox quotes and instrument specifications |
"""
from __future__ import annotations

from .adapter import SandboxExchangeAdapter
from .cost_model import (
    ExecutionCostModel,
    ExecutionCostProfile,
    calibrate_cost_model_from_records,
    calibrate_cost_model_from_trace,
)
from .data_warehouse import CandleWarehouse, MarketReplayWarehouse
from .replay import PointInTimeReplayEngine, ReplayMetrics

__all__ = [
    "SandboxExchangeAdapter",
    "ExecutionCostModel",
    "ExecutionCostProfile",
    "calibrate_cost_model_from_records",
    "calibrate_cost_model_from_trace",
    "CandleWarehouse",
    "MarketReplayWarehouse",
    "PointInTimeReplayEngine",
    "ReplayMetrics",
]
