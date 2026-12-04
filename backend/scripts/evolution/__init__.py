"""自进化复盘领域实现子包（公开门面为 `scripts/self_improvement_engine.py`，需保持 re-export）。

## 模块清单

| 模块 | 职责 | 注入面 |
|---|---|---|
| `observability.py` | 快照可观测性分类与证据链覆盖统计（`DYNAMICS_OBSERVED_MIN` 由字段表推导） | 无（纯计算） |
| `exit_quality.py` | 离场质量分析（MFE/MAE、`give_back_r`、`exit_efficiency_pct`、机制出场与时间止损统计） | 无（纯计算） |
| `lesson_health.py` | 心法健康度评分、适用人群析出与低分归档判定（仅归档不删除） | 无（纯计算） |
| `memory_review.py` | `apply_memory_review` 心法追加去重、漏述停用存档与发布记忆文件 | 调用方传入回调与可变集合 |
| `review_context.py` | `summarize_closed_trades` / `build_host_constitution` / `parse_review_json` / `repair_json_object` | 显式入参（零模块全局） |
| `report.py` | `build_evolution_report` 与 `derive_evidence_coverage` 报告载荷构造 | 无（纯计算） |
"""
