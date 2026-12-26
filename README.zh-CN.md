<div align="center">

# AstraQuant

**面向 OKX 永续合约的自托管 AI 量化决策与执行终端**

[![Version-v1.5.0](https://img.shields.io/badge/Version-v1.5.0_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![OKX V5](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-Source--Available_(AGPL--3.0_%2B_Commons)-blue.svg?style=flat-square)](LICENSE)

[English](README.md) · **简体中文** · [三站导航门户 (astraquant.top)](https://astraquant.top) · [OKX 实盘终端 (okx.astraquant.top)](https://okx.astraquant.top) · [配套技能库 (tradeskill.si)](https://tradeskill.si)

> **版本代际说明**：此前 `v7.x–v9.5.0-beta` 统一归档为 Pre-GA 测试版本；自 **`v1.0.1`** 起进入 GA 正式版架构主线。

<br/>

![AstraQuant 实盘工作台](backend/docs/images/v920_dashboard.png)

</div>

---

## 系统定位

**AstraQuant** 是专为 **OKX USDT 本位永续合约（OKX V5 API）** 构建的自托管量化决策与自动执行系统。系统将确定性 Python 微结构因子计算、62 项 Fail-Closed 物理风控与 V3 多 Playbook / 可选大模型推理结合，提供只读公开看板与受控后台控制面。

- **公开工作台 (`/`)**：实时账户权益与保证金遥测、带 Entry / SL / 两段式分批止盈（TP1 / TP2）标线的 K 线工作台、AI 决策时序流与 CoT 审计抽屉、闭环策略复盘、宏观快讯与全量净盈亏平仓台账。
- **后台控制面 (`/admin/*`)**：内置 **AI 助手**（`/admin/agent`，提供只读诊断、全链路 Trace 归因、结构化 Key-Value Diff 提案审批、前置快照与一键回滚）以及 8 标签 **策略配置中心**（`/admin/strategy`，集中管控策略工作台、因子库、策略广场、62 项风控参数、智能委托路由、模型委员会、提示词工程、复盘记忆与交易时段）。

---

## 核心架构

```
OKX V5 行情与账户源（K 线 · 盘口深度 · 资金费率 · OI · 实时持仓）
   │
   ▼
7 梯队量化因子矩阵 (backend/scripts/factors/okx_quant_factors.py · backend/scripts/brain/packages.py::QUANT_FACTOR_TIERS)
   │  4H/1H/15M 多周期结构 · VWAP 价值区 · CVD 背离 · 盘口失衡
   ▼
决策与组合内核 (backend/scripts/ai_brain_trader.py · backend/scripts/brain/portfolio_allocator.py)
   │  V3 多 Playbook 量化优先 (Zero-Token Idle + AI 风险否决) · quant_pure · V2 双轨 · 可选委员会
   ▼
62 项 Fail-Closed 物理风控引擎 (backend/scripts/risk_constants.py)
   │  1R 风险预算 · 杠杆钳制 · 最小 R:R · 日亏熔断 · 冷静期 · 环境物理隔离
   ▼
执行与云端保护 (backend/scripts/trader/)
   │  smart 智能混合 (Post-Only 挂单 -> 超时 IOC 补齐) · 限价 · 市价
   │  两段式分批止盈 (TP1 锁利 + 止损移至保本 + TP2 追踪) · OKX 云端 OCO 条件单
   ▼
闭环运维控制面 (/admin/agent · /admin/strategy · /review)
      Playbook 记分牌 · 防过拟合回测工作台 · Shadow Runner · Diff 审批与快照回滚
```

### 核心特性

1. **对话式 AI 助手 (`/admin/agent`)**：通过只读诊断与链路归因工具直查实时持仓、近 48 周期开单漏斗拦截、风控冲突、全链路 Trace 与系统日志；所有修改以**结构化 Diff 提案卡片**呈现在对话中，确认前自动保存**前置策略快照**并支持**一键回滚**。
2. **8 标签策略配置中心 (`/admin/strategy`)**：
   - **策略工作台（Workbench）**：新建草稿默认使用 `candidate_portfolio_v3`，升级实例经对账后保留 `llm_portfolio_v2` 双轨策略，`quant_pure` 为可选策略。仓库不预置 `strategy_versions.json`。内置 Playbook 生命周期记分牌与经验晋升门禁、机会漏斗（Opportunity Funnel）、版本草稿与 Unified Diff 对比、基于本地历史库的多臂回测（含 1m 子 K 线 SL/TP 消歧与实盘校准成本）、防过拟合评估（Deflated Sharpe / CSCV PBO / 按周 Bootstrap 95% 区间与体制×标的×时段归因）、黄金压力测试、实时并行影子沙箱（Shadow Runner）与每日实盘↔回测一致性审计。
   - **风控与委托**：内置保守 / 平衡 / 激进三套预设，`limit` / `market` / `smart` 智能混合路由、**分批止盈 (Scale-Out TP1/TP2)** 开关、相关性联合在险风险上限与 62 项物理风控实时冲突审计。
   - **模型委员会**：按需启用或旁路多席位评审（`Macro` / `Tech` / `Risk` / `CIO`），支持单席位模型独立绑定、周期预算控制与自动降级至主模型。
   - **提示词**：模块化 Prompt 组装引擎，核心风控边界锁定保护，支持多套档案切换。
   - **复盘与记忆**：平仓后自动归因复盘（`self_improvement_engine.py`），经防投毒护盾过滤后按需注入后续决策。
   - **时段与任务**：支持业务时区交易时段门禁及手动触发复盘 / 对账 / 一致性审计 / 备份任务。
3. **单所专版隔离与稳定版发布**：提供 OKX V5、Gate V4 与 Binance USDⓈ-M 三个单所独立发行版；不同账户环境密钥分别加密存储并受独立门控；后台内置官方稳定版清单校验与宿主机升级流程。

---

## 界面总览

<table>
  <tr>
    <td width="50%" align="center">
      <b>实盘量化工作台</b><br/>
      <img src="backend/docs/images/v920_dashboard.png" alt="实盘工作台" />
    </td>
    <td width="50%" align="center">
      <b>AI 助手与原子变更 Diff 提案</b><br/>
      <img src="backend/docs/images/v920_admin_agent.png" alt="AI 助手控制台" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>策略配置中心与智能委托路由</b><br/>
      <img src="backend/docs/images/v920_admin_strategy.png" alt="策略配置台" />
    </td>
    <td width="50%" align="center">
      <b>AI 决策推演时序流</b><br/>
      <img src="backend/docs/images/v920_decisions.png" alt="AI 决策" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>决策详情与思维链 (CoT) 抽屉</b><br/>
      <img src="backend/docs/images/v920_cot_drawer.png" alt="CoT 决策抽屉" />
    </td>
    <td width="50%" align="center">
      <b>闭环策略复盘与经验规则</b><br/>
      <img src="backend/docs/images/v920_review.png" alt="策略复盘" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>全量平仓台账与资金费率明细</b><br/>
      <img src="backend/docs/images/v920_ledger.png" alt="交易台账" />
    </td>
    <td width="50%" align="center">
      <b>宏观资讯与多空持仓情绪</b><br/>
      <img src="backend/docs/images/v920_news.png" alt="市场快讯" />
    </td>
  </tr>
</table>

---

## 两条使用路径：先看公开看板，再自托管部署

### 路径一：浏览公开看板（零部署、只读观摩）

如只想先评估系统交互、风控拦截与策略回放，无需安装 Docker 或配置任何密钥，直接访问只读公开站点 [okx.astraquant.top](https://okx.astraquant.top)（或 [三站导航门户](https://astraquant.top)）：

- **观察风控与实时执行（`/`）**：查看账户权益/保证金遥测、持仓 K 线上的 `Entry / SL / TP1 / TP2` 保护标线，以及 AI 决策时序流与思维链（CoT）审计抽屉中的风控校验与拦截记录。
- **观察决策与因子依据（`/decisions`）**：查看 7 梯队量化因子矩阵、Trace 2.0 因果归因与当前市场结构评估。
- **观察策略回放与闭环复盘（`/review`）**：查看闭环复盘、回测/回放指标、What-If 离场实验与经验规则演进。
- **核对历史台账与文档（`/ledger`、`/news`、`/docs`）**：查看全量平仓净盈亏、资金费率明细、宏观快讯与系统手册。

> 说明：浏览公开看板属于**只读观摩**，不会连接你的交易所账户，也不代表已完成个人实例部署。

---

### 路径二：自托管部署（Docker Compose）

如需在本地或自有主机部署完整系统，请按以下清单与步骤操作：

#### 前置清单

| 准备项 | 要求说明（以当前源码与向导为准） |
|---|---|
| 代码版本 | [1.5.0 正式版功能与升级说明](backend/docs/INSIGHTS.md)。稳定安装请从 [OKX 稳定版清单](https://astraquant.top/updates/v1/okx/stable.json) 核对锁定 `tag` 与 `commit` |
| 运行环境 | **Docker + Docker Compose**（容器内置 Node 26 + Python 3.14），宿主机需 **Python 3** 以运行初始化向导 |
| 管理员口令 | 12–128 位且同时包含字母与数字的 `ASTRA_ADMIN_TOKEN`（向导留空时自动生成 24 位随机密码） |
| 模型凭证 | 任意 OpenAI 兼容 LLM 服务商的 `LLM_API_KEY`（向导预设支持 DeepSeek / OpenRouter / OpenAI / 硅基流动 / 自定义 Base URL，也可先跳过、启动后在 `/admin/llm` 配置） |
| OKX 凭证 | OKX V5 `API Key / Secret Key / Passphrase`（权限仅勾选读取与合约交易，切勿开启提币；也可先跳过、启动后在 `/admin/security` 加密保存） |

#### 部署与初始化步骤

```bash
TAG='清单中的标签'
COMMIT='清单中的完整提交SHA'
git clone --branch "$TAG" --single-branch https://github.com/0xethanq/astra-quant-agent.git &&
  cd astra-quant-agent && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

# 1. 生成配置模板
cp backend/env.example backend/.env
chmod 600 backend/.env

# 2. 运行交互式初始化向导（[1/4] 交易环境与 API 凭据；[2/4] 模型凭证；[3/4] 风控基线；[4/4] 管理员口令）
#    无交互终端可使用 --non-interactive（写入默认基线并生成 24 位随机管理员口令）
python3 backend/scripts/setup_wizard.py

# 3. 构建并启动服务（backend 仅绑定 127.0.0.1:8080，连同 gateway 守护进程）
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build
```

#### 部署后核验方法

1. **核验健康接口**：
   ```bash
   curl -s http://127.0.0.1:8080/api/v1/health
   ```
   确认返回 `"status": "ok"`、`"edition": "okx"`（若尚未填入完整 OKX API 三元组，`okx_configured` 为 `false`，系统处于 Fail-Closed 状态，拒绝发单）。
2. **核验后台登录与连通性**：
   - 打开 `http://127.0.0.1:8080/admin/login`，使用用户名 `admin` 与 `ASTRA_ADMIN_TOKEN` 登录。
   - 在 **模型连接**（`/admin/llm`）核对或补填 LLM API Key；在 **交易所与账户**（`/admin/security`）确认当前账户环境与 API 凭据，并点击「检测」验证连通性。
   - 如仅需先观察看板与行情雷达、暂不执行开仓，可在 `backend/config/.env` 中保持 `ASTRA_TRADING_PAUSED=1`。

Compose 首次启动或升级时会将 `backend/.env` 导入共享路径 `backend/config/.env`，后续宿主机手动修改请编辑该共享文件。后端默认绑定回环地址；使用反向代理时请配置 `ASTRA_TRUSTED_PROXIES` 并在反代侧由可信客户端地址设置 `X-Forwarded-For`。

稳定版升级流程见 [稳定版发布与宿主机升级](backend/docs/STABLE_RELEASES.md)，守护进程与数据库故障恢复见 [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md)。

---

## 生态矩阵：单所专版与 TradeSkill

| 项目 | 在线入口 | GitHub 仓库 | TradeSkill 配套 |
| --- | --- | --- | --- |
| **AstraQuant · OKX V5** | [okx.astraquant.top](https://okx.astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [OKX 技能专区](https://tradeskill.si/exchanges/okx.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=okx) |
| **AstraQuant · Gate V4** | [gate.astraquant.top](https://gate.astraquant.top) | [0xethanq/astra-quant-gate](https://github.com/0xethanq/astra-quant-gate) | [Gate 技能专区](https://tradeskill.si/exchanges/gate.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=gate) |
| **AstraQuant · Binance USDⓈ-M** | [bn.astraquant.top](https://bn.astraquant.top) | [0xethanq/astra-quant-binance](https://github.com/0xethanq/astra-quant-binance) | [Binance 技能专区](https://tradeskill.si/exchanges/binance.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=binance) |
| **AstraQuant · 三站门户** | [astraquant.top](https://astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [统一门户](https://astraquant.top) · [TradeSkill](https://tradeskill.si) |
| **TradeSkill 技能库** | [tradeskill.si](https://tradeskill.si) | [0xethanq/crypto-trading-skills](https://github.com/0xethanq/crypto-trading-skills) | [164 技能与返佣计算器](https://tradeskill.si/rebates.html) |

如需在 **Claude Code**、**Cursor**、**Codex** 或 **Windsurf** 内直接交互式查盘或调用交易所工具，可搭配使用 [TradeSkill](https://tradeskill.si)（`npx skills add 0xethanq/crypto-trading-skills`）。

---

## 目录结构

```
astra-quant-agent/
├── backend/
│   ├── astra_backend/       # FastAPI 控制面、AI 助手引擎、风控/模型/备份路由
│   ├── astra_gateway/       # 密钥加密库、多通道通知网关与自动备份守护
│   ├── scripts/             # 交易主循环、7 梯队行情雷达、执行路由与自进化引擎
│   ├── docs/images/         # 系统文档与大屏截图资源（挂载至 /images/*）
│   └── tests/               # 离线单元测试与架构/安全/文档审计门禁
├── frontend/
│   ├── src/views/dashboard/ # 公开终端视图（/、/decisions、/news、/review、/ledger）
│   ├── src/views/admin/     # 后台工作台（/admin/agent、/admin/strategy、/admin/llm 等）
│   ├── src/views/docs/      # 应用内交互式系统文档（/docs）
│   └── tests/               # 前端设计令牌、i18n 与死 UI 检查门禁
├── Dockerfile               # Node 26 + Python 3.14 多阶段构建配置
└── docker-compose.yml       # 单机容器编排配置
```

---

## 代码结构入口

各子系统职责分层与开发约定见下列入口文档：

> 注意：仓库中从未存在 `OPENCODE.md`，请勿按该文件名查找规则，请以下表文档为准。

| 文档路径 | 用途说明 |
|---|---|
| `backend/astra_backend/README.md` | 后端分层约定（L0 门面、L1 装配、L2 路由、L3 领域服务及新文件放置规则） |
| `backend/scripts/README.md` | 交易主循环、雷达与各个后台脚本中，哪个是入口/守护与运行态契约 |
| `frontend/src/components/admin/README.md` | 前端组件与状态管理、composables 复用及 UI 门禁约定 |
| `RECOVERY_GUIDE.md` | 紧急止损/停盘、服务重启与台账对账恢复指南 |

文档与基线校验门禁：
- `backend/tests/audit/test_directory_docs_current.py`（核对子系统文档表、守护入口与结构章节）
- `backend/tests/core/test_readme_baseline_numbers.py`（校验 README 中记录的测试基线例数）

---

## 公开页面访问统计与隐私边界（自托管默认零跟踪）

- **自托管 / 默认构建**：`ASTRA_OFFICIAL_BUILD=0` 且 `CF_WEB_ANALYTICS_TOKEN` 为空，前端不加载任何第三方统计脚本、无弹窗，后端保持严格的 `script-src 'self'` / `connect-src 'self'` CSP。
- **官方托管公开页（Cloudflare Web Analytics）**：无 Cookie、无弹窗，仅当同时满足显式官方开关 `ASTRA_OFFICIAL_BUILD=1`、显式配置的官方 HTTPS `ASTRA_SITE_URL`、合法 32 位十六进制 Token（各专版内置官方 Token，亦可通过 `CF_WEB_ANALYTICS_TOKEN` 显式覆盖）、请求域名精确命中官方白名单（`astraquant.top`、`okx.astraquant.top`、`gate.astraquant.top`、`bn.astraquant.top`）及公开展示/文档页（`/`、`/decisions`、`/news`、`/review`、`/ledger`、`/docs`）时加载 `static.cloudflareinsights.com/beacon.min.js`。
- **敏感页面隔离**：`/admin`、`/admin/login`、`/login`、`/api/*` 永远不加载统计且强制收紧 CSP；SPA 从公开页切入登录/后台路由时立即移除已注入脚本。

---

## 跨所共享信号总线（零 LLM 从站）

同机部署 OKX / Gate / Binance 三端时，可通过 `docker-compose.override.yml` 挂载共享目录，由主站（`publisher`）统一运行 LLM 推理，从站（`subscriber`）以零 LLM 成本消费脱敏规范信号并独立执行风控与仓位计算：

```yaml
# docker-compose.override.yml（主站示例）
services:
  backend:
    volumes:
      - /opt/astra-shared-signals:/shared-signals
    environment:
      ASTRA_SHARED_SIGNAL_ROLE: publisher
      ASTRA_SHARED_SIGNAL_FILE: /shared-signals/latest_signal.json
```

从站只需设置 `ASTRA_SHARED_SIGNAL_ROLE: subscriber`。从站会在信号文件旁原子写入脱敏心跳（`.subscriber.<venue>.json`），主站控制面 `/admin/strategy` 与 `/admin/llm` 自动聚合三端同步延迟、漂移跳过计数与累计节省 LLM 费用。

---

## 品牌与历史兼容标识

对外品牌统一为 **AstraQuant**，内部包名与环境变量前缀统一为 `astra`（`astra_backend`、`astra_gateway`、`ASTRA_*`）。以下历史兼容标识为有意保留：

- `t-r20sl*`：交易所端存量保护挂单前缀识别符（`backend/scripts/tag_markers.py`）。
- `R20GCM2`：旧版加密备份归档魔数头（`backend/scripts/backup_runtime.py`），保障历史备份可恢复。
- `/opt/r20-quantum-trader` 及迁移文档中提及的旧部署路径与 Grafana UID 标识。

---

## 许可协议与风险提示

本项目采用**源码可用，附商业限制**（Source-Available with Commercial Restrictions）模式发布，受 [LICENSE（GNU AGPL-3.0 + Commons Clause v1.0 + Anti-Scam 特约附则）](LICENSE) 全文约束，**不属于 OSI 定义的自由/开源许可证**：

- **允许范围**：个人学习、内部研发、私有部署与透明审计可免费使用。
- **商业限制与合规核验**：依据 [LICENSE](LICENSE) 中的 Commons Clause v1.0（第 15–23 行）与特约附则，未经授权禁止售卖本软件或将其用于收费托管（SaaS/代运维）、转售、订阅、会员制、付费咨询、付费信号播报或金融欺诈用途。开展任何收费托管、转售或订阅服务前，须先核实权利主体（`AstraQuant Team`）、取得事先书面商业授权，并同步核查 AGPL-3.0 第 13 条面向网络交互用户提供完整对应源码（Corresponding Source）的义务。

> **风险提示**：加密货币永续合约具有高波动与杠杆放大风险。请审慎配置风控参数与止损保护，妥善保管管理员密码、API 密钥与备份私钥，切勿将敏感凭据提交至公共仓库。
