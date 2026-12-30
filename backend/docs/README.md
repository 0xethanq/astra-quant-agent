# AstraQuant 文档索引

第一次使用可先看[部署与初始化](../../README.md)。已经有运行中的实例，可以从一条决策记录开始。

1. [用后台 Agent 查一笔交易](AGENT_GUIDE.md) — 区分观望、模型失败、风险拦截和订单未成交。
2. [用内置套件做对照实验](STRATEGY_STARTERS.md) — 从未启用版本开始，比较两种决策间隔，核对费用与影子结果。
3. [为候选版本编写提示词](PROMPT_GUIDE.md) — 用当轮可见的证据写出可以复核的指令。
4. [评审、发布与回滚](STRATEGY_REVIEW.md) — 读懂证据缺口、旧仓交接和实际加载状态。

[English Agent guide](AGENT_GUIDE.md#english-guide) · [English strategy guide](STRATEGY_STARTERS.md#english-guide) · [版本说明](INSIGHTS.md)

## 该读哪一份？

| 你的问题 | 读这份 | 性质 |
|---|---|---|
| 「这系统怎么跑起来？」 | [仓库根 README](../../README.md) | 入门 |
| 「代码怎么分层、东西都放哪？」 | [**STRUCTURE_OVERVIEW.md**](STRUCTURE_OVERVIEW.md) | **结构地图（先看这个）** |
| 「提示词怎么写？插槽有哪些？」 | [**PROMPT_GUIDE.md**](PROMPT_GUIDE.md) | 编写指南 |
| 「某处读数据失败时该往哪边倒？」 | [FAILURE_SEMANTICS.md](FAILURE_SEMANTICS.md) | 行为契约（参考表） |
| 「时间戳到底按哪个时区、什么格式？」 | [BEIJING_TIME_CONTRACT.md](BEIJING_TIME_CONTRACT.md) | 契约 |
| 「如何离线复核模拟盘的方向冲突和成交？」 | [DIRECTION_REVIEW.md](DIRECTION_REVIEW.md) | 复算指南 |
| 「支持哪些交易所、能力边界在哪？」 | [exchange_support_matrix.md](exchange_support_matrix.md) | 契约 |
| 「如何发布稳定版、通知用户和回退？」 | [STABLE_UPDATE_DESIGN.md](STABLE_UPDATE_DESIGN.md) | 设计方案 |
| 「如何操作稳定版发布和宿主机升级？」 | [STABLE_RELEASES.md](STABLE_RELEASES.md) | 运维 |
| 「应急怎么恢复？」 | [`../../RECOVERY_GUIDE.md`](../../RECOVERY_GUIDE.md) | 运维 |
| 「后端 / 脚本 / 前端各自怎么组织？」 | [`../astra_backend/README.md`](../astra_backend/README.md)、[`../scripts/README.md`](../scripts/README.md)、[`../../frontend/src/components/admin/README.md`](../../frontend/src/components/admin/README.md) | 分层详解 |
| 「监控指标怎么接？」 | [`../deploy/observability/README.md`](../deploy/observability/README.md) | 运维 |

---

## 本目录各文档的定位

### [STRUCTURE_OVERVIEW.md](STRUCTURE_OVERVIEW.md) — 结构地图
分层架构图、各域目录职责与模块数、提示词与配置的数据流、以及**改动前必读的六条硬约束**。
接手开发从这里开始。

### [PROMPT_GUIDE.md](PROMPT_GUIDE.md) — 提示词编写指南
按作用范围区分版本指令、交易模板、委员会和复盘任务，附常用插槽及验证步骤。

### [FAILURE_SEMANTICS.md](FAILURE_SEMANTICS.md) — 失败语义手册
本仓最核心的一条纪律：**分清「没有」与「读不到」**。逐条列出"输入读不到时该往哪边倒"，
每行都绑定代码锚点与门禁用例 —— 由 `tests/audit/test_failure_semantics_doc.py` 校验，
悄悄改成"静默忽略"会当场翻红。**这是参考表，不必通读**；改到相关代码时按需查。

### [BEIJING_TIME_CONTRACT.md](BEIJING_TIME_CONTRACT.md) — 时间契约
全链路时间口径与格式化约定，避免"本地时区 vs 交易所时区"这类静默错位。

### [exchange_support_matrix.md](exchange_support_matrix.md) — 交易所接入
每个专版连接一个交易所。查看对应场所的行情、委托和保护单能力。

---

## 一个提醒

本仓的文档受门禁保护：被引用的源码路径必须真实存在且已提交
（`backend/tests/audit/test_doc_paths_are_committed.py`），模块必须登记进对应 README
（`backend/tests/audit/test_directory_docs_current.py`），数字必须与实测同量级
（`backend/tests/core/test_readme_baseline_numbers.py`）。

**因此：不要凭记忆往文档里写路径或数字，先确认它们在仓库里存在。**
