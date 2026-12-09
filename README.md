<div align="center">

# AstraQuant

### Self-Hosted OKX Perpetuals AI Quant Decision & Execution System

[![License](https://img.shields.io/badge/License-AGPL--3.0_%2B_Commons-blue.svg?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![OKX V5](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![Version](https://img.shields.io/badge/Version-v1.0.1-FF5E2B?style=flat-square)](https://okx.astraquant.top)

> **Release Epoch**: Versions `v7.x–v9.5.0-beta` are archived as Pre-GA test releases; **`v1.0.1`** begins the General Availability (GA) architecture track.

**English** · [简体中文](README.zh-CN.md) · [3-Site Hub (astraquant.top)](https://astraquant.top) · [OKX Terminal (okx.astraquant.top)](https://okx.astraquant.top) · [Sister Skills Hub (tradeskill.si)](https://tradeskill.si)

<br/>

![AstraQuant Live Dashboard](backend/docs/images/v920_dashboard_en.png)

</div>

---

## Overview

**AstraQuant** is a self-hosted algorithmic trading and operations system built natively for **OKX USDT-Margined Perpetuals (OKX V5 API)**. It pairs deterministic Python microstructure analysis and hard risk interlocks with configurable LLM reasoning — backed by an interactive Web workstation and a conversational Control Plane.

- **Public Live Workstation (`/`)**: Real-time OKX equity & margin telemetry, interactive candlestick chart with live Entry / SL / two-leg TP1 & TP2 overlays, AI decision timeline with Chain-of-Thought inspection, closed-loop strategy review, macro news stream, and full trade ledger.
- **Direct Control Plane (`/admin/*`)**: Unified **AI Assistant** (`/admin/agent`) with read-only diagnostics, end-to-end trace attribution, structured config diff proposals, pre-apply policy snapshots, and 1-click rollback, plus a 6-tab **Strategy Config** (`/admin/strategy`) managing the Strategy Workbench (versioning, replay, shadow runner), 62 risk parameters, order routing, model council, modular prompts, experience rules, and trading windows.

---

## Visual Tour (v9.2.0)

<table>
  <tr>
    <td width="50%" align="center">
      <b>Live Trading Workstation</b><br/>
      <img src="backend/docs/images/v920_dashboard_en.png" alt="Live Workstation" />
    </td>
    <td width="50%" align="center">
      <b>AI Assistant & Atomic Diff Proposals</b><br/>
      <img src="backend/docs/images/v920_admin_agent_en.png" alt="AI Assistant Console" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Strategy Config & Smart Order Routing</b><br/>
      <img src="backend/docs/images/v920_admin_strategy_en.png" alt="Strategy Config" />
    </td>
    <td width="50%" align="center">
      <b>AI Decisions Timeline</b><br/>
      <img src="backend/docs/images/v920_decisions_en.png" alt="AI Decisions" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Chain-of-Thought Audit Drawer</b><br/>
      <img src="backend/docs/images/v920_cot_drawer.png" alt="CoT Audit Drawer" />
    </td>
    <td width="50%" align="center">
      <b>Closed-Loop Strategy Review</b><br/>
      <img src="backend/docs/images/v920_review.png" alt="Strategy Review" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Trade Ledger & Lifecycle</b><br/>
      <img src="backend/docs/images/v920_ledger.png" alt="Trade Ledger" />
    </td>
    <td width="50%" align="center">
      <b>Market Intelligence & Long/Short Ratio</b><br/>
      <img src="backend/docs/images/v920_news.png" alt="Market News" />
    </td>
  </tr>
</table>

---

## Core Architecture

```
OKX V5 (Candles · Orderbook · Funding · OI · Positions)
   │
   ▼
7-Tier Quantitative Factor Matrix (backend/scripts/market_radar.py)
   │  Multi-timeframe trend (4H/1H/15M), VWAP value area, CVD divergence, orderbook imbalance
   ▼
AI Decision Engine (backend/scripts/ai_brain_trader.py)
   │  Single primary LLM or optional Multi-Model Council (Macro / Tech / Risk / CIO)
   ▼
62-Param Fail-Closed Risk Engine (backend/scripts/risk_constants.py)
   │  1R risk budget · leverage caps · min R:R · daily loss circuit breaker · cooldown · DEMO gate
   ▼
Execution & Cloud Protection (backend/scripts/trader/)
   │  Smart hybrid (Post-Only maker -> IOC fallback) · Limit · Market
   │  Two-leg Scale-Out (TP1 partial close + SL to breakeven + TP2 runner) · Cloud OCO Algo orders
   ▼
Closed-Loop Operations (/admin/agent · /lab)
      Trade attrition review, structured experience rules, conversational Agent diagnostics & rollback
```

### Key Capabilities

1. **Conversational AI Assistant (`/admin/agent`)**: Inspects live positions, 48-cycle order funnel drop-offs, risk conflicts, end-to-end decision traces, and runtime logs via read-only tools. Every configuration change is staged as a visual **Key-Value Diff Proposal card** with an automatic **Pre-Apply Policy Snapshot** and **1-Click Rollback**.
2. **Unified 6-Tab Strategy Config (`/admin/strategy`)**:
   - **Strategy Workbench**: Versioned strategy drafts and releases, Unified Diff comparisons, point-in-time portfolio replays backed by local historical candles/mark/funding/OI (with 1m intrabar SL/TP disambiguation and trace-calibrated execution costs), anti-overfitting evaluation (Deflated Sharpe, CSCV PBO, weekly block bootstrap 95% CI, and regime × symbol × session attribution), deterministic golden stress scenarios, parallel real-time Shadow Runner, and daily live-vs-replay parity audits.
   - **Risk & Orders**: Preset risk suites (`conservative`, `balanced`, `aggressive`), `limit` / `market` / `smart` hybrid order routing, **Scale-Out (TP1/TP2 + breakeven SL)** toggle, portfolio correlation-adjusted open risk caps, and 62 validated physics risk gates.
   - **Model Council**: Enable or bypass multi-seat deliberation (`Macro`, `Tech`, `Risk`, `CIO`) with per-seat model binding, reasoning effort, cycle budget guardrails, and automatic fallback to single primary model.
   - **Prompts**: Modular system/user prompt pipeline editor with locked safety cores and versioned profiles.
   - **Memory & Review**: Automated post-trade attribution (`self_improvement_engine.py`) with anti-poisoning evolution shield and toggleable experience rules injected back into future prompts.
   - **Windows & Jobs**: UTC+8 trading-session gates and on-demand manual maintenance jobs.
3. **Single-Venue Isolation, Hard DEMO / LIVE Gates & Stable Releases**: Dedicated single-venue editions for OKX V5, Gate V4, and Binance USDⓈ-M; separate encrypted keystores and `.env` execution gates for DEMO vs LIVE; manifest-verified stable release announcements and host upgrade workflow.

---

## Supporting AstraQuant through OKX order attribution

AstraQuant takes ongoing work to develop, test, document, and host. Thank you
for supporting the project. OKX order attribution is on by default when there
is no saved preference. While enabled, new orders carry the project code and
OKX may pay the project a rebate on eligible trades. The account signup
invitation is managed separately, and account fees follow OKX rules.

A superadmin can review the beneficiary and code and turn attribution off at
any time under **Account Access → OKX Broker Attribution**. DEMO and LIVE
preferences are separate. Turning it off omits the code on later requests,
including protection orders and emergency closes. OKX continues to manage
orders it has already accepted.

Upgrades preserve existing settings, including saved opt-outs. Portable backups
exclude this preference file. A new installation restored from a backup alone
starts with the default, so review the setting before trading.

## Quick Start

### 1. Docker Compose (Recommended)

Use the `tag` and `commit` from the [OKX stable manifest](https://astraquant.top/updates/v1/okx/stable.json).

```bash
TAG=vX.Y.Z
COMMIT=full_commit_from_manifest
git clone --branch "$TAG" --single-branch https://github.com/0xethanq/astra-quant-agent.git &&
  cd astra-quant-agent && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

# Copy default template (defaults to OKX DEMO paper mode)
cp backend/env.example backend/.env
chmod 600 backend/.env

# Set a unique ASTRA_ADMIN_TOKEN in backend/.env before the first start,
# or set it with the interactive initialization wizard.
python3 backend/scripts/setup_wizard.py

# Start backend + watchdog + gateway
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build
```

Open `http://127.0.0.1:8080`:
- Sign in at `/admin/login` as `admin` with the configured initial password.
- Configure an LLM provider in `/admin/llm` and OKX V5 DEMO API credentials in `/admin/security`.

Compose copies `backend/.env` to `backend/config/.env` on first startup or upgrade. Both containers share the new runtime file. Apply later host-side configuration edits there. The backend port is bound to loopback. When using a reverse proxy, set `ASTRA_TRUSTED_PROXIES` to the specific proxy addresses or CIDRs that the backend sees, and have the proxy set `X-Forwarded-For` from its trusted client address.

The admin version page announces published stable releases. Follow the host guide to prepare the pinned commit and switch both services. [Stable release and host upgrade guide](backend/docs/STABLE_RELEASES.md)

### 2. Recovery

See [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) for daemon & database recovery procedures.

---

## Sister Project: TradeSkill (OKX 20% Fee Rebate & AI IDE Skills)

Looking to query markets or place trades directly inside **Claude Code**, **Cursor**, **Codex**, or **Windsurf**, or reduce OKX perpetual fees?

- **TradeSkill Registry**: [tradeskill.si](https://tradeskill.si) ([GitHub](https://github.com/0xethanq/crypto-trading-skills)) — Official AI skills for 16 exchanges and DEXs.
- **OKX 20% Permanent Fee Rebate**: Available on [tradeskill.si/en/rebates.html?venue=okx](https://tradeskill.si/en/rebates.html?venue=okx) and inside AstraQuant's `/admin/security` onboarding flow to offset maker/taker execution costs.

### Sister Single-Venue Editions & Live Terminals

| Edition | Live Terminal | GitHub Repository | TradeSkill Companion |
| --- | --- | --- | --- |
| **AstraQuant · OKX V5** | [okx.astraquant.top](https://okx.astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [OKX Skills](https://tradeskill.si/en/exchanges/okx.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=okx) |
| **AstraQuant · Gate V4** | [gate.astraquant.top](https://gate.astraquant.top) | [0xethanq/astra-quant-gate](https://github.com/0xethanq/astra-quant-gate) | [Gate Skills](https://tradeskill.si/en/exchanges/gate.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=gate) |
| **AstraQuant · Binance USDⓈ-M** | [bn.astraquant.top](https://bn.astraquant.top) | [0xethanq/astra-quant-binance](https://github.com/0xethanq/astra-quant-binance) | [Binance Skills](https://tradeskill.si/en/exchanges/binance.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=binance) |
| **AstraQuant · 3-Site Hub** | [astraquant.top](https://astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [Unified Portal](https://astraquant.top/en/) · [TradeSkill](https://tradeskill.si/en/) |
| **TradeSkill Hub** | [tradeskill.si](https://tradeskill.si/en/) | [0xethanq/crypto-trading-skills](https://github.com/0xethanq/crypto-trading-skills) | [164 Skills & Calculator](https://tradeskill.si/en/rebates.html) |

---

## Repository Layout

```
astra-quant-agent/
├── backend/
│   ├── astra_backend/       # FastAPI control plane, Agent console, LLM hub, risk & backup APIs
│   ├── astra_gateway/       # Encrypted secrets vault, notification channels & backup supervisor
│   ├── scripts/             # Core quant loop, 7-tier market radar, execution & evolution engine
│   ├── docs/images/         # Documentation screenshots served at /images/* and /docs/images/*
│   └── tests/               # Offline pytest/unittest audit, trading, UI, LLM & ops suites
├── frontend/
│   ├── src/views/dashboard/ # Public terminal views (/, /factors, /news, /lab, /history)
│   ├── src/views/admin/     # Admin workbench (/admin/agent, /admin/strategy, /admin/llm, ...)
│   ├── src/views/docs/      # Interactive in-app user manual (/docs)
│   └── tests/               # Frontend design parity, i18n copy & dead-UI Node test gates
├── Dockerfile               # Multi-stage Node 26 + Python 3.14 production build
└── docker-compose.yml       # Single-host deployment orchestration
```

---

## Code map

Entry-point guides inside each subsystem:

> Notice: `OPENCODE.md` does not exist in this repository and was never contained here. Start from the subsystem READMEs below.

| File | Purpose |
|---|---|
| `backend/astra_backend/README.md` | Backend layering & subsystem placement rules (L0-L3, routers vs domain services) |
| `backend/scripts/README.md` | Runtime scripts & daemons entrypoints (`ai_brain_trader`, `market_radar`, `trader/`) |
| `frontend/src/components/admin/README.md` | Frontend components & state conventions, composables, and design gates |
| `RECOVERY_GUIDE.md` | Emergency stop, process restart, and ledger recovery commands |

Automated doc & test baseline gates:
- `backend/tests/audit/test_directory_docs_current.py` (keeps subsystem maps and root entries synchronized)
- `backend/tests/core/test_readme_baseline_numbers.py` (verifies documented offline test counts match AST methods)

---

## Brand & codename

The public product name is **AstraQuant** and the internal codebase prefix is `astra` (`astra_backend`, `astra_gateway`, `ASTRA_*`). Intentional historical markers retained solely for backward compatibility with existing exchange orders and encrypted backups:

- `t-r20sl*` client order tags (`backend/scripts/tag_markers.py`) for previously placed exchange stop-loss brackets.
- `R20GCM2` archive header magic (`backend/scripts/backup_runtime.py`) so older backup archives remain decryptable.
- Historical deployment path `/opt/r20-quantum-trader` / Grafana UIDs referenced in migration docs and legacy service units.

---

## License & Disclaimer

Licensed under [GNU AGPL-3.0 + Commons Clause v1.0 + Anti-Scam Special Addendum](LICENSE) — personal/internal quant usage and transparent auditing are free; unauthorized commercial resale, SaaS hosting, or fraudulent signal schemes are prohibited.

> **Risk Disclosure**: Algorithmic cryptocurrency futures trading carries significant financial risk. Start in OKX `DEMO` simulated mode, validate risk parameters and stop-loss protection before committing real capital, and never expose admin tokens or API keys publicly.
