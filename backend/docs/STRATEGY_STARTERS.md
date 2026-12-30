# 内置纯 AI 策略套件 · Suite Hub (AstraQuant 2.0)

[English guide](#english-guide)

在自己部署的实例中，打开 **后台 → 策略配置 → 套件中心**。公开看板仅展示脱敏只读数据，无需填写密钥。

## 内置纯 AI 策略套件

AstraQuant 2.0 统一采用纯 AI 自主决策架构：由大模型基于闭盘 K 线与微观结构因子决定开仓方向、点位、仓位与离场；执行层严格守住资金与执行硬护栏（本金与保证金上限、杠杆区间、组合/相关性在险 R、日亏熔断、止损冷静期与云端 OCO 条件单保护）。

| 适用风格 | 内置套件 | 决策周期 | 风险档位 |
| --- | --- | --- | --- |
| 均衡多周期自主决策 | AI 组合核心（均衡） | 60 分钟 | 均衡 |
| 低换手 4H/1H 波段持仓 | AI 4H 波段趋势 | 240 分钟 | 保守 |
| 多席位委员会协同动量 | AI 多席位动量委员会 | 30 分钟 | 激进 |

## 导入后先查什么

选择「查看并导入」，核对交易所、模型和兼容性。导入后策略默认停用，不会接管现有在途持仓。建议先在模拟环境确认实时生效硬护栏、模型连接、单笔 1R 风险与杠杆区间；发布前在「研究与回放」完成零 Token 预算预检、盲测防泄题检验与影子运行，并在「发布与历史」核对在途持仓交接方式（`isolate_legacy` 隔离或 `adopt_existing` 接管）。

---

## English guide

Open **Admin → Strategy Config → Suite Hub** on your own installation.

### Built-in Pure-AI Starter Suites

AstraQuant 2.0 unifies live trading and historical replay on a single Pure-AI engine: the LLM autonomously decides direction, entry/stop/target levels, reductions, and exits while the Python execution engine strictly enforces hard capital and execution guardrails (equity/margin caps, leverage range, open/correlated risk R, daily drawdown breaker, cooldowns, and cloud OCO brackets).

- **AI Portfolio Core (Balanced)** (`astra-official/ai-portfolio-core`): 60m cadence, balanced multi-timeframe autonomous AI suite.
- **AI 4H Trend Swing** (`astra-official/ai-portfolio-swing-4h`): 240m cadence, lower-turnover 4H/1H swing focus with conservative capital caps.
- **AI Multi-Seat Momentum Council** (`astra-official/ai-portfolio-momentum`): 30m cadence, multi-seat Model Council arbitration for momentum breakouts.

Strategy imports start inactive and never take over open positions automatically. Verify hard guardrails and model connectivity in demo mode first, run Zero-Token Budget Preflight, Blind Audit, and Shadow evaluation under **Research & Replay**, and review the in-flight position handoff preview under **Publish & History** before activating.
