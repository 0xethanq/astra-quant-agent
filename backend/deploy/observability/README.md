# ASTRA 观测栈（Prometheus + Grafana）

把后端 `/api/v1/admin/metrics` 的指标变成**会响的入口**：告警规则 + 面板 + 抓取配置。

| 文件 | 作用 |
|---|---|
| `prometheus.yml` | 抓取配置（指标端点使用专用令牌，令牌通过文件注入） |
| `alerts.yml` | 告警规则（**23 条**，每条对应一次**真实发生过**的故障形态） |
| `grafana-dashboard.json` | Grafana 面板（导入即用；UID `astra-quant-trader`；**20 个面板 / 41 条查询**） |
| `grafana-datasource.yml` / `grafana-dashboards.yml` | Grafana 自动配置（数据源 + 面板加载） |
| `docker-compose.yml` | Prometheus + Alertmanager + Grafana（端口**只绑 127.0.0.1**） |

## 快速开始

1. 生成独立随机令牌，写入后端共享配置 `backend/config/.env` 的 `ASTRA_METRICS_TOKEN`。首次启动前可写入 `backend/.env`。
2. 将相同令牌写入 `backend/deploy/observability/metrics_token`，或用 `ASTRA_METRICS_TOKEN_FILE` 指定文件。在 Linux 上，将文件设为 Prometheus 容器用户（UID 65534）可读的 0400。重建或重启 AstraQuant 后端以加载令牌。
3. 先启动主 Compose 栈，再启动监控栈。Prometheus 通过主栈创建的 `astra-metrics` 网络抓取，后端宿主机端口仍绑定回环地址。

```sh
ASTRA_GRAFANA_PASSWORD='<设置 Grafana 管理密码>'   docker compose -f backend/deploy/observability/docker-compose.yml up -d
```

Prometheus 目标页在 `http://127.0.0.1:9090/targets`，Grafana 在 `http://127.0.0.1:3000`，Alertmanager 在 `http://127.0.0.1:9093`。如需外部通知，通过 `ASTRA_ALERTMANAGER_CONFIG` 挂载包含通知接收器的配置。

## 告警一览（写清"响了要做什么"）

| 告警 | 条件 | 严重度 | 收到后先看什么 |
|---|---|---|---|
| `ASTRABackendDown` | `up{job="astra-backend"} == 0` 持续 3m | critical | 进程是否活着、端口是否通、401 说明令牌失效/未注入 |
| `ASTRAMetricsSourceMissing` | 某**必需**源 `source_ok{required="1"} == 0` 持续 10m | warning | 该源对应文件是否存在、写入方（worker）是否在跑 |
| `ASTRAMarketDataSnapshotStale` | 快照年龄 > 45m 持续 5m | critical | **worker 周期是否还在跑**（15 分钟一轮，超 3 轮没写就是断了） |
| `ASTRAMarketDataFetchFailures` | 15m 内失败增量 > 0 持续 5m | warning | 失败 kind 与 `last_error`（日志里每类只打一次，含交易所原始 code/msg） |
| `ASTRAMarketDataNoRecentSuccess` | 某 kind 距上次成功 > 30m | critical | 该链路是否全断（ticker/candles 断 ⇒ 主脑会因数据无效停开新仓） |
| `ASTRAMarketDataLatencyHigh` | p95 > 3s 持续 15m | warning | 尾延时抬升通常是失败前兆（超时上限 3.5s） |
| `ASTRAVenueInstrumentsFailing` | 某所失败标的数 > 0 持续 30m | warning | 该所行情不完整 ⇒ 不应作为决策依据 |
| `ASTRAVenueHealthStale` | `venue_health.json` 超 45m 未更新 | warning | 同 worker 断档（与行情快照同一个写入周期） |
| `ASTRAModelCallFailureRate` | 1h 成功率 < 80% 且样本 > 5 持续 15m | warning | 模型/密钥/额度；连续失败会同时走 AI 健康告警 |
| `ASTRAMarketStreamSilent` | 某所曾收到 tick 但已静默 > 90s 持续 5m | critical | 该所流是否被静默（上游订阅静默的实际形态）；**没部署探测时此序列不存在，不会误报** |
| `ASTRAMarketStreamParseErrors` | 15m 内帧解析失败 > 0 持续 5m | warning | 上游是否改了字段/频道格式（REST 取数不受影响） |
| `ASTRAMarketStreamConnectErrors` | 15m 内连接/订阅错误 > 2 持续 5m | warning | 连错域、合约名拼错、『已连接但零数据帧』 |
| `ASTRARiskLimitMissing` | `count(astra_risk_limit) < 10` 持续 30m | warning | `risk_constants` 是否改名/导入失败（取不到就跳过，不补 0） |
| `ASTRAProtectionWatchdogStale` | `astra_protection_watchdog_age_seconds > 300` 持续 3m | warning | 30s 云端保护看门狗进程与 `protection_watchdog_state.json` 更新状况 |
| `ASTRAProtectionWatchdogErrors` | `astra_protection_watchdog_errors_count > 0` 持续 2m | critical | 看门狗修复/续期失败详情及裸露持仓保护 LEG 状态 |
| `ASTRACircuitBreakerActive` | `astra_circuit_breaker_active == 1` 持续 1m | critical | `circuit_breaker.json` 触发原因（暴跌/日亏/WS 警报）与恢复时间 |
| `ASTRAExecutionUnprotectedIntents` | `astra_execution_order_intents_unprotected > 0` 持续 2m | critical | `astra_trace.db` 中 `protection_state` 异常委托及对应交易所条件单 |
| `ASTRAGatewayDeliveryBacklog` | `sum(astra_gateway_deliveries_backlog{status=~"pending\|retry\|failed"}) > 20` 持续 10m | warning | 通知渠道连通性与 `astra_gateway.worker` 投递日志 |
| `ASTRAParityDriftDetected` | `astra_parity_drift_alerts_count > 0` 持续 5m | warning | 实盘意图或成交滑点与回放引擎偏差，核对策略工作台一致性对账卡片 |
| `ASTRAParityAuditStale` | `astra_parity_checked_cycles > 0` 且 `astra_parity_audit_age_seconds > 129600` 持续 15m | warning | `parity_audit_latest.json` 超 36h 未刷新，检查每日 `parity_audit` 调度任务 |
| `ASTRALLMModelFailureSpike` | 1h 单模型调用 >= 4 且失败率 > 25% 持续 10m | warning | 该模型供应商配额、代理连通性及备用模型切换配置 |
| `ASTRALLMDailyCostHigh` | 24h 估算费用增量 > $15 持续 10m | warning | 投委会辩论预算（`ASTRA_COUNCIL_CYCLE_BUDGET_USD`）与异常高频事件唤醒 |
| `ASTRAWSSidecarStale` | `source="market_stream"` 启用且快照滞后 > 120s 持续 3m | warning | `market_stream_health.json` 滞后，检查 WS 行情旁车连接状态（已自动回退 REST） |

阈值都是可调的，但**别调成"永远不响"**：第 137 刀那次 30 小时无信号，代价是约 30 小时不开新仓。

## 反漂移门（重要）

`backend/tests/ops/test_observability_artifacts.py` 把本目录的三个文件与**真实渲染结果**
（`backend/astra_backend/metrics.py::render_prometheus`）**双向对齐**：

- 面板/告警引用的每个 `astra_*` 族名必须真实产出（否则图静默空白、**告警永不触发**）；
- 真实产出的每个族名必须上面板/告警，或显式登记进测试里的 `INTENTIONALLY_UNUSED`。

所以：**在 `metrics.py` 里改族名，必须同步改这里**，否则 `pytest` 立刻翻红。
新增族时也要同步 `_full_snapshot()` 夹具，否则反漂移门会失去覆盖。

## 本目录的验证边界（诚实说明）

- ✅ 已在本机验证：面板 JSON 结构（stdlib `json`）、族名双向对齐、告警四要素
  （`expr`/`for`/`severity`/`annotations`）、括号平衡、令牌无字面量、compose 引用文件存在、
  端口只绑本机、保留期已设。
- ❌ **未在本机验证**（本机没有 `docker`/`promtool`/`pyyaml`，已实测）：
  YAML 通用语法、PromQL 语义、镜像可用性。部署机上请补：
  ```sh
  promtool check rules backend/deploy/observability/alerts.yml
  docker compose -f backend/deploy/observability/docker-compose.yml config -q
  ```
  本门的 YAML 校验是**窄结构**校验（按这几个文件的实际形态），不是 YAML 解析器。
