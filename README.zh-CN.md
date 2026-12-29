<div align="center">

# AstraQuant

<a href="https://github.com/0xethanq"><img src="https://raw.githubusercontent.com/0xethanq/0xethanq/main/assets/fay.png" width="36" height="36" align="absmiddle" alt="" /> 维护者 小菲鹅 FAY</a>

**从交易信号到成交记录，每一步都能查。**

自托管的 OKX 永续合约交易终端。你设定交易条件与风险上限，AI 复核候选，执行引擎核对报价和仓位。

[打开只读看板](https://okx.astraquant.top/) · [查看 AI 决策](https://okx.astraquant.top/decisions) · [部署指南](https://okx.astraquant.top/docs) · [English](README.md)

[![Version-v1.7.2](https://img.shields.io/badge/Version-v1.7.2_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![OKX V5](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-Source--Available_(AGPL--3.0_%2B_Commons)-blue.svg?style=flat-square)](LICENSE)

![AstraQuant 看板](backend/docs/images/v920_dashboard.png)

</div>

---

## 先看一笔交易

无需登录或 API 密钥。打开 [AI 决策](https://okx.astraquant.top/decisions)，挑一个合约，记下时间与方向，再到 [交易台账](https://okx.astraquant.top/ledger) 核对成交和费用。决策获批后，风控仍可拦截订单。也可以切换到 [Gate 或 Binance 看板](https://astraquant.top/)。

价差赚了 3.20 USDT，为什么结算后反而亏了 0.15？[用两分钟核对一笔交易](backend/docs/TRADE_CHECK.zh-CN.md)，跟着示例算一遍，无需开户或安装。

## 为什么有信号却没有开仓？

以套件广场的 **顺势回踩** 为例。4 小时均线确定方向，15 分钟放量收复成交量加权均价（VWAP）才产生候选。AI 可以放行、减小风险或否决。即使模型放行，报价偏离过远或跨过下一根收盘，系统也会跳过入场。

在自托管后台打开 **策略配置 → 套件广场**，查看并导入预设。导入后默认停用，建议风控参数可单独选择。先在模拟环境核对决策与订单。[查看因子、提示词与拒单条件](backend/docs/STRATEGY_STARTERS.md)

## 架构说明

```
OKX V5 行情与账户源（K 线 · 盘口深度 · 资金费率 · OI · 实时持仓）
   │
   ▼
多周期行情因子 (backend/scripts/factors/okx_quant_factors.py · backend/scripts/brain/packages.py::QUANT_FACTOR_TIERS)
   │  4H/1H/15M 趋势结构 · VWAP 价值区 · CVD 背离 · 盘口失衡
   ▼
决策与组合模块 (backend/scripts/ai_brain_trader.py · backend/astra_backend/brain/portfolio_allocator.py)
   │  V3 规则优先候选（无候选不调模型 + AI 风险复核） · quant_pure · V2 双轨 · 可选委员会
   ▼
风控检查（62 项风控参数，默认拦截 · backend/scripts/risk_constants.py）
   │  1R 风险预算 · 杠杆上限 · 最小盈亏比 · 日亏熔断 · 冷静期 · 环境隔离
   ▼
执行与交易所保护单 (backend/scripts/trader/)
   │  smart（Post-Only 挂单 -> 超时 IOC 补齐） · 限价 · 市价
   │  两段式分批止盈（TP1 锁利 + 止损移至保本 + TP2 追踪） · OKX 云端 OCO 条件单
   ▼
后台控制面 (/admin/agent · /admin/strategy · /review)
      Playbook 统计 · 本地历史回放 · Shadow Runner · 配置变更对比与快照回滚
```

### 主要功能

1. **AI 助手 (`/admin/agent`)**：通过只读工具查看实时持仓、近期开单拦截原因、策略启用与成交核对汇总、风控冲突、决策链路与系统日志；所有配置修改先生成 **Diff 提案卡片**，确认前自动保存**策略快照**并支持**回滚**。
2. **8 标签策略配置中心 (`/admin/strategy`)**：
   - **策略工作台（Workbench）**：新建草稿默认使用 `candidate_portfolio_v3`，升级实例经对账后保留 `llm_portfolio_v2` 双轨策略，`quant_pure` 为可选纯规则策略。仓库不预置 `strategy_versions.json`。包含 Playbook 统计与晋升门槛、机会漏斗、版本草稿与 Unified Diff 对比、本地历史回放（含 1m 子 K 线 SL/TP 顺序校验与实盘校准成本）、样本外检查（Deflated Sharpe / CSCV PBO / 按周 Bootstrap 95% 区间与市场状态×标的×时段拆解）、固定场景回归测试、并行影子沙箱（Shadow Runner）与每日实盘/回放一致性检查。
   - **风控与委托**：内置保守 / 平衡 / 激进三套预设，`limit` / `market` / `smart` 委托路由、**分批止盈 (Scale-Out TP1/TP2)** 开关、相关性联合在险风险上限与 62 项风控参数冲突检查。
   - **模型委员会**：按需启用或旁路多席位评审（`Macro` / `Tech` / `Risk` / `CIO`），支持单席位模型独立绑定、周期预算控制与自动降级至主模型。
   - **提示词**：模块化 Prompt 组装与编辑，核心风控边界锁定保护，支持多套档案切换。
   - **复盘与记忆**：平仓后自动归因复盘（`self_improvement_engine.py`），经规则校验过滤后按需注入后续决策。
   - **时段与任务**：支持业务时区交易时段门禁及手动触发复盘 / 对账 / 一致性检查 / 备份任务。
3. **单所专版隔离与版本发布**：提供 OKX V5、Gate V4 与 Binance USDⓈ-M 三个单所独立版本；不同账户环境密钥分别加密存储并受独立门控；后台支持按稳定版清单核验并升级。

---

## 界面总览

<table>
  <tr>
    <td width="50%" align="center">
      <b>行情与持仓看板</b><br/>
      <img src="backend/docs/images/v920_dashboard.png" alt="行情与持仓看板" />
    </td>
    <td width="50%" align="center">
      <b>AI 助手与配置变更对比</b><br/>
      <img src="backend/docs/images/v920_admin_agent.png" alt="AI 助手控制台" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>策略配置与委托路由</b><br/>
      <img src="backend/docs/images/v920_admin_strategy.png" alt="策略配置台" />
    </td>
    <td width="50%" align="center">
      <b>AI 决策记录</b><br/>
      <img src="backend/docs/images/v920_decisions.png" alt="AI 决策" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>决策详情与风险审查</b><br/>
      <img src="backend/docs/images/v920_cot_drawer.png" alt="决策详情" />
    </td>
    <td width="50%" align="center">
      <b>策略复盘与规则记录</b><br/>
      <img src="backend/docs/images/v920_review.png" alt="策略复盘" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>平仓台账与资金费明细</b><br/>
      <img src="backend/docs/images/v920_ledger.png" alt="交易台账" />
    </td>
    <td width="50%" align="center">
      <b>市场快讯与多空持仓比</b><br/>
      <img src="backend/docs/images/v920_news.png" alt="市场快讯" />
    </td>
  </tr>
</table>

---

## 两条使用路径：先看公开看板，再自托管部署

### 路径一：浏览公开看板（无需部署，只读）

如只想先查看界面、风控拦截与策略回放，无需安装 Docker 或配置任何密钥，直接访问只读公开站点 [okx.astraquant.top](https://okx.astraquant.top)（或 [三站导航门户](https://astraquant.top)）：

- **查看持仓与风控（`/`）**：查看账户余额/保证金、持仓 K 线上的 `Entry / SL / TP1 / TP2` 标线，以及 AI 决策记录与详情抽屉中的风控校验和拦截原因。
- **查看决策与因子（`/decisions`）**：查看多周期行情因子数据、决策链路记录与市场状态评估。
- **查看回放与复盘（`/review`）**：查看平仓复盘、回测/回放指标、What-If 离场对比与规则记录。
- **查看台账与文档（`/ledger`、`/news`、`/docs`）**：查看平仓净盈亏、资金费明细、市场快讯与使用文档。

> 说明：公开看板仅为**只读展示**，不会连接你的交易所账户，也不代表已完成个人实例部署。

---

### 路径二：自托管部署（Docker Compose）

如需在本地或自有主机部署完整系统，请按以下清单与步骤操作：

#### 前置清单

| 准备项 | 要求说明（以当前源码与向导为准） |
|---|---|
| 代码版本 | [1.7.2 源码功能与升级说明](backend/docs/INSIGHTS.md)。稳定安装请从 [OKX 稳定版清单](https://astraquant.top/updates/v1/okx/stable.json) 核对锁定 `tag` 与 `commit` |
| 运行环境 | **Docker + Docker Compose**（容器内置 Node 26 + Python 3.14），宿主机需 **Python 3.14** 以运行初始化向导 |
| 管理员口令 | 12–128 位且同时包含字母与数字的 `ASTRA_ADMIN_TOKEN`（向导留空时自动生成 24 位随机密码） |
| 模型凭证 | 任意 OpenAI 兼容 LLM 服务商的 `LLM_API_KEY`（向导预设支持 DeepSeek / OpenRouter / OpenAI / 硅基流动 / 自定义 Base URL，也可先跳过、启动后在 `/admin/llm` 配置） |
| OKX 凭证 | OKX V5 `API Key / Secret Key / Passphrase`（权限仅勾选读取与合约交易，切勿开启提币；也可先跳过、启动后在 `/admin/security` 加密保存） |

#### 部署与初始化步骤

```bash
set -eu
git --version
python3 --version
docker info >/dev/null
docker compose version
TAG='清单中的标签'
COMMIT='清单中的完整提交SHA'
git clone --branch "$TAG" --single-branch https://github.com/0xethanq/astra-quant-agent.git &&
  cd astra-quant-agent && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

# 1. 生成配置模板
test ! -e backend/.env && test ! -e backend/config/.env || exit 1
umask 077
cp backend/env.example backend/.env

# 2. 运行交互式初始化向导（[1/4] 交易环境与 API 凭据；[2/4] 模型凭证；[3/4] 风控基线；[4/4] 管理员口令）
#    无交互终端可使用 --non-interactive（写入默认基线并生成 24 位随机管理员口令）
python3 backend/scripts/setup_wizard.py

# 3. 构建并启动服务（backend 仅绑定 127.0.0.1:8080，连同 gateway 守护进程）
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait --wait-timeout 180
docker compose ps
```

仅在全新目录执行上面的命令。清单版本为空时停止安装。需要 Git、curl、支持 `--wait` 的 Compose v2 和可用的宿主机端口。首次建议跳过密钥，在后台加密录入。宿主机向导的交易所探测需安装后端依赖，可改用后台「检测」。非交互模式仅补充缺失值，管理员初始密码保存在种子文件中。不要重新复制模板覆盖已有实例。

#### 部署后核验方法

1. **核验健康接口**：
   ```bash
   curl -fsS http://127.0.0.1:8080/api/v1/health
   ```
   确认返回 `"status": "ok"`、`"edition": "okx"`（若尚未填入完整 OKX API 三元组，`okx_configured` 为 `false`，系统处于 Fail-Closed 状态，拒绝发单）。
2. **核验后台登录与连通性**：
   - 打开 `http://127.0.0.1:8080/admin/login`，使用用户名 `admin` 与 `ASTRA_ADMIN_TOKEN` 登录。
   - 在 **模型连接**（`/admin/llm`）核对或补填 LLM API Key；在 **交易所与账户**（`/admin/security`）确认当前账户环境与 API 凭据，并点击「检测」验证连通性。
   - 仅观察时，在后台确认「暂停新开仓」已打开。已保存的 `data/trading_settings.json` 优先于 `.env`。

Compose 仅在共享文件不存在时会将 `backend/.env` 导入共享路径 `backend/config/.env`，后续宿主机手动修改请编辑该共享文件。后端默认绑定回环地址；使用反向代理时请配置 `ASTRA_TRUSTED_PROXIES` 并在反代侧由可信客户端地址设置 `X-Forwarded-For`。

稳定版升级流程见 [稳定版发布与宿主机升级](backend/docs/STABLE_RELEASES.md)，守护进程与数据库故障恢复见 [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md)。

首次默认暂停开仓。确认后台版本、双容器健康、网关心跳、账户模式及持仓挂单，再决定是否解除暂停。健康接口只报告配置存在性。升级时保留原暂停状态记录，按升级手册切换。源码、Windows 与跨机部署见[迁移指南](MIGRATION_GUIDE.md)。

---

## 其他交易所专版与配套工具

| 项目 | 在线入口 | GitHub 仓库 | TradeSkill 配套 |
| --- | --- | --- | --- |
| **AstraQuant · OKX V5** | [okx.astraquant.top](https://okx.astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [OKX 技能专区](https://tradeskill.si/exchanges/okx.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=okx) |
| **AstraQuant · Gate V4** | [gate.astraquant.top](https://gate.astraquant.top) | [0xethanq/astra-quant-gate](https://github.com/0xethanq/astra-quant-gate) | [Gate 技能专区](https://tradeskill.si/exchanges/gate.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=gate) |
| **AstraQuant · Binance USDⓈ-M** | [bn.astraquant.top](https://bn.astraquant.top) | [0xethanq/astra-quant-binance](https://github.com/0xethanq/astra-quant-binance) | [Binance 技能专区](https://tradeskill.si/exchanges/binance.html) · [返佣说明](https://tradeskill.si/rebates.html?venue=binance) |
| **AstraQuant · 三站门户** | [astraquant.top](https://astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [统一门户](https://astraquant.top) · [TradeSkill](https://tradeskill.si) |
| **TradeSkill 技能库** | [tradeskill.si](https://tradeskill.si) | [0xethanq/crypto-trading-skills](https://github.com/0xethanq/crypto-trading-skills) | [164 技能与返佣计算器](https://tradeskill.si/rebates.html) |

部分注册链接含邀请码，项目方可能获得交易手续费分成。是否使用由你决定，具体规则以交易所页面为准。


如需在 **Claude Code**、**Cursor**、**Codex** 或 **Windsurf** 内直接交互式查盘或调用交易所工具，可搭配使用 [TradeSkill](https://tradeskill.si)（`npx skills add 0xethanq/crypto-trading-skills`）。

---

## 目录结构

```
astra-quant-agent/
├── backend/
│   ├── astra_backend/       # FastAPI 控制面、AI 助手引擎、风控/模型/备份路由
│   ├── astra_gateway/       # 密钥加密存储、多通道通知与备份调度
│   ├── scripts/             # 交易主循环、行情因子采集、委托执行与复盘模块
│   ├── docs/images/         # 文档截图资源（挂载至 /images/*）
│   └── tests/               # 离线单元测试与架构/安全/文档审计门禁
├── frontend/
│   ├── src/views/dashboard/ # 公开页面（/、/decisions、/news、/review、/ledger）
│   ├── src/views/admin/     # 后台页面（/admin/agent、/admin/strategy、/admin/llm 等）
│   ├── src/views/docs/      # 应用内使用文档（/docs）
│   └── tests/               # 前端样式、i18n 与回归检查门禁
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

## 公开页面访问统计与隐私边界（默认关闭）

- **自托管 / 默认构建**：`ASTRA_OFFICIAL_BUILD=0` 且 `CF_WEB_ANALYTICS_TOKEN` 为空，前端不加载任何第三方统计脚本、无弹窗，后端保持严格的 `script-src 'self'` / `connect-src 'self'` CSP。
- **官方托管公开页（Cloudflare Web Analytics）**：无 Cookie、无弹窗，仅当同时满足显式官方开关 `ASTRA_OFFICIAL_BUILD=1`、显式配置的官方 HTTPS `ASTRA_SITE_URL`、合法 32 位十六进制 Token（各专版内置官方 Token，亦可通过 `CF_WEB_ANALYTICS_TOKEN` 显式覆盖）、请求域名精确命中官方白名单（`astraquant.top`、`okx.astraquant.top`、`gate.astraquant.top`、`bn.astraquant.top`）及公开页（`/`、`/decisions`、`/news`、`/review`、`/ledger`、`/docs`）时加载 `static.cloudflareinsights.com/beacon.min.js`。
- **敏感页面隔离**：`/admin`、`/admin/login`、`/login`、`/api/*` 永远不加载统计且强制收紧 CSP；SPA 从公开页切入登录/后台路由时立即移除已注入脚本。

---

## 跨所共享信号（从站免重复调用模型）

同机部署 OKX / Gate / Binance 三端时，可通过 `docker-compose.override.yml` 挂载共享目录，由主站（`publisher`）统一运行 LLM 推理，从站（`subscriber`）消费脱敏信号、不再重复调用模型，并独立执行本地风控与仓位计算：

每个专版使用独立目录及项目名，默认宿主端口依次为 8080、8081、8082，可在各仓库根 `.env` 设置 `ASTRA_HOST_PORT`。在每个实例的 `docker-compose.override.yml` 写入以下挂载。共享目录须允许容器 UID 10001 读写，严禁共享账户数据目录。

```yaml
services:
  backend:
    volumes:
      - /opt/astra-shared-signals:/shared-signals
  gateway:
    volumes:
      - /opt/astra-shared-signals:/shared-signals
```

在各实例的 `backend/config/.env`（首次启动前用 `backend/.env`）中设置 `ASTRA_SHARED_SIGNAL_FILE=/shared-signals/latest_signal.json`，仅一台设置 `ASTRA_SHARED_SIGNAL_ROLE=publisher`，其余设置 `ASTRA_SHARED_SIGNAL_ROLE=subscriber`。重新创建两个服务，检查信号文件和从站心跳时间是否持续更新。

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
