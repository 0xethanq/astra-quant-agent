"""纯 AI 历史归因实验室与零泄露前向反事实追踪子包。

| 模块 | 职责 |
|---|---|
| `ai_eval.py` | 纯 AI 对比归因、成对周分块 Bootstrap 95% CI、知识截止期切分与盈亏平衡本金 (`compute_pure_ai_attribution`) |
| `lab.py` | 纯 AI 回放实验室编排器（盲测去标识、重复性检验、投委会回放与基线 A/B）(`AIAttributionLabRequest`, `run_ai_attribution_lab`) |
| `jobs.py` | AI 归因实验室异步持久化任务队列 (`start_ai_lab_job`, `get_ai_lab_job`, `list_ai_lab_jobs`) |
| `forward_shadow.py` | 零泄露前向影子 AI 反事实追踪账本 (`record_ai_interventions`, `step_counterfactual_ledger`) |
| `live_forward.py` | 实盘/模拟盘纯 AI 前向反事实追踪账本 (`record_live_ai_interventions`, `step_live_forward_ledger`, `get_live_forward_ai_attribution`) |
"""
from __future__ import annotations

from astra_backend.attribution.ai_eval import compute_pure_ai_attribution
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
    record_live_ai_interventions,
    step_live_forward_ledger,
)

__all__ = [
    "AIAttributionLabRequest",
    "LabBusy",
    "compute_pure_ai_attribution",
    "empty_counterfactual_ledger",
    "get_ai_lab_job",
    "get_live_forward_ai_attribution",
    "list_ai_lab_jobs",
    "read_review_lab_job",
    "record_ai_interventions",
    "record_live_ai_interventions",
    "run_ai_attribution_lab",
    "start_ai_lab_job",
    "step_counterfactual_ledger",
    "step_live_forward_ledger",
    "summarize_forward_counterfactual_ledger",
]
