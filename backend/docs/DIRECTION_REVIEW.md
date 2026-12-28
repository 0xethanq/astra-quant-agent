# 组合决策 V2 方向复核

这个命令只读单站模拟盘归档，按决策完成时间复算方向冲突、等待原因和已实现盈亏。它不启动服务，不请求模型或交易所，不发布信号，不修改交易权限。输出含逐组交易结果，请保存在受限目录。

## 复算

在仓库根目录执行。用同一站点同一时段的一致备份替换示例目录。需要 `astra_trace.db` 和 `trading_ledger.json`，可选 `candle_warehouse.db`。SQLite 应使用包含未合并 WAL 的一致备份。独立的数据库与账本之间没有跨文件事务。

```bash
cd backend/astra_backend
python3 -B -m direction_review \
  --venue okx --data-dir /path/to/demo-archive \
  --start 2026-12-08T00:00:00+08:00 \
  --until 2026-12-29T00:00:00+08:00
```

- 每站独立运行，站点名与归档一致。只读取该站 demo 范围，要求追踪库中只有一个模拟账户。快照须与追踪记录的账户、站点、环境和时点一致。旧账本缺少账户键时依赖单账户归档，不能混用多账户账本。
- 起止时刻必须带时区，开始包含，结束不含。开仓决策完成和平仓分录都须在窗口内。老账本的无时区时间按北京时间解释。每日结果按决策完成日归属。跨窗口的持仓可能只计入部分平仓分录。
- 仅使用本地已完成的 V2 规范化计划。跳过带 `shared_signal` 的转发周期。按开仓周期、币种、方向合并已平仓分录，匹配计划方向。重复分录 ID 会中止复算。净盈亏取账本 `net_pnl`，用 Decimal 求和，JSON 输出十进制字符串。

## 读报告

| 字段 | 口径 |
|---|---|
| `cycles` | 本地周期与跳过的订阅周期。一个周期可能有多个方向计划 |
| `unlinked_legs` / `unmatched_groups_including_subscriptions` | 缺开仓周期的平仓分录数 / 有周期但无法匹配本地计划的组数。两者单位不同 |
| `outcomes` / `daily_by_decision_shanghai` | 历史快照分组和逐日分组，保留时间异常记录以便核对。分组含笔数、盈利组数、正负金额和净额 |
| `time_checks_15m` | 每周期检查四币收盘序列、时间连续性和决策跨收盘点情况。使用第一项异常作为原因 |
| `source_clock_checks` | 每币核对 1H 输入和趋势 4H 输入收盘时间。旧数据标为 `legacy_unverified` |
| `price_checks_4h` | 独立比对特征价与行情库最近及前一根已收盘价。二者相等时优先记最近一根。价格相符无法证明数据到达时间 |
| `g_plan_diagnostics` | 分母是有方向的计划，包含后来未成交的计划 |
| `matched` | 各组方向、证据、时点、等待原因、原计划委托方式、IOC 成交记录及实际净额 |
| `flagged_observed_outcomes` | 提示 G 等待或 E 回踩转 IOC 的既有成交。两组可重叠，不能相加或当作策略增益 |

H 只读取主脑的 `1H_SWING_BULL/BEAR/CHOP`。CHOP 不计反对，也不代表同向。缓存路径使用 1H 趋势标记，不读取交易器的 HH_HL 或 LH_LL。B 固定 BTC、ETH、SOL、BNB 四票，做多时至少三币低于各自 VWAP 算反对，做空镜像。任一币缺失、无效或 VWAP 位置未知都不能缩小分母。分组为 `both`、`1h`、`breadth`、`none`、`unknown`。

模拟盘追踪在 `context.direction_clock` 留存调用开始时间、预取路径标记及可得的输入收盘时刻。趋势 4H 和特征价可能来自不同采集链路。使用调用开始与快照时刻的较早值作为截止点。新记录缺少关键来源时间或跨收盘点时标为不可评估。旧记录仅能按快照近似，无法证实收到行情的确切时刻。

## 等待语义与限制

G 按策略版本、币种和方向分别维护状态。双重反对且有该方向计划时进入等待。已有等待可由后续无开仓意图的周期更新。重复或乱序完成时间不推进状态。无有效观察时，连续两根新的 15m 收盘都不再双重反对才解除，下一次决策重新申请。数据异常或冲突复发会清空连续计数。窗口开始时没有前序等待状态，研究窗口边界时需增加预热区间。

纯函数接受已由外部核实价格、止损和归属的观察凭据，另核验创建、确认和失效时间。归档回放不推测观察条件，只走连续收盘路径。E 仅标出有广度反对、回踩限价计划、同周期同方向存在已成交 IOC 入场意图的交集。成交状态只用于事后归因。当前无法识别同组多笔单之间的逐单因果关系。

下一阶段需要独立重建冻结基线与候选组合的账户、委托、观察、风控和成本，核对替代成交、未成交与机会成本。这里没有执行收益预测，也不改变已有持仓和保护。

## 第二批命令与可选运行开关

### 1m 存档计划撮合回放（A vs G1 / G2 / E / G+E）

```bash
cd backend/astra_backend
python3 -B -m direction_review simulate \
  --venue okx --data-dir /path/to/demo-archive \
  --start 2026-12-08T00:00:00+08:00 \
  --until 2026-12-29T00:00:00+08:00 --stress
```

- 按决策完成后的下一整分钟开盘启动，限价默认严格穿价成交，同分钟止损与止盈冲突默认按不利路径先止损，使用分站已实现成交校准手续费与滑点，并内置 2 倍滑点、+1 分钟延迟和触价成交敏感性分支。
- 输出逐组收益、最大回撤、按日分块自助法 95% 区间、趋势日（11/16 日）盈利留存率、机会成本拆解与具体压力日案例追踪。

### 策略 P 离线成对预检

```bash
cd backend/astra_backend
python3 -B -m direction_review prompt-compare \
  --venue okx --data-dir /path/to/demo-archive \
  --start 2026-12-08T00:00:00+08:00 \
  --until 2026-12-29T00:00:00+08:00 \
  --prompt-library ../data/prompt_library.json --dry-run
```

### 运行时可选开关（默认全部关闭）

- `ASTRA_DIRECTION_PAUSE_ENABLED=0`：开启后由 `direction_pause.db` 持久化按站点/账户/环境/策略版本/标的/方向隔离的暂停状态，下单前与挂单清理（含 `entries_blocked=True` 分支）无旁路执行。
- `ASTRA_DIRECTION_PAUSE_RELEASE_BARS=1`：无有效观察时的备用解除连续干净 15m 收盘根数（`1` 或 `2`）。
- `ASTRA_PULLBACK_BREADTH_NO_IOC=0`：开启后在四币 VWAP 广度反对时禁止 `pullback_limit` 转 IOC 及智能追价改单。
- `ASTRA_DIRECTION_EXPERIMENT_ARM=`：非空时隔离共享信号发布通道，拒绝写入非实验总线，且从站按本地行情独立复核方向证据。
