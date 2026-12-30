<div align="center">

# AstraQuant

<a href="https://github.com/0xethanq"><img src="https://raw.githubusercontent.com/0xethanq/0xethanq/main/assets/fay.png" width="36" height="36" align="absmiddle" alt="" /> Maintained by 小菲鹅 FAY</a>

**Follow a trade from the first signal to the final fill.**

A self-hosted Pure-AI perpetuals trading terminal for OKX. Let your LLM decide entries, sizing, and exits autonomously while Python enforces hard capital and cloud-protection guardrails.

[Open the live dashboard](https://okx.astraquant.top/) · [Read AI decisions](https://okx.astraquant.top/decisions) · [Deployment guide](https://okx.astraquant.top/docs) · [简体中文](README.zh-CN.md)

[![Version-v2.0.0](https://img.shields.io/badge/Version-v2.0.0_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![Exchange](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-Source--Available_(AGPL--3.0_%2B_Commons)-blue.svg?style=flat-square)](LICENSE)

![AstraQuant Dashboard](backend/docs/images/v920_dashboard_en.png)

</div>

---

## Inspect a trade without an API key

Pick a contract in [AI decisions](https://okx.astraquant.top/decisions). Note the time and direction, then check the [trade ledger](https://okx.astraquant.top/ledger) for fills and fees. The public views are read-only. [Explore Gate and Binance](https://astraquant.top/en/) for other venues.

How can a trade gain 3.20 USDT before costs and lose 0.15 after settlement? [Reconcile one trade in two minutes](backend/docs/TRADE_CHECK.md) using a worked example. No account or installation needed.

## Why did an AI proposal never become an order?

Every cycle, the AI engine evaluates closed-bar 4H/1H/15M trend structure, VWAP value areas, CVD divergence, funding rates, and open interest across the universe to propose entries, reductions, or exits. Even when the model proposes a trade, deterministic execution guardrails — leverage caps, 1R open-risk budget, daily drawdown breaker, quote geometry, or trading session windows — can reject the order before it reaches the exchange.

On your own instance, open **Strategy Config → Suite Hub** to inspect the built-in Pure-AI starter suites. Imports stay inactive until you review effective guardrails and run demo shadow or historical replay checks. [Read the starter suites and guardrail criteria](backend/docs/STRATEGY_STARTERS.md)

## Architecture

```
OKX V5 (Candles · Orderbook · Funding · OI · Positions)
   │
   ▼
Market Factors (backend/scripts/factors/okx_quant_factors.py · backend/scripts/brain/packages.py::QUANT_FACTOR_TIERS)
   │  4H/1H/15M trend structure · VWAP value area · CVD divergence · orderbook imbalance
   ▼
Pure-AI Decision Engine (backend/scripts/ai_brain_trader.py · backend/astra_backend/council/)
   │  Single-model autonomous portfolio plan or optional Multi-Seat AI Model Council
   ▼
Hard Capital & Execution Guardrails (fail-closed · backend/scripts/risk_constants.py)
   │  1R risk budget · leverage range · open/correlated R caps · daily loss breaker · cooldown · env isolation
   ▼
Execution & Cloud Protection (backend/scripts/trader/)
   │  smart (Post-Only maker -> IOC fallback) · limit · market · OKX cloud OCO brackets · 30s protection watchdog
   ▼
Admin 2.0 Control Plane (/admin/agent · /admin/strategy · /review)
      5-view Strategy Center · Pure-AI Replay & Attribution Lab · Forward Counterfactual Ledger · 8-stage Diagnostics
```

### Core Capabilities

1. **AI Assistant (`/admin/agent`)**: Inspects live positions, 8-stage decision funnels, operational insights, risk conflicts, decision traces, and runtime logs via read-only tools. Every configuration change is staged as a **Diff Proposal** with pre-publish in-flight position handoff preview, automatic **Pre-Apply Snapshot**, and **Rollback**.
2. **5-View Strategy Center (`/admin/strategy`)**:
   - **Overview**: Active strategy & global account/environment context strip, engine pause toggle, KPI summary, and shared-signal status.
   - **Suite Hub**: Built-in Pure-AI starter suites (`AI Portfolio Core`, `AI 4H Trend Swing`, `AI Multi-Seat Momentum Council`), `.astra` signed package import/export, and community sharing.
   - **Research & Replay**: Single-engine Pure-AI drafts and single-factor server-side cloning, Zero-Token Budget Preflight, historical replay (candles/mark/funding/OI with 1m intrabar SL/TP ordering and trace-calibrated costs), **Pure-AI Attribution Lab** (blind anonymized anti-leakage audit, multi-trial repeat stability, multi-seat Council replay, baseline A/B with paired weekly Bootstrap 95% CI, net PnL after actual LLM cost, break-even equity, and knowledge-cutoff split), plus What-If exit analysis.
   - **Publish & History**: Pre-publish review drawer with live in-flight position handoff preview (`isolate_legacy` vs `adopt_existing`), **Live & Shadow Zero-Leakage Forward Counterfactual Attribution**, 8-stage first-divergence runtime diagnostics, and multi-step rollback.
   - **Advanced Settings**: Sub-views for **Risk & Orders** (enforced hard guardrails separated from collapsed AI preference context), **Prompts**, **Model Council**, **Memory & Review**, **Windows & Jobs**, and **Factors**.
3. **Single-Venue Isolation & Pinned Releases**: Independent single-venue editions for OKX V5, Gate V4, and Binance USDⓈ-M; separate encrypted keystores and `.env` execution gates; manifest-verified stable releases and host upgrade scripts.

---

## Interface Tour

<table>
  <tr>
    <td width="50%" align="center">
      <b>Live Dashboard</b><br/>
      <img src="backend/docs/images/v920_dashboard_en.png" alt="Live Dashboard" />
    </td>
    <td width="50%" align="center">
      <b>AI Assistant & Config Diffs</b><br/>
      <img src="backend/docs/images/v920_admin_agent_en.png" alt="AI Assistant Console" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Strategy Config & Order Routing</b><br/>
      <img src="backend/docs/images/v920_admin_strategy_en.png" alt="Strategy Config" />
    </td>
    <td width="50%" align="center">
      <b>AI Decisions</b><br/>
      <img src="backend/docs/images/v920_decisions_en.png" alt="AI Decisions" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Decision Details</b><br/>
      <img src="backend/docs/images/v920_cot_drawer.png" alt="Decision details" />
    </td>
    <td width="50%" align="center">
      <b>Strategy Review & Rules</b><br/>
      <img src="backend/docs/images/v920_review.png" alt="Strategy Review" />
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <b>Trade Ledger & Funding</b><br/>
      <img src="backend/docs/images/v920_ledger.png" alt="Trade Ledger" />
    </td>
    <td width="50%" align="center">
      <b>Market News & Long/Short Ratio</b><br/>
      <img src="backend/docs/images/v920_news.png" alt="Market News" />
    </td>
  </tr>
</table>

---

## Two Ways to Use AstraQuant

### Path 1: Browse the Public Dashboard (Read-Only, No Setup)

To inspect the UI, risk blocks, and replay/review pages before deploying, open the read-only public site at [okx.astraquant.top](https://okx.astraquant.top) (or the [3-Site Portal](https://astraquant.top/en/))—no Docker setup, login, or exchange keys needed:

- **Account & execution (`/`)**: Inspect equity/margin, Entry / SL / TP1 / TP2 chart lines, and AI decision records with risk checks and rejections.
- **Decisions & factors (`/decisions`)**: Inspect market factor outputs and decision traces behind candidate setups.
- **Strategy replay & review (`/review`)**: Inspect post-trade reviews, replay/backtest metrics, What-If exit checks, and saved rules.
- **Trade ledger, news & docs (`/ledger`, `/news`, `/docs`)**: Inspect closed-trade PnL, funding records, news feeds, and documentation.

> Note: Browsing the public dashboard is strictly **read-only**—it does not connect your exchange account and is separate from running your own instance.

---

### Path 2: Self-Hosted Deployment (Docker Compose)

To deploy and run AstraQuant on your own machine or server:

#### Prerequisites

| Requirement | Details (aligned with current codebase & `setup_wizard.py`) |
|---|---|
| Release version | [1.8.0 · Features and upgrade notes](backend/docs/INSIGHTS.md). For stable installs, fetch the pinned `tag` and `commit` from the [OKX stable manifest](https://astraquant.top/updates/v1/okx/stable.json) |
| Runtime | **Docker + Docker Compose** (image bundles Node 26 + Python 3.14), plus host **Python 3.14** to run the setup wizard |
| Admin password | `ASTRA_ADMIN_TOKEN` (12–128 chars containing letters and digits; leave blank in the wizard to auto-generate a 24-char password) |
| LLM credentials | OpenAI-compatible `LLM_API_KEY` (wizard presets: DeepSeek / OpenRouter / OpenAI / SiliconFlow / Custom Base URL; optional during wizard, can be configured later at `/admin/llm`) |
| OKX credentials | OKX V5 `API Key / Secret Key / Passphrase` (Read + Futures Trade permissions only, never enable withdrawals; optional during wizard, can be saved encrypted later under `/admin/security`) |

#### Setup & Startup

```bash
set -eu
git --version
python3 --version
docker info >/dev/null
docker compose version
TAG='tag_from_manifest'
COMMIT='full_commit_from_manifest'
git clone --branch "$TAG" --single-branch https://github.com/0xethanq/astra-quant-agent.git &&
  cd astra-quant-agent && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

# 1. Initialize config template
test ! -e backend/.env && test ! -e backend/config/.env || exit 1
umask 077
cp backend/env.example backend/.env

# 2. Run the interactive setup wizard ([1/4] trading environment & keys; [2/4] LLM key; [3/4] risk baseline; [4/4] admin password)
#    For headless/CI init, pass --non-interactive (applies default config and generates a 24-char ASTRA_ADMIN_TOKEN)
python3 backend/scripts/setup_wizard.py

# 3. Build and start backend (loopback 127.0.0.1:8080) + gateway daemon
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait --wait-timeout 180
docker compose ps
```

Use a fresh directory. Stop if the manifest version is null. Install Git, curl and Compose v2 with `--wait` support. Check that the host port is free. Skip credentials during setup and enter them in the admin console for encrypted storage. The optional host exchange probe needs backend dependencies. Headless setup fills missing values only. Keep the seed file private and never copy the template over an existing deployment.

#### Post-Deploy Verification

1. **Check the health endpoint**:
   ```bash
   curl -fsS http://127.0.0.1:8080/api/v1/health
   ```
   Verify `"status": "ok"` and `"edition": "okx"` (until a complete API key trio is configured, `okx_configured` remains `false` and execution stays fail-closed).
2. **Verify admin console & connectivity**:
   - Sign in at `http://127.0.0.1:8080/admin/login` as `admin` with your configured `ASTRA_ADMIN_TOKEN`.
   - Configure or confirm your LLM provider at `/admin/llm`, then open `/admin/security` to verify the active environment and API credentials, and click **Test** to probe OKX connectivity.
   - For observation, confirm that entries are paused in the admin console. Saved controls in `data/trading_settings.json` take precedence over `.env`.

Compose copies `backend/.env` to `backend/config/.env` only if the shared file is missing so both containers share one runtime config file; apply subsequent host edits there. The backend binds to loopback by default—when fronting with a reverse proxy, set `ASTRA_TRUSTED_PROXIES` to the proxy address/CIDR and forward `X-Forwarded-For` from the trusted client address.

See [Stable release and host upgrade guide](backend/docs/STABLE_RELEASES.md) for manifest-verified upgrades, and [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) for daemon & database recovery.

New installations pause entries. Verify both containers, the gateway heartbeat, account mode, positions and open orders before enabling entries. Health flags indicate configuration presence only. Record the previous pause state before upgrading. See [source setup and migration](MIGRATION_GUIDE.md).

---

## Other Exchange Editions & Tools

| Project | Live Site | Repository | TradeSkill Companion |
| --- | --- | --- | --- |
| **AstraQuant · OKX V5** | [okx.astraquant.top](https://okx.astraquant.top) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [OKX Skills](https://tradeskill.si/en/exchanges/okx.html) · [Fee Rebate Info](https://tradeskill.si/en/rebates.html?venue=okx) |
| **AstraQuant · Gate V4** | [gate.astraquant.top](https://gate.astraquant.top) | [0xethanq/astra-quant-gate](https://github.com/0xethanq/astra-quant-gate) | [Gate Skills](https://tradeskill.si/en/exchanges/gate.html) · [Fee Rebate Info](https://tradeskill.si/en/rebates.html?venue=gate) |
| **AstraQuant · Binance USDⓈ-M** | [bn.astraquant.top](https://bn.astraquant.top) | [0xethanq/astra-quant-binance](https://github.com/0xethanq/astra-quant-binance) | [Binance Skills](https://tradeskill.si/en/exchanges/binance.html) · [Fee Rebate Info](https://tradeskill.si/en/rebates.html?venue=binance) |
| **AstraQuant · 3-Site Portal** | [astraquant.top](https://astraquant.top/en/) | [0xethanq/astra-quant-agent](https://github.com/0xethanq/astra-quant-agent) | [Portal](https://astraquant.top/en/) · [TradeSkill](https://tradeskill.si/en/) |
| **TradeSkill Registry** | [tradeskill.si](https://tradeskill.si/en/) | [0xethanq/crypto-trading-skills](https://github.com/0xethanq/crypto-trading-skills) | [164 Skills & Fee Calculator](https://tradeskill.si/en/rebates.html) |

Some registration links are referrals. The project owner may receive a share of trading fees. Participation is optional. Check current terms with your exchange.


For interactive exchange queries or order execution inside **Claude Code**, **Cursor**, **Codex**, or **Windsurf**, pair AstraQuant with [TradeSkill](https://tradeskill.si/en/) (`npx skills add 0xethanq/crypto-trading-skills`).

---

## Repository Layout

```
astra-quant-agent/
├── backend/
│   ├── astra_backend/       # FastAPI control plane, Agent console, LLM hub, risk & backup APIs
│   ├── astra_gateway/       # Encrypted secrets store, notification channels & backup supervisor
│   ├── scripts/             # Trading loop, market factor collectors, execution & review scripts
│   ├── docs/images/         # Documentation screenshots served at /images/* and /docs/images/*
│   └── tests/               # Offline pytest/unittest audit, trading, UI, LLM & ops suites
├── frontend/
│   ├── src/views/dashboard/ # Public terminal views (/, /decisions, /news, /review, /ledger)
│   ├── src/views/admin/     # Admin workbench (/admin/agent, /admin/strategy, /admin/llm, ...)
│   ├── src/views/docs/      # In-app documentation (/docs)
│   └── tests/               # Frontend layout, i18n & regression test gates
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
| `backend/scripts/README.md` | Runtime scripts & daemons entrypoints (`ai_brain_trader`, `backend/scripts/factors/okx_quant_factors.py`, `backend/scripts/brain/packages.py::QUANT_FACTOR_TIERS`, `trader/`) |
| `frontend/src/components/admin/README.md` | Frontend components & state conventions, composables, and design gates |
| `RECOVERY_GUIDE.md` | Emergency stop, process restart, and ledger recovery commands |

Automated doc & test baseline gates:
- `backend/tests/audit/test_directory_docs_current.py` (keeps subsystem maps and root entries synchronized)
- `backend/tests/core/test_readme_baseline_numbers.py` (verifies documented offline test counts match AST methods)

---

## Public Analytics & Privacy Boundary (Off by Default)

- **Self-hosted / default builds**: `ASTRA_OFFICIAL_BUILD=0` and `CF_WEB_ANALYTICS_TOKEN` is empty. Zero third-party analytics scripts are loaded, no consent banner is shown, and strict `script-src 'self'` / `connect-src 'self'` CSP is enforced.
- **Official hosted public pages (Cloudflare Web Analytics)**: Cookie-less Cloudflare Web Analytics (`static.cloudflareinsights.com/beacon.min.js`) loads only when `ASTRA_OFFICIAL_BUILD=1`, an explicit `https://` official `ASTRA_SITE_URL` is set, the request host matches the exact official whitelist (`astraquant.top`, `okx.astraquant.top`, `gate.astraquant.top`, `bn.astraquant.top`), and the route is an unauthenticated public page (`/`, `/decisions`, `/news`, `/review`, `/ledger`, `/docs`).
- **Sensitive route isolation**: `/admin`, `/admin/login`, `/login`, and `/api/*` never allow analytics and always enforce strict self-only CSP. Navigating from a public page to a sensitive SPA route immediately removes any injected beacon script.

---

## Cross-Venue Shared Signals (No Duplicate LLM Calls)

When running multiple editions (OKX / Gate / Binance) on one host, mount a shared read/write directory via `docker-compose.override.yml` so one `publisher` runs LLM inference and follower venues consume account-free signals without extra model calls:

Use separate project names and directories. Host ports default to 8080, 8081 and 8082 respectively. Override with `ASTRA_HOST_PORT` in each repository root `.env`. Add this mount to every `docker-compose.override.yml`. Grant UID 10001 read/write access only to the signal directory. Keep account data separate.

```yaml
services:
  backend:
    volumes:
      - /opt/astra-shared-signals:/shared-signals
  gateway:
    volumes:
      - /opt/astra-shared-signals:/shared-signals
```

Set `ASTRA_SHARED_SIGNAL_FILE=/shared-signals/latest_signal.json` in each `backend/config/.env` (use `backend/.env` before first boot). Set `ASTRA_SHARED_SIGNAL_ROLE=publisher` on exactly one instance and `ASTRA_SHARED_SIGNAL_ROLE=subscriber` on the others. Recreate both services and check signal and subscriber heartbeat timestamps.

---

## Brand & Compatibility Markers

Public product branding is **AstraQuant** and internal code prefixes use `astra` (`astra_backend`, `astra_gateway`, `ASTRA_*`). Intentional historical markers retained solely for backward compatibility with existing exchange orders and encrypted backups:

- `t-r20sl*` client order tags (`backend/scripts/tag_markers.py`) for legacy exchange stop-loss brackets.
- `R20GCM2` archive header magic (`backend/scripts/backup_runtime.py`) for decrypting older backup archives.
- Legacy deployment path `/opt/r20-quantum-trader` and Grafana UIDs referenced in migration docs.

---

## License & Risk Disclosure

This project is **Source-Available with Commercial Restrictions** under the full text of [LICENSE (GNU AGPL-3.0 + Commons Clause v1.0 + Anti-Scam Special Addendum)](LICENSE) and is **not** an OSI-approved open-source license:

- **Permitted use**: Personal study, internal R&D, private self-hosting, and transparent auditing are free of charge.
- **Commercial restrictions & compliance checks**: Under the Commons Clause v1.0 ([LICENSE](LICENSE), lines 15–23) and the Special Addendum, selling the software or offering paid hosting/SaaS, resale, subscriptions, memberships, consulting, paid trading signal broadcasts, or fraudulent schemes is prohibited without prior written authorization. Before offering any paid hosting, resale, or subscription service, verify the rights holder (`AstraQuant Team`), obtain prior written commercial authorization, and verify AGPL-3.0 Section 13 Corresponding Source obligations for remote network users.

> **Risk Disclosure**: Algorithmic cryptocurrency perpetual futures trading carries significant financial risk. Configure risk limits and stop-loss brackets carefully, and never expose admin tokens or API credentials publicly.
