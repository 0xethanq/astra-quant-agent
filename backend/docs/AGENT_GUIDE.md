# 用后台 Agent 查一笔交易

[English guide](#english-guide) · [策略套件与回放](STRATEGY_STARTERS.md) · [提示词指南](PROMPT_GUIDE.md)

在自托管实例打开 **AI 助手**（`/admin/agent`）。先核对顶栏的交易所、模拟或实盘环境与脱敏账户。切换账户后，重新查询版本和持仓。不要把 API 密钥、管理员口令或完整配置粘贴进对话。

## 先选工作模式

| 模式 | 可以交给 Agent 的工作 | 结果如何生效 |
| --- | --- | --- |
| 分析 | 查订单、决策、台账、模型调用、任务状态，比较策略版本和已有回放报告 | 只读分析。普通管理员使用此模式 |
| 本站管理 | 请 Agent 起草风控、提示词、标的池或策略版本变更 | 超级管理员核对提案差异并确认应用。单独保存的助手偏好只影响对话 |
| 源码开发 | 搜索源码、查看实现、起草补丁 | 源码片段可能发送给所选模型。超级管理员可导出草稿，在独立环境验证 |

交易进程按生效策略运行。关闭聊天窗口、切换助手模型或让助手记住个人偏好，都不能替代暂停新开仓。需要紧急停盘时请按[恢复指南](../../RECOVERY_GUIDE.md)操作。

## 例一 · 为什么没有成交

> 只分析当前账户。找最近一次有开仓意图却没成交的周期，列出实际加载的策略版本、原始动作、拒绝原因和订单回执。缺少关联记录时标明缺了什么。

从工具结果核对 `cycle_id`（决策周期）→ `intent_id`（交易意图）→ `client_order_id`（委托）→ `position_uid`（仓位）。在发单前就结束的周期可能没有委托编号。仅凭时间、方向和标的相近，不能断定两条记录属于同一笔交易。

发布后诊断给每条记录归类。以下是可能的结果，同一笔交易无需经过全部八项。

| 诊断值 | 含义 | 下一步 |
| --- | --- | --- |
| `data_unavailable` | 必需行情缺失或过期 | 核对行情时间和缺失字段 |
| `ai_fail_closed` | 模型超时、预算受限或输出无效 | 查调用错误、预算和解析结果，单独统计这类失败 |
| `ai_wait` | 模型主动观望 | 看当轮可用证据和决策理由 |
| `geometry_invalid` | 入场、止损或目标价关系异常 | 核对原始计划、方向和拒绝码 |
| `capital_guard_rejected` | 资金限制、暂停开仓、时段等条件拦截 | 查具体拒绝码和账户最终生效值 |
| `execution_quote_rejected` | 报价或委托执行被拒 | 查点差、价格步长、最小委托量和交易所错误 |
| `order_unfilled_or_ambiguous` | 挂单中、已撤、过期或提交结果不确定 | 先与交易所对账，避免重复发单 |
| `filled` | 全部或部分成交 | 查实际数量、剩余委托、成交均价和保护单 |
| `unknown` | 证据不足以分类 | 补查缺失的关联记录，保留未知状态 |

## 例二 · 从亏损复盘到策略提案

1. **分析** — “按仓位合并最近的平仓分录，把手续费、资金费和价差拆开。哪些仓位缺少峰值记录？请列出样本数和排除项。”
2. **提出假设** — “对照当前版本和上一版，列出提示词、周期与账户风控差异。哪些差异可以用一次单变量回放验证？”
3. **本站管理** — “只起草一个未启用的候选版本。要求模型在证据缺失时说明原因，保持周期和资金限制不变。列出差异，不要激活。”
4. **人工复核** — 检查提案类型、目标账户、基线版本、旧值和新值。若实际差异超出预期，拒绝或重新生成。应用后在[策略中心](STRATEGY_STARTERS.md)核对候选版本，再单独决定是否发布。

若应用中断，回到原会话核对执行回执和实际值，避免重复提交。详见[核对中断的变更](INSIGHTS.md#核对中断的变更)与[独立验证补丁](INSIGHTS.md#在独立开发机验证补丁)。

配置快照可用于恢复相应设置。策略版本回滚只切换生效版本。两者都不能撤销已成交的委托。回退后重新查最新周期、在途挂单和保护单覆盖情况。

## English guide

Open **AI Assistant** at `/admin/agent` on your own instance. Verify the venue, environment and masked account before asking questions. Keep credentials out of chat.

- **Analyze** is read-only. Ask “Which recent entry failed to fill? Show the loaded version, original action, rejection code and order acknowledgement. Flag missing evidence.”
- **Manage site** lets a superadmin review proposals. Try “Draft an inactive candidate that asks the model to explain missing evidence. Keep cadence and risk limits unchanged.” Check the target account, baseline and exact diff before applying. Review the [candidate separately before publishing](STRATEGY_STARTERS.md#english-guide).
- **Develop** lets a superadmin inspect source and export an untested patch. Source excerpts may reach the selected model. Test and review the patch separately before deployment.

Follow `cycle_id` → `intent_id` → `client_order_id` → `position_uid`. An early rejection may have no order ID. Never join records by symbol and time alone.

| Diagnostic result | What to check |
| --- | --- |
| `data_unavailable`, `ai_fail_closed` | Missing market inputs, model timeout, budget or invalid output |
| `ai_wait` | The model chose to wait. Read its reasons for that cycle |
| `geometry_invalid`, `capital_guard_rejected` | Price ordering, effective limits, entry pause and session |
| `execution_quote_rejected` | Quote constraints and exchange rejection details |
| `order_unfilled_or_ambiguous` | Reconcile open, canceled, expired or uncertain orders before retrying |
| `filled` | Check partial fills, remaining quantity and protection |
| `unknown` | Identify missing evidence and leave the outcome unresolved |

Closing chat does not stop the trading process. Restoring a configuration snapshot or switching versions cannot reverse fills. Recheck actual positions and protection after any change.

[Agent tools](../astra_backend/agent/capabilities.py) · [Diagnostic classification](../astra_backend/trace/post_publish_chain.py)
