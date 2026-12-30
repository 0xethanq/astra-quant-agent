"""策略历史回放引擎子包（兼容门面保留在 `astra_backend/strategy_replay.py`）。

| 模块 | 职责 |
|---|---|
| `loader.py` | 回放请求校验 (`ReplayRequest`)、15M/4H/1M/OI 市场数据加载、规格解析与 LLM 响应缓存 |
| `planner.py` | AI 决策计划转信号 (`build_orders_from_v2_plan`)、K 线特征包装配与平仓后复评 |
| `simulator.py` | 纯 AI 单策略版本回放状态机与 `PointInTimeReplayEngine` 执行循环 (`_run_version`) |
| `metrics.py` | 回放统计、双臂对比 (`compute_arm_comparison`) 与回放局限声明 |
| `preflight.py` | 两阶段零 Token 回放预检 (`run_replay_preflight`) 与费用估算 |
| `anonymizer.py` | 防预训练泄露盲测转换器、截止日分段与重复推理稳定性指标 |
| `council_replay.py` | 纯 AI 多席位投委会回放仲裁与单席位缓存 |
| `report.py` | 多臂策略回放总编排 (`run_strategy_replay`) |
"""
from __future__ import annotations

from astra_backend.replay import anonymizer, council_replay, loader, metrics, planner, preflight, report, simulator

__all__ = [
    "anonymizer",
    "council_replay",
    "loader",
    "metrics",
    "planner",
    "preflight",
    "report",
    "simulator",
]
