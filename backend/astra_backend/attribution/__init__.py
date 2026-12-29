"""双层 AI 价值归因与受控析因实验室子包。

| 模块 | 职责 |
|---|---|
| `placebo.py` | 零 Token 同频随机否决安慰剂对照 (`run_random_veto_placebo`) |
| `waterfall.py` | 守恒归因瀑布、Veto 混淆矩阵、成对周分块 Bootstrap 95% CI 与盈亏平衡本金 (`compute_ai_attribution`) |
| `lab.py` | 受控析因 AI 实验室编排器 (`AIAttributionLabRequest`, `run_ai_attribution_lab`) |
| `jobs.py` | AI 归因实验室异步持久化任务队列 (`start_ai_lab_job`, `get_ai_lab_job`, `list_ai_lab_jobs`) |
| `forward_shadow.py` | 零泄露前向影子 AI 反事实追踪账本 (`record_ai_interventions`, `step_counterfactual_ledger`) |
| `live_forward.py` | 实盘/模拟盘 V3 前向 AI 反事实追踪账本 (`record_live_v3_interventions`, `step_live_forward_ledger`, `get_live_forward_ai_attribution`) |
"""
from __future__ import annotations

from astra_backend.attribution.forward_shadow import (
    empty_counterfactual_ledger,
    record_ai_interventions,
    step_counterfactual_ledger,
    summarize_forward_counterfactual_ledger,
)
from astra_backend.attribution.jobs import (
    LabBusy,
    get_ai_lab_job,
    list_ai_lab_jobs,
    read_review_lab_job,
    start_ai_lab_job,
)
from astra_backend.attribution.lab import AIAttributionLabRequest, run_ai_attribution_lab
from astra_backend.attribution.live_forward import (
    get_live_forward_ai_attribution,
    record_live_v3_interventions,
    step_live_forward_ledger,
)
from astra_backend.attribution.placebo import run_random_veto_placebo
from astra_backend.attribution.waterfall import compute_ai_attribution

__all__ = [
    "AIAttributionLabRequest",
    "LabBusy",
    "compute_ai_attribution",
    "empty_counterfactual_ledger",
    "get_ai_lab_job",
    "get_live_forward_ai_attribution",
    "list_ai_lab_jobs",
    "read_review_lab_job",
    "record_ai_interventions",
    "record_live_v3_interventions",
    "run_ai_attribution_lab",
    "run_random_veto_placebo",
    "start_ai_lab_job",
    "step_counterfactual_ledger",
    "step_live_forward_ledger",
    "summarize_forward_counterfactual_ledger",
]
