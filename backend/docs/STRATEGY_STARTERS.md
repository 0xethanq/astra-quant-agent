# 策略套件上手指南

[English guide](#english-guide) · [后台 Agent](AGENT_GUIDE.md) · [提示词编写](PROMPT_GUIDE.md) · [发布评审](STRATEGY_REVIEW.md)

**套件**是可导入的配置包。**版本**保存一次具体的策略配置，可以独立回放和评审。**生效版本**是账户选中的版本，交易进程实际加载了哪一版还要看发布后的决策周期。

## 1. 选择一套基线

在自托管实例打开 **策略配置 → 套件市场**（`/admin/strategy/suites`）。三套常规预设和一套独立实验策略都需要模型，委员会可选。周期指常规定时决策间隔，持仓时间和参考的 K 线周期可以不同。

| 内置套件 | 包 ID | 建议风险档位 | 提示词关注点 |
| --- | --- | --- | --- |
| AI 波动率压缩突破 · 1 小时 | `astra-official/ai-volatility-squeeze` | 保守 | 1H 波动率压缩后沿 4H 均线方向放量突破 24H 区间 |
| AI 顺势波段跟踪 · 1 小时 | `astra-official/ai-trend-swing` | 均衡 | 沿 4H 均线主趋势等待 1H 回踩均线二次启动，2.2×ATR 止损、4.5×ATR 目标 |
| AI 低频稳健防守 · 4 小时 | `astra-official/ai-defensive-4h` | 保守 | 4H 结构、BTC 同向与资金费证据，检验低频能否减少总成本 |
| AI 区间假突破回归 · 15 分钟（实验） | `astra-official/ai-range-reclaim` | 保守 | 单独导入，已收盘假突破收回六小时区间后才考虑向中线回归 |

三套常规预设已更新到 1.1.0。新版以新候选导入，旧版本和运行记录保留。顺势波段要求 `trend_continuation` 与 `pullback_limit`，等待回踩后收线重新站回关键位。区间实验套件不参加批量导入。

压缩突破需要连续 32 根已收盘小时线。模型用 4H EMA21 和 EMA55 确定方向，用 `hourly_evidence.prior_squeeze` 判断上一小时是否压缩。最新收盘须突破此前 24 根的区间，成交量至少达到此前 20 根均量的 1.3 倍。两个基准都排除信号柱。缺少证据时提示词要求观望。

这些条件由模型判断。建议风控将单笔风险预算设为 0.5%，杠杆上限为 3 倍，最多同时持有两个仓位、同向一个，不加仓，止损冷却 120 分钟。实际限制请在导入后核对。

## 2. 预检并导入

1. 在「策略运行」核对账户和环境。第一次试用建议选模拟环境并暂停新开仓。
2. 打开套件预检，核对来源、兼容性和提示词内容。导入窗口默认勾选提示词，默认不应用建议风控。取消导入提示词也会跳过套件附带的策略指令。快捷导入只补齐缺少的套件，不应用建议风控。
3. 导入后记下返回的版本 ID。相同配置可能复用已有版本。导入操作不会切换当前策略，也不会接管持仓。
4. 查看「账户有效设置」，逐项比较本机限制、账户覆盖、套件建议与最终生效值。勾选建议风控后，系统会按本地安全上限裁剪，并核对账户覆盖值。

**参数来源和执行方式要分开看。** 套件建议描述参数值的来源。风控页上的 `enforced` 和 `advisory` 描述执行方式。比如杠杆上限可以来自套件建议，最终生效的上限仍由执行层强制检查。旧版最低盈亏比等参考项不能当作拒单保证。

## 3. 做一次可复核的对照

假设 [Agent 排查](AGENT_GUIDE.md)发现，部分放量突破信号在 1 小时周期内触发偏晚。保留 60 分钟的波动率压缩突破作为基线 A。在 **历史回测**（`/admin/strategy/research`）复制候选 B，只将决策间隔改为 30 分钟。保持提示词、模型、标的、历史窗口和费用假设一致。对比两种间隔下有效突破成交、回撤与模型费用。

| 操作 | 重点核对 |
| --- | --- |
| 零 Token 预算预检 | 核对数据覆盖、预计调用与预算。预检不调用模型，实际回放和影子运行可能产生模型费用 |
| 历史回放 | 比较有效周期数、主动观望、报价拒绝、委托与成交数量。单独记录模型失败、预算中断和缺失数据 |
| 盲测与重复实验 | 比较原始输入和去标识输入的动作差异。对同样输入重复运行，观察结论是否稳定 |
| 影子运行（策略运行） | 让候选跟随后续行情，检查与当前版本的分歧。影子侧不发单，当前生效策略仍按原开关运行 |

如果 B 的未成交笔数更少，先查它是否只是生成了更少的计划。分别比较每百个有效周期的开仓意图数、已提交委托中的成交比例、回撤和扣费后结果。计费数据缺失时注明未知。没有提交委托时，成交比例无从计算。

## 4. 同时观察多套影子策略

在 **策略运行** 勾选最多 5 套候选，打开 **多策略影子并行**。每套使用独立虚拟本金和成交记录。只有主跑能按当前实盘或模拟盘账户设置提交订单。关闭总开关保留勾选和历史。重置会清除该套影子的虚拟仓位、成交和曲线。

交易进程提供最新行情，后台服务按各套件的决策间隔推进影子。两者都要运行。首次收到行情前显示「等待行情」，首次评估完成前显示「等待首次评估」。超过预计时间 5 分钟仍无新评估时显示「评估延迟」，连续两个策略周期未收到行情时显示「行情中断」。这些状态仅作提示。展开「更多」查看成交、分歧和模型费用。在「收益对比」点击图例可以单独隐藏或显示曲线，至少保留一条。收益曲线按共同采样时刻归零比较，至少需要两个样本。实际区间以图中起止时间为准。切换主跑后重新建立基线。在新主跑和影子有两个共同采样点之前，旧曲线仅作历史参考，不展示相对排名。总开关暂停时，可继续查看历史收益。

每日总预算和昨日报告按北京时间零点切日。单套预算为累计值。调用前预留估算费用，收到用量后结算。定价未知或超时会保留估算值，实际收费以模型服务商账单为准。

## 5. 发布前确认谁管理旧仓

在 **策略运行** 的候选套件旁点击 **设为主跑**，核对账户和持仓交接预览。切换时可将原主跑转为影子。若影子总开关已关闭，切换后仍保持暂停。内置套件默认隔离旧仓。

- **隔离**（`isolate_legacy`）让新策略管理新开的仓位。核对旧仓现有保护单。
- **接管**（`adopt_existing`）允许新策略从下一周期评估已有仓位的减仓、移损和退出。切换版本本身不会立即平仓。

确认发布后，核对最新周期的版本 ID。`awaiting_runtime_confirmation` 表示还没有可确认的新周期，`confirmed` 表示版本匹配，`version_mismatch` 表示实际加载版本不同。遇到不一致，先检查账户、进程和周期时间。回滚后同样要核对版本、订单与保护单。详见[上线评审与客户端说明](STRATEGY_REVIEW.md)。

---

### 固定计划报价实验

在离线归档上调用 `astra_backend.direction_review.simulator.run_passive_comparison`。传入站点归档目录、交易所、起止毫秒时间戳（左闭右开）、按币种提供的 `Decimal` 最小价位和以毫秒计的委托时效。使用同一版本、相同时效的区间。两组都执行 G2，按下一完整分钟起的严格穿价模拟成交。核对 `market_coverage` 的资金费和成本来源、拒单数、平仓数与未平仓头寸。订阅周期会跳过。统一时效无法还原逐单提前撤单和盘口排队。

## English guide

A **suite** is an importable configuration package. A **version** can be evaluated independently. The **active version** is selected for the account. Verify what the trading process loaded in a subsequent decision cycle.

| Suite | Package ID | Cadence | Focus |
| --- | --- | --- | --- |
| AI Volatility Squeeze | `astra-official/ai-volatility-squeeze` | 60 min | Volatility compression followed by a high-volume 1-hour breakout beyond the 24-hour range along the 4-hour EMA trend |
| AI Trend Swing Tracker | `astra-official/ai-trend-swing` | 60 min | 1-hour pullback resumption along the 4-hour EMA trend with 2.2× ATR stop and 4.5× ATR target |
| AI Low-Frequency Defensive | `astra-official/ai-defensive-4h` | 240 min | Check 4-hour structure, BTC alignment and funding, then measure turnover and total costs |
| AI Range Reclaim (experimental) | `astra-official/ai-range-reclaim` | 15 min | Separate import. Wait for a failed breakout to close back inside the six-hour range |

The three standard suites are at 1.1.0. Importing updates preserves older versions. Trend Swing requests a confirmed resumption with `trend_continuation` and `pullback_limit`. Batch import excludes Range Reclaim.

Volatility Squeeze requires 32 consecutive closed hourly bars. The model checks the 4-hour EMA21/55 trend and the previous hour’s `hourly_evidence.prior_squeeze`. The latest close must break the preceding 24-hour range on at least 1.3 times the preceding 20-hour average volume. Both references exclude the signal bar. The prompt calls for waiting if evidence is missing.

These are model instructions. The optional risk settings suggest a 0.5% risk budget per trade, leverage up to 3×, at most two open positions with one per direction, a 120-minute stop cooldown and no scaling in. A model is required. The council is optional.

1. **Strategy Run** — Verify the environment, account and entry switch. Start in demo with new entries paused.
2. **Suite Market** — Inspect the package. The import dialog includes prompts by default and leaves suggested risk values unchecked. Quick import adds missing suites without applying suggested risk settings. Skipping prompts also skips the strategy instruction. Importing does not activate a version. An identical import may reuse an existing version.
3. **Parameters** — Compare local limits, account overrides, suite suggestions and effective values. A suite can suggest a leverage cap. The execution layer enforces the effective cap. Fields marked `advisory` are preferences or compatibility settings.
4. **Backtest & Lab** — Clone the 60-minute baseline and change only its interval to 30 minutes. Fix the model, instruments, dates, cadence and costs. Run the zero-token preflight before paid model calls. Compare waits, failures, fills, drawdown and costs. Use blind and repeated trials to assess sensitivity.
5. **Strategy Run** — Choose up to five candidates and enable **Parallel Shadow Mode**. Leave the trader and backend running. Each candidate uses an independent virtual ledger. The chart compares matching observations and resets the primary baseline on a switch. Until there are two shared samples, previous shadow curves are historical and unranked. Evaluations over five minutes late and missing market data for two strategy intervals trigger display warnings only. Daily reports and budgets roll over at midnight UTC+8. Model calls incur costs and unknown prices or timeouts retain estimates. Use the legend in **Performance** to show or hide individual curves. Use **Set Primary** to switch. Moving the previous primary to shadow leaves the master switch unchanged. The active strategy follows its own entry switch. Review evidence and position handoff. The default `isolate_legacy` keeps existing positions separate. With `adopt_existing`, the new strategy can evaluate reductions, stop adjustments and exits on the next cycle. Verify the loaded version after activation or rollback. Switching versions cannot reverse trades.

[Ask the Agent about a missing fill](AGENT_GUIDE.md#english-guide) · [Starter definitions](../astra_backend/strategy_hub/starters.py)

### Fixed-plan quote experiment

Run `astra_backend.direction_review.simulator.run_passive_comparison` on a local archive for one strategy version. Supply the site root, venue, inclusive start and exclusive end in epoch milliseconds, `Decimal` tick sizes by base symbol and the common order lifetime in milliseconds. Both arms use G2 and require a strict crossing from the next full minute. Check funding and cost sources in `market_coverage`, rejected quotes, closed trades and open positions. Subscriber cycles are skipped. A common lifetime cannot reproduce early cancellations or queue priority.
