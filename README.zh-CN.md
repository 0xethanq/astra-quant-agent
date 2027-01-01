<div align="center">

# AstraQuant

<a href="https://github.com/0xethanq"><img src="https://raw.githubusercontent.com/0xethanq/0xethanq/main/assets/fay.png" width="36" height="36" align="absmiddle" alt="" /> 维护者 小菲鹅 FAY</a>

**1 套主策略，最多 5 套影子同跑。先看它们在同一段行情里怎么做，再决定是否切换。**

AstraQuant 是自托管的 OKX 永续合约交易系统。交易模型按策略周期评估整个标的池，执行层核对资金和报价，后台 Agent 帮你查明决策、委托与成交之间的差异。

[影子同跑](#影子同跑) · [策略套件与回放](backend/docs/STRATEGY_STARTERS.md) · [Agent 使用指南](backend/docs/AGENT_GUIDE.md) · [提示词编写](backend/docs/PROMPT_GUIDE.md)

[打开只读看板](https://okx.astraquant.top/) · [查看 AI 决策](https://okx.astraquant.top/decisions) · [部署指南](https://okx.astraquant.top/docs) · [English](README.md)

[![Version-v2.0.0](https://img.shields.io/badge/Version-v2.0.0_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![OKX V5](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-Source--Available_(AGPL--3.0_%2B_Commons)-blue.svg?style=flat-square)](LICENSE)

</div>

---

## 影子同跑

假设主策略在等回踩，价格却放量突破了。突破策略会追进去吗？如果它进了，随后那次回落会不会触发止损？

在自托管后台的 **策略中心 → 策略运行**，保留当前主跑，让候选策略跟随后续行情。每套影子按自己的周期调用模型，独立记录虚拟本金、挂单、持仓和成交。**影子不会向交易所发单。** 只有主跑能按账户的实盘或模拟盘设置交易，开启影子不会暂停主跑。

### 第一次同跑

1. 核对账户、交易环境和开仓开关，确认交易进程和后台服务都在运行。在 **预算与本金设置** 里设置新影子的虚拟本金、每日总预算和单套累计上限。影子调用模型可能产生真实费用。
2. 在 **套件市场** 导入候选，回到 **策略运行** 勾选「跑影子」，打开 **多策略影子并行**。还有内置套件未导入且名额足够时，也可以直接点 **导入并开启影子对比**。快捷导入沿用本机风控，账户覆盖仍优先。
3. 等待行情和首次评估。打开 **收益对比**，先看实际覆盖时长，再看收益差和最大回撤。展开 **更多**，按标的和时间核对双方动作、理由与影子成交。

| 想验证什么 | 可以一起跑的内置套件 | 复盘时看什么 |
| --- | --- | --- |
| 突破后没等到回踩，错过了什么？ | AI 波动率压缩突破 · 1 小时 | 突破时是否入场，随后是否回到区间内 |
| 等回踩能改善入场吗？ | AI 顺势波段跟踪 · 1 小时 | 区分主动观望、挂单未成交和成交后止损 |
| 少做几次决策能省下多少成本？ | AI 低频稳健防守 · 4 小时 | 同期模型调用、估算费用、成交次数和回撤 |
| 假突破收回区间后值得反向入场吗？ | AI 区间假突破回归 · 15 分钟（实验，单独导入） | 确认是否过期，是否已触及中线，单边行情中损失多少 |

### 只比较你关心的两套策略

在 **收益对比** 中选定一个候选，后来加入的其他影子就不会缩短这组曲线。默认基线是主跑账户权益，包含已有仓位。要从空仓开始，在 **主跑对照实验** 勾选「主跑模拟基线」，用相同虚拟本金同时启动候选，再把图表基线切到模拟。每项实验占一个影子名额，单独调用模型并共用每日预算。切换主跑会停用旧实验。

想知道「回踩挂单离现价近一点会怎样」，可以同时选「回踩报价距离减半」。它只调整趋势延续的回踩限价，按最小价位取整，报价会跨过盘口或缺少必要数据时拒绝。两边独立推理，可能给出不同计划。要单独检验报价影响，请用[固定计划回放](backend/docs/STRATEGY_STARTERS.md#固定计划报价实验)。

**怎样判断挂单是否成交？** 两次决策之间，影子会按时间顺序补看持仓和挂单标的最近一小时内已收盘的 1 分钟成交价 K 线。报价实验要求严格穿价，碰到挂价不算成交。下单当分钟、跨过期时刻的分钟线都不能用来证明成交。遇到缺口就停止该标的后续分钟回放，仍按当前快照更新，并在报告中标记缺口。分钟线无法还原排队顺序和部分成交。

主跑的新入场限价单会记录下单时的有效期。保护巡检通常每 30 秒运行，优先处理持仓保护，再核对到期委托的账户、订单编号和交易所状态。执行锁、网络和回执延迟都可能让实际撤单晚于到期时间。

### 怎么读结果

**先看分歧，再看排名。** 如果主跑和影子都决定做多，只有影子成交，先核对挂单价格和成交时间。虚拟撮合与交易所执行可能不同。若主跑观望、影子做多，再看两边当时各自的持仓和判断依据。

展开候选的分歧记录，可以核对主跑触发时间、信号来源和委托回执，以及影子的模拟报价、成交与退出。先排查快照覆盖、行情缺口和缺少高低价的采样。未满 28 天、分歧事件不足 30 个或存在覆盖缺口时，图表标记为观察中。达到门槛也不能证明收益有优势。

收益曲线只取共同采样时刻，从区间起点归零。可以切换共同运行、24 小时、7 天或 30 天。切换主跑后重新建立基线，至少两个共同采样点才显示与新主跑的排名。两个点能画出曲线，远不足以判断策略优劣。**昨日影子报告** 和每日预算按北京时间零点切日，模型费用单独列示，以服务商账单为准。

关闭影子总开关会保留勾选与历史，重置会清除该套虚拟仓位、成交和曲线。排名不会自动触发切换。超级管理员点击 **设为主跑** 时，应先核对旧仓隔离或接管方式，也可将原主跑转为影子。切换后在下一次决策中确认实际加载的版本。[回滚](backend/docs/STRATEGY_REVIEW.md)不会撤销已成交的订单。

## 用 Agent 查一笔未成交的计划

> 最近一次有做多计划却没成交，原因是什么？请列出策略版本、周期、原始动作、拦截原因和订单状态。没有证据的地方标为未知。

在自己的实例打开 **AI 助手**（`/admin/agent`），用「分析」模式提问。先看模型是否主动观望，再查执行层是否拒单，最后核对交易所回执。只有委托记录时，先确认挂单和部分成交情况，避免重复下单。

还没部署？打开只读 [AI 决策](https://okx.astraquant.top/decisions) 和 [交易台账](https://okx.astraquant.top/ledger)，跟着[两分钟对账示例](backend/docs/TRADE_CHECK.zh-CN.md)算清价差、手续费和资金费。公开看板无需密钥，管理工具只在自己的实例使用。

## Agent、策略与执行怎么配合

| 角色 | 负责什么 | 去哪里核对 |
| --- | --- | --- |
| 后台 Agent | 查持仓、模型调用、决策记录和版本差异。超级管理员可审核配置提案，源码开发模式可导出待验证补丁 | AI 助手 → 工具结果与提案 |
| 策略版本 | 记录决策周期、提示词、模型或委员会设置、风控覆盖和旧仓交接方式 | 策略中心 → 账户有效设置与版本对比 |
| 交易模型 | 结合已收盘的多周期 K 线、量价、资金费率与持仓，提出观望、开仓、减仓或退出计划。可选多席位委员会 | AI 决策 → 对应周期 |
| 执行层 | 校验入场、止损和目标价的相对位置，检查杠杆、敞口、日亏与即时报价，跟踪委托和保护单 | 委托回执、持仓与交易台账 |

Agent 对话不会直接开平仓。策略启用后，交易进程可以按账户开关自动发单。**暂停新开仓不会平掉已有仓位。**

## 用 4 视图策略中心验证一次改动

把决策间隔从 60 分钟改为 30 分钟，会怎样影响委托和模型费用？在 `/admin/strategy` 按下面的顺序做一次对照。

1. **策略运行** — 核对环境、账户、当前版本和开仓开关。记下基线版本。
2. **套件市场** — 导入「AI 波动率压缩突破 · 1 小时」作为基线，保留策略指令。导入后默认停用，建议风控需单独勾选。
3. **历史回测** — 复制基线，只改决策间隔。固定标的、时间窗和成本，先做零 Token 预算预检，再比较观望、拒单、成交和模型费用。
4. **参数配置** — 核对最终生效的资金与执行限制。区分执行层强制检查的 `enforced` 和偏好或兼容项 `advisory`。
5. 回到 **策略运行**，让两个版本[影子同跑](#影子同跑)。在共同区间内比较各自多做了哪些决策、哪些计划实际产生了虚拟成交，以及为此多花了多少模型费用。

[套件导入、对照实验与交接清单](backend/docs/STRATEGY_STARTERS.md) · [Agent 提问示例与诊断结果](backend/docs/AGENT_GUIDE.md) · [文档索引](backend/docs/README.md)

---

## 界面总览

下方截图来自早期版本，当前操作入口见上方的策略中心指南。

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

如只想先查看界面、风控拦截与策略复盘，无需安装 Docker 或配置任何密钥，直接访问只读公开站点 [okx.astraquant.top](https://okx.astraquant.top)（或 [三站导航门户](https://astraquant.top)）：

- **查看持仓与风控（`/`）**：查看账户余额/保证金、持仓 K 线上的 `Entry / SL / TP` 标线，以及 AI 决策记录与详情抽屉中的风控校验和拦截原因。
- **查看决策与因子（`/decisions`）**：查看多周期行情因子数据、决策链路记录与市场状态评估。
- **策略复盘（`/review`）** 展示平仓归因、证据覆盖和经验记录。要运行历史回放，请使用自托管后台的「历史回测」。
- **查看台账与文档（`/ledger`、`/news`、`/docs`）**：查看平仓净盈亏、资金费明细、市场快讯与使用文档。

> 说明：公开看板仅为**只读展示**，不会连接你的交易所账户，也不代表已完成个人实例部署。

---

### 路径二：自托管部署（Docker Compose）

如需在本地或自有主机部署完整系统，请按以下清单与步骤操作：

#### 前置清单

| 准备项 | 要求说明（以当前源码与向导为准） |
|---|---|
| 代码版本 | [2.0.0 源码功能与升级说明](backend/docs/INSIGHTS.md)。稳定安装请从 [OKX 稳定版清单](https://astraquant.top/updates/v1/okx/stable.json) 核对锁定 `tag` 与 `commit` |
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
