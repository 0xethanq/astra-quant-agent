<div align="center">

# AstraQuant

<a href="https://github.com/0xethanq"><img src="https://raw.githubusercontent.com/0xethanq/0xethanq/main/assets/fay.png" width="36" height="36" align="absmiddle" alt="" /> Maintained by 小菲鹅 FAY</a>

**Run up to 5 shadow strategies alongside one primary. See how each responds to the same market before you switch.**

AstraQuant is a self-hosted system for OKX perpetual futures. A trading model evaluates the portfolio on a schedule, the execution layer checks risk and quotes, and the admin Agent helps you reconcile decisions, orders and fills.

[Parallel shadow mode](#parallel-shadow-mode) · [Strategy suites and replay](backend/docs/STRATEGY_STARTERS.md#english-guide) · [Agent guide](backend/docs/AGENT_GUIDE.md#english-guide)

[Open the live dashboard](https://okx.astraquant.top/) · [Read AI decisions](https://okx.astraquant.top/decisions) · [Deployment guide](https://okx.astraquant.top/docs) · [简体中文](README.zh-CN.md)

[![Version-v2.0.0](https://img.shields.io/badge/Version-v2.0.0_GA-FF5E2B?style=flat-square)](https://okx.astraquant.top)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)
[![Exchange](https://img.shields.io/badge/Exchange-OKX_V5_API-000000?style=flat-square)](https://www.okx.com)
[![License](https://img.shields.io/badge/License-Source--Available_(AGPL--3.0_%2B_Commons)-blue.svg?style=flat-square)](LICENSE)

</div>

---

## Parallel shadow mode

Your primary is waiting for a pullback when price breaks out on rising volume. Would a breakout strategy have entered? Would the next dip have hit its stop?

Open **Strategy Center → Strategy Run** on your own instance. Keep your primary in place while candidates follow incoming market data. Each shadow runs on its own schedule and tracks its own virtual balance, orders, positions and fills. **Shadows never send orders to the exchange.** Only the primary can trade on your live or demo account. Starting shadows leaves the primary running under its existing controls.

### Start a comparison

1. Check the account, environment and entry switch. Keep both the trader and backend running. Under **Budget & Equity**, set the starting balance for new shadows, the daily budget across shadows and the cumulative limit per suite. Model calls can incur real charges.
2. Import a candidate from **Suite Market**. In **Strategy Run**, select **Shadow** for that version and enable **Parallel Shadow Mode**. If you have enough free slots, **Import & Run Shadow** adds any missing built-in suites using local risk settings. Account overrides retain priority.
3. Wait for market data and the first evaluation. In **Performance**, check the observed span before comparing returns and drawdowns. Open **More** to match actions, reasons and virtual fills by instrument and time.

| Question | Built-in suite | What to check |
| --- | --- | --- |
| What if the pullback never comes? | AI Volatility Squeeze · 1 h | Did it enter the breakout? Did price fall back inside the range? |
| Does waiting improve entry? | AI Trend Swing Tracker · 1 h | Separate a decision to wait from an unfilled order or a fill followed by a stop |
| What does a slower schedule save? | AI Low-Frequency Defensive · 4 h | Compare model calls, estimated costs, fills and drawdown over the same period |
| What if a breakout fails? | AI Range Reclaim · 15 min (experimental, separate import) | Check expired confirmations, midpoint touches and losses in trending markets |

### Compare a single candidate

Choose one candidate in the return chart to keep its full shared history when another shadow joins later. The default baseline tracks account equity, including existing positions. To start flat, enable the **Simulated Primary** in the primary experiment panel, start the candidate with the same virtual capital at the same time and select the simulated baseline. Each experiment uses one shadow slot and its own model calls within the shared daily budget. Switching the primary stops the old experiments.

To investigate missed pullbacks, also select the half-distance variant. It moves trend-continuation pullback limits halfway toward the reference price, rounds to the tick and rejects invalid or crossing quotes. Independent model calls can produce different plans. Use [fixed-plan replay](backend/docs/STRATEGY_STARTERS.md#fixed-plan-quote-experiment) to isolate the effect of the quote.

**When does a limit fill?** Between decisions, shadows replay up to one hour of closed one-minute trade candles for instruments with open orders or positions. Quote experiments require the price to trade through the limit. A touch, the submission minute or a bar spanning expiry cannot establish a fill. At a gap, replay stops for that instrument and the shadow records the gap and updates from the current snapshot. Candles cannot reconstruct queue priority or partial fills.

The primary records the lifetime of each new entry limit at submission. The protection watchdog normally runs every 30 seconds. It checks positions first, then verifies the account, order IDs and exchange state for expired entries. Execution locks, network delays and confirmation times can delay cancellation.

### Read the results

**Start with a disagreement.** If both strategies went long but only the shadow filled, check the order prices and timestamps. Virtual fills can differ from exchange execution. If the primary waited while the shadow entered, check what each was holding and the reasons each gave.

Expand a candidate’s decision history to check the primary trigger, signal source and order receipts alongside simulated quotes, fills and exits. Check for dropped snapshots, missing market inputs and price-only updates. The chart marks the result as observational when coverage has gaps, the span is under 28 days or there are fewer than 30 distinct disagreements. Meeting these counts alone does not establish an advantage.

The chart uses matching equity observations and starts each return series at zero. Choose the common period, 24 hours, 7 days or 30 days. Switching the primary resets the baseline. Two shared observations are enough to show rankings against the new primary, but too few to judge a strategy. **Yesterday’s shadow report** and the daily budget roll over at midnight UTC+8. Model costs appear separately as estimates. Check the provider invoice for actual charges.

Turning off the master switch preserves selections and history. Resetting a shadow clears its virtual positions, fills and curve. Rankings never trigger a switch. Before choosing **Set Primary**, a superadmin can review how existing positions will be handled and choose to move the previous primary into shadow. Verify the loaded version in the next decision cycle. Rolling back from **History** cannot reverse fills.

## Investigate a missing fill with the Agent

> Find the latest long plan that did not fill. Show the strategy version, cycle, original action, rejection reason and order status. Mark missing evidence as unknown.

Ask this in **Analyze** under `/admin/agent` on your own instance. Check whether the model waited, the execution layer blocked the plan or an order reached the exchange. Verify open orders and partial fills before considering another order.

Exploring first? Open the read-only [AI decisions](https://okx.astraquant.top/decisions) and [trade ledger](https://okx.astraquant.top/ledger). [Reconcile a trade in two minutes](backend/docs/TRADE_CHECK.md) to see how fees and funding change the result. No API key is required.

## How the Agent, strategy and execution fit together

| Component | Responsibility | Where to check |
| --- | --- | --- |
| Admin Agent | Investigates positions, model calls, decisions and version differences. Superadmins can review change proposals or export an untested source patch | AI Assistant tool results and proposals |
| Strategy version | Records cadence, prompt, model or council settings, risk overrides and position handoff | Effective account settings and version comparison |
| Trading model | Uses closed candles across timeframes, volume, funding and positions to propose waiting, opening, reducing or closing. A multi-seat council is optional | The corresponding cycle in AI Decisions |
| Execution layer | Checks the order of entry, stop and target prices, leverage, exposure, daily loss and current quotes. Tracks orders and protection | Exchange acknowledgements, positions and ledger |

Agent chat cannot directly open or close positions. The trading process can submit orders automatically when enabled for the account. **Pausing entries leaves open positions in place.**

## Test a change in the 4-view Strategy Center

How would moving from hourly to 30-minute decisions affect orders and model costs? Try one controlled comparison in `/admin/strategy`.

1. **Strategy Run** — Check the environment, account, active version and entry switch. Record the baseline version.
2. **Suite Market** — Import AI Volatility Squeeze (1 h) as the baseline. Keep the strategy instructions enabled. Imports start inactive and suggested risk limits are optional.
3. **Backtest & Lab** — Clone the baseline and change only the interval. Hold instruments, dates and costs constant. Run the zero-token budget preflight, then compare waits, rejections, fills and model costs.
4. **Parameters** — Check effective account limits. The execution layer applies `enforced` checks. Fields marked `advisory` describe preferences or compatibility settings.
5. Return to **Strategy Run** and run both versions in [parallel shadow mode](#parallel-shadow-mode). Over their shared window, check which extra decisions led to virtual fills and how much the extra model calls cost.

[Import, replay and handoff checklist](backend/docs/STRATEGY_STARTERS.md#english-guide) · [Agent examples and diagnostics](backend/docs/AGENT_GUIDE.md#english-guide) · [Documentation index (中文)](backend/docs/README.md)

---

## Interface Tour

These screenshots show an earlier release. Use the Strategy Center guide above for current navigation.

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

To inspect the UI, risk blocks, and post-trade reviews before deploying, open the read-only public site at [okx.astraquant.top](https://okx.astraquant.top) (or the [3-Site Portal](https://astraquant.top/en/))—no Docker setup, login, or exchange keys needed:

- **Account & execution (`/`)**: Inspect equity/margin, Entry / SL / TP chart lines, and AI decision records with risk checks and rejections.
- **Decisions & factors (`/decisions`)**: Inspect market factor outputs and decision traces behind candidate setups.
- **Strategy review (`/review`)** shows closed-trade attribution, evidence coverage and lessons. Run historical replay under Research & Replay on your own instance.
- **Trade ledger, news & docs (`/ledger`, `/news`, `/docs`)**: Inspect closed-trade PnL, funding records, news feeds, and documentation.

> Note: Browsing the public dashboard is strictly **read-only**—it does not connect your exchange account and is separate from running your own instance.

---

### Path 2: Self-Hosted Deployment (Docker Compose)

To deploy and run AstraQuant on your own machine or server:

#### Prerequisites

| Requirement | Details (aligned with current codebase & `setup_wizard.py`) |
|---|---|
| Release version | [2.0.0 · Features and upgrade notes](backend/docs/INSIGHTS.md). For stable installs, fetch the pinned `tag` and `commit` from the [OKX stable manifest](https://astraquant.top/updates/v1/okx/stable.json) |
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
