"""AstraQuant 策略运维 Copilot Agent（L4 子包）。

## 模块清单

| 模块 | 职责 |
|---|---|
| `capabilities.py` | 任务模式、按需工具与调用预算 |
| `execution.py` | 审批范围、逐步回执和中断核对 |
| `change_control.py` | 变更基线、回读和按字段恢复 |
| `project.py` | 版本化源码索引和补丁草稿 |
| `diagnostics.py` | 退出证据、运维与备份健康检查 |
| `proactive_diagnostics.py` | 面向巡检与 Agent 的只读主动诊断、结构化证据与重复问题追踪 |
| `exit_replay.py` | 本地同仓位离场回放、时间留出与数据缺口 |
| `config.py` | Agent 专属模型、回退模型与推理配置读写（默认 `auto` 跟随交易主脑） |
| `store.py` | SQLite WAL 多会话（置顶/摘要）、消息（富卡片/追问/元信息）、提案与团队偏好持久化 |
| `run_manager.py` | 服务端独立后台 Run 管理、多会话并发、事件缓冲与断线重连 |
| `context.py` | 轻量实时快照预注入、团队偏好注入、长对话摘要压缩、富卡片提取与零成本追问建议 |
| `memory_tools.py` | 团队共享运维偏好记忆工具（增/查/删，支持一键撤销） |
| `llm_stream.py` | 三协议 SSE 流式与 Tool Calling（瞬断重试、15s 心跳配合与回退模型切换） |
| `tools_read.py` | 全只读诊断与策略透视工具 + 指挥台实时状态摘要聚合 |
| `tools_trace.py` | 决策周期与平仓交易全链路 Trace 归因、版本 Diff、回测归因工具 |
| `tools_verify.py` | 改动前验证演练工具（实景快照决策预演 + 历史 K 线风控回测对比） |
| `tools_write.py` | 写操作提案构造与强校验（不直接落盘，统一产出结构化 Diff 提案条目） |
| `proposal_edit.py` | 提案应用前参数微调校验与后端风控预检重算 |
| `proposal_apply.py` | 提案单项域变更分发与执行器 |
| `proposals.py` | 提案审批落地引擎（前置自动拍策略快照、逐项/整包原子写入、二次确认短语校验、对话回执与审计记账） |
| `engine.py` | Agent 对话编排主循环（SSE 事件流产出、多轮工具调用、实时推卡、优雅停止落库） |
| `message_formats.py` | Provider message and tool schema conversion |
| `proposal_rollback.py` | Restore the prior policy and configuration for a proposal |
| `store_helpers.py` | Agent store row mappers and Markdown export helpers |
| `store_schema.py` | Agent database schema and additive migrations |
| `policy_inspection.py` | Read-only policy history and comparisons |
| `preview_context.py` | Live market context for decision previews |
"""
from __future__ import annotations
