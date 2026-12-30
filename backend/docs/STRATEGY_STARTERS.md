# 策略套件上手指南

[English guide](#english-guide) · [后台 Agent](AGENT_GUIDE.md) · [提示词编写](PROMPT_GUIDE.md) · [发布评审](STRATEGY_REVIEW.md)

**套件**是可导入的配置包。**版本**保存一次具体的策略配置，可以独立回放和评审。**生效版本**是账户选中的版本，交易进程实际加载了哪一版还要看发布后的决策周期。

## 1. 选择一套基线

在自托管实例打开 **策略配置 → 套件中心**（`/admin/strategy/suites`）。三个内置套件都需要模型。周期指常规定时决策间隔，持仓时间和参考的 K 线周期可以不同。

| 内置套件 | 包 ID | 建议风险档位 | 提示词关注点 |
| --- | --- | --- | --- |
| AI 自主组合核心 · 30 分钟 | `astra-official/ai-portfolio-core` | 均衡 | 综合多周期结构、量价和资金费率，条件不足时观望 |
| AI 趋势波段 · 1 小时 | `astra-official/ai-portfolio-swing-4h` | 保守 | 观察 4 小时趋势和 1 小时回踩或突破，说明趋势失效条件 |
| AI 高弹性动量 · 15 分钟 | `astra-official/ai-portfolio-momentum` | 激进 | 观察放量突破和动能衰减，评估减仓或退出 |

波段包 ID 中的 `4h` 指参考趋势。动量套件不要求启用委员会。使用多席位时，另行核对席位、模型路由、超时和费用预算。

## 2. 预检并导入

1. 在「总览与状态」核对账户和环境。第一次试用建议选模拟环境并暂停新开仓。
2. 打开套件预检，核对来源、兼容性和提示词内容。导入窗口默认勾选提示词，默认不应用建议风控。取消导入提示词也会跳过套件附带的策略指令。
3. 导入后记下返回的版本 ID。相同配置可能复用已有版本。导入操作不会切换当前策略，也不会接管持仓。
4. 查看「账户有效设置」，逐项比较本机限制、账户覆盖、套件建议与最终生效值。可选导入的建议风控会先受本机限制约束。

**参数来源和执行方式要分开看。** 套件建议描述参数值的来源。风控页上的 `enforced` 和 `advisory` 描述执行方式。比如杠杆上限可以来自套件建议，最终生效的上限仍由执行层强制检查。旧版最低盈亏比等参考项不能当作拒单保证。

## 3. 做一次可复核的对照

假设 [Agent 排查](AGENT_GUIDE.md)发现，多个相邻周期重复提出相近的计划。保留 30 分钟的自主组合核心作为基线 A。在 **研究与回放**（`/admin/strategy/research`）复制候选 B，只将决策间隔改为 60 分钟。保持提示词、模型、标的、历史窗口和费用假设一致。直接换成趋势波段套件会同时改变策略指令，难以判断变化来自哪里。

| 操作 | 重点核对 |
| --- | --- |
| 零 Token 预算预检 | 核对数据覆盖、预计调用与预算。预检不调用模型，实际回放和影子运行可能产生模型费用 |
| 历史回放 | 比较有效周期数、主动观望、报价拒绝、委托与成交数量。单独记录模型失败、预算中断和缺失数据 |
| 盲测与重复实验 | 比较原始输入和去标识输入的动作差异。对同样输入重复运行，观察结论是否稳定 |
| 影子运行（发布与历史） | 让候选跟随后续行情，检查与当前版本的分歧。影子侧不发单，当前生效策略仍按原开关运行 |

如果 B 的未成交笔数更少，先查它是否只是生成了更少的计划。分别比较每百个有效周期的开仓意图数、已提交委托中的成交比例、回撤和扣费后结果。计费数据缺失时注明未知。没有提交委托时，成交比例无从计算。

## 4. 发布前确认谁管理旧仓

在 **发布与历史**（`/admin/strategy/publish`）核对候选、当前基线、回放及影子证据和交接预览。预览只读。三个内置套件均默认隔离旧仓。

- **隔离**（`isolate_legacy`）让新策略管理新开的仓位。核对旧仓现有保护单。
- **接管**（`adopt_existing`）允许新策略从下一周期评估已有仓位的减仓、移损和退出。切换版本本身不会立即平仓。

确认发布后，核对最新周期的版本 ID。`awaiting_runtime_confirmation` 表示还没有可确认的新周期，`confirmed` 表示版本匹配，`version_mismatch` 表示实际加载版本不同。遇到不一致，先检查账户、进程和周期时间。回滚后同样要核对版本、订单与保护单。详见[上线评审与客户端说明](STRATEGY_REVIEW.md)。

---

## English guide

A **suite** is an importable configuration package. A **version** can be evaluated independently. The **active version** is selected for the account. Verify what the trading process loaded in a subsequent decision cycle.

| Suite | Package ID | Cadence | Focus |
| --- | --- | --- | --- |
| AI Portfolio Core | `astra-official/ai-portfolio-core` | 30 min | Multi-timeframe structure, volume and funding |
| AI Trend Swing | `astra-official/ai-portfolio-swing-4h` | 60 min | Four-hour trend with hourly decisions |
| AI Momentum | `astra-official/ai-portfolio-momentum` | 15 min | Breakouts and fading momentum |

All three require a model. The council is optional. Cadence describes scheduled decisions, independent of how long a position stays open.

1. **Overview** — Verify the environment, account and entry switch. Start in demo with new entries paused.
2. **Suite Hub** — Inspect the package. The import dialog includes prompts by default and leaves suggested risk values unchecked. Skipping prompts also skips the strategy instruction. Importing does not activate a version. An identical import may reuse an existing version.
3. **Advanced Settings** — Compare local limits, account overrides, suite suggestions and effective values. A suite can suggest a leverage cap. The execution layer enforces the effective cap. Fields marked `advisory` are preferences or compatibility settings.
4. **Research & Replay** — Clone the 30-minute baseline and change only its interval to 60 minutes. Fix the model, instruments, dates, cadence and costs. Run the zero-token preflight before paid model calls. Compare waits, failures, fills, drawdown and costs. Use blind and repeated trials to assess sensitivity.
5. **Publish & History** — Run the candidate in shadow to observe new data without sending orders. The active strategy follows its own entry switch. Review evidence and position handoff. The default `isolate_legacy` keeps existing positions separate. With `adopt_existing`, the new strategy can evaluate reductions, stop adjustments and exits on the next cycle. Verify the loaded version after activation or rollback. Switching versions cannot reverse trades.

[Ask the Agent about a missing fill](AGENT_GUIDE.md#english-guide) · [Starter definitions](../astra_backend/strategy_hub/starters.py)
