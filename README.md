<div align="center">

# AstraQuant

**Self-hosted OKX USDT-M perpetuals AI quant decision & execution terminal**

[![Version](https://img.shields.io/badge/Version-v1.0.2_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![Exchange](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-AGPL--3.0_%2B_Commons-blue.svg?style=flat-square)](LICENSE)

**English** · [简体中文](README.zh-CN.md) · [3-Site Portal (astraquant.top)](https://astraquant.top/en/) · [OKX Live Terminal (okx.astraquant.top)](https://okx.astraquant.top) · [Sister Skills Hub (tradeskill.si)](https://tradeskill.si/en/)

> **Release Epoch**: Versions `v7.x–v9.5.0-beta` are archived as Pre-GA test releases. **`v1.0.1`** starts the General Availability (GA) architecture track.

<br/>

![AstraQuant Live Workstation](backend/docs/images/v920_dashboard_en.png)

</div>

---

## Overview

**AstraQuant** is a self-hosted algorithmic trading and operations system built natively for **OKX USDT-Margined Perpetuals (OKX V5 API)**. It pairs deterministic Python microstructure analysis and 62 fail-closed risk guardrails with V3 multi-playbook routing and optional LLM reasoning—backed by a read-only public workstation and a governed admin control plane.

- **Public Workstation (`/`)**: Real-time equity & margin telemetry, interactive candlestick chart with Entry / SL / two-leg TP1 & TP2 overlays, AI decision timeline with Chain-of-Thought inspection, closed-loop strategy review, macro news stream, and full net-PnL trade ledger.
- **Admin Control Plane (`/admin/*`)**: Unified **AI Assistant** (`/admin/agent`) with read-only diagnostics, end-to-end trace attribution, structured Key-Value Diff proposals, pre-apply policy snapshots, and 1-click rollback, paired with a 6-tab **Strategy Config** (`/admin/strategy`) managing the Strategy Workbench, 62 risk guardrails, order routing, model council, modular prompts, experience rules, and trading windows.

---

## Architecture

```
OKX V5 (Candles · Orderbook · Funding · OI · Positions)
   │
   ▼
7-Tier Quantitative Factor Matrix (backend/scripts/market_radar.py)
   │  4H/1H/15M trend structure · VWAP value area · CVD divergence · orderbook imbalance
   ▼
Decision & Portfolio Core (backend/scripts/ai_brain_trader.py · portfolio_allocator.py)
   │  V3 Multi-Playbook quant-first (Zero-Token Idle + AI risk veto) · quant_pure · V2 dual-track · optional Council
   ▼
62-Param Fail-Closed Risk Engine (backend/scripts/risk_constants.py)
   │  1R risk budget · leverage caps · min R:R · daily drawdown breaker · cooldown · DEMO/LIVE isolation
   ▼
Execution & Cloud Protection (backend/scripts/trader/)
   │  smart hybrid (Post-Only maker -> IOC fallback) · limit · market
   │  Two-leg Scale-Out (TP1 partial close + SL to breakeven + TP2 runner) · OKX cloud OCO algo brackets
   ▼
Closed-Loop Control Plane (/admin/agent · /admin/strategy · /lab)
      Playbook scorecards · anti-overfitting backtest workbench · Shadow Runner · Diff approval & rollback
```

### Core Capabilities

1. **Conversational AI Assistant (`/admin/agent`)**: Inspects live positions, 48-cycle order-funnel drop-offs, risk conflicts, end-to-end decision traces, and runtime logs via read-only tools. Every configuration change is staged as a **Key-Value Diff Proposal** with an automatic **Pre-Apply Policy Snapshot** and **1-Click Rollback**.
2. **6-Tab Strategy Config (`/admin/strategy`)**:
   - **Strategy Workbench**: Defaults to **`candidate_portfolio_v3` (multi-playbook quant-first + Zero-Token Idle)** and deterministic **`quant_pure`**, while retaining `llm_portfolio_v2` dual-track rollback. Includes Playbook lifecycle scorecards and promotion gates, Opportunity Funnel analytics, versioned drafts/releases with Unified Diff, point-in-time portfolio replays (local historical candles/mark/funding/OI with 1m intrabar SL/TP disambiguation and trace-calibrated costs), anti-overfitting evaluation (Deflated Sharpe, CSCV PBO, weekly block bootstrap 95% CI, regime × symbol × session attribution), deterministic golden stress tests, real-time **Shadow Runner**, and daily live-vs-replay parity audits.
   - **Risk & Orders**: Risk presets (`conservative`, `balanced`, `aggressive`), `limit` / `market` / `smart` hybrid routing, **Scale-Out (TP1/TP2 + breakeven SL)** toggle, correlation-adjusted open risk caps, and 62 validated physical risk gates shared across demo and live modes.
   - **Model Council**: Optional multi-seat deliberation (`Macro`, `Tech`, `Risk`, `CIO`) with per-seat model binding, reasoning effort controls, cycle budget guardrails, and automatic fallback to the primary model.
   - **Prompts**: Modular system/user prompt pipeline editor with immutable safety cores and versioned profiles.
   - **Memory & Review**: Automated post-trade attribution (`self_improvement_engine.py`) with an anti-poisoning evolution shield and toggleable experience rules.
   - **Windows & Jobs**: Business-timezone trading-session gates and on-demand maintenance jobs (review, reconciliation, parity audit, backup).
3. **Single-Venue Isolation & Pinned Stable Releases**: Independent single-venue editions for OKX V5, Gate V4, and Binance USDⓈ-M; separate encrypted keystores and `.env` execution gates for DEMO vs LIVE; manifest-verified stable release announcements and host upgrade workflow.

---

## Interface Tour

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

## Quick Start

### 1. Docker Compose (Recommended)

Fetch the pinned `tag` and `commit` from the [OKX stable manifest](https://astraquant.top/updates/v1/okx/stable.json):

```bash
TAG=v1.0.2
COMMIT=full_commit_from_manifest
git clone --branch "$TAG" --single-branch https://github.com/0xethanq/astra-quant-agent.git &&
  cd astra-quant-agent && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

# Initialize config (defaults to OKX DEMO simulated mode)
cp backend/env.example backend/.env
chmod 600 backend/.env

# Set a unique ASTRA_ADMIN_TOKEN in backend/.env or run the setup wizard
python3 backend/scripts/setup_wizard.py

# Build and start backend + watchdog + gateway
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build
```

Open `http://127.0.0.1:8080`:
- Sign in at `/admin/login` as `admin` with your configured initial password.
- Configure an LLM provider in `/admin/llm` and OKX V5 DEMO API credentials in `/admin/security`.

Compose copies `backend/.env` to `backend/config/.env` on first start or upgrade so both containers share one runtime config file; apply subsequent host edits there. The backend binds to loopback by default—when fronting with a reverse proxy, set `ASTRA_TRUSTED_PROXIES` to the proxy address/CIDR and forward `X-Forwarded-For` from the trusted client address.

See [Stable release and host upgrade guide](backend/docs/STABLE_RELEASES.md) for manifest-verified upgrades, and [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) for daemon & database recovery.

---

## Supporting AstraQuant via OKX Order Attribution

OKX order attribution is enabled by default when no preference is saved: new orders carry the project broker code so OKX may pay the project a rebate on eligible trades without raising user fee rates. Account sign-up invitations are separate, and account fees follow OKX rules.

A superadmin can inspect the beneficiary/code or turn attribution off at any time under **Account Access → OKX Broker Attribution**. DEMO and LIVE preferences are stored separately. Disabling attribution omits the code on all subsequent requests (including protection orders and emergency closes), while existing accepted orders remain managed by OKX.

Upgrades preserve saved opt-outs. Portable backups exclude this preference file—review the setting before trading after restoring onto a fresh host.

---

## Ecosystem: Single-Venue Editions & TradeSkill

| Project | Live Site | Repository | TradeSkill Companion |
| --- | --- | --- | --- |
| **AstraQuant · OKX V5** | [okx.astraquant.top](https://okx.astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [OKX Skills](https://tradeskill.si/en/exchanges/okx.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=okx) |
| **AstraQuant · Gate V4** | [gate.astraquant.top](https://gate.astraquant.top) | [0xethanq/astra-quant-gate](https://github.com/0xethanq/astra-quant-gate) | [Gate Skills](https://tradeskill.si/en/exchanges/gate.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=gate) |
| **AstraQuant · Binance USDⓈ-M** | [bn.astraquant.top](https://bn.astraquant.top) | [0xethanq/astra-quant-binance](https://github.com/0xethanq/astra-quant-binance) | [Binance Skills](https://tradeskill.si/en/exchanges/binance.html) · [20% Rebate](https://tradeskill.si/en/rebates.html?venue=binance) |
| **AstraQuant · 3-Site Portal** | [astraquant.top](https://astraquant.top/en/) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [Portal](https://astraquant.top/en/) · [TradeSkill](https://tradeskill.si/en/) |
| **TradeSkill Registry** | [tradeskill.si](https://tradeskill.si/en/) | [0xethanq/crypto-trading-skills](https://github.com/0xethanq/crypto-trading-skills) | [164 Skills & Fee Calculator](https://tradeskill.si/en/rebates.html) |

For interactive exchange queries or order execution inside **Claude Code**, **Cursor**, **Codex**, or **Windsurf**, pair AstraQuant with [TradeSkill](https://tradeskill.si/en/) (`npx skills add 0xethanq/crypto-trading-skills`).

---

## Repository Layout

```
astra-quant-agent/
├── backend/
│   ├── astra_backend/       # FastAPI control plane, Agent console, LLM hub, risk & backup APIs
│   ├── astra_gateway/       # Encrypted secrets vault, notification channels & backup supervisor
│   ├── scripts/             # Quant loop, 7-tier market radar, execution router & evolution engine
│   ├── docs/images/         # Documentation screenshots served at /images/* and /docs/images/*
│   └── tests/               # Offline pytest/unittest audit, trading, UI, LLM & ops suites
├── frontend/
│   ├── src/views/dashboard/ # Public terminal views (/, /factors, /news, /lab, /history)
│   ├── src/views/admin/     # Admin workbench (/admin/agent, /admin/strategy, /admin/llm, ...)
│   ├── src/views/docs/      # Interactive in-app user manual (/docs)
│   └── tests/               # Design parity, i18n copy & dead-UI Node test gates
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

## Brand & Compatibility Markers

Public product branding is **AstraQuant** and internal code prefixes use `astra` (`astra_backend`, `astra_gateway`, `ASTRA_*`). Intentional historical markers retained solely for backward compatibility with existing exchange orders and encrypted backups:

- `t-r20sl*` client order tags (`backend/scripts/tag_markers.py`) for legacy exchange stop-loss brackets.
- `R20GCM2` archive header magic (`backend/scripts/backup_runtime.py`) for decrypting older backup archives.
- Legacy deployment path `/opt/r20-quantum-trader` and Grafana UIDs referenced in migration docs.

---

## License & Risk Disclosure

Licensed under [GNU AGPL-3.0 + Commons Clause v1.0 + Anti-Scam Special Addendum](LICENSE) — personal/internal quant usage and transparent auditing are free; unauthorized commercial resale, SaaS hosting, or fraudulent signal schemes are prohibited.

> **Risk Disclosure**: Algorithmic cryptocurrency perpetual futures trading carries significant financial risk. Validate parameters and stop-loss brackets in OKX `DEMO` simulated mode before allocating live capital, and never expose admin tokens or API credentials publicly.
