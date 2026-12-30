export const enDocs = {
  title: 'Documentation',
  desc: 'Explore the architecture, deployment steps and maintenance guide.',
  versionSubtitle: '{version} user guide',
  toc: 'Contents',
  copyCode: 'Copy code',
  copied: 'Copied',
  zoomHint: 'Click to zoom',
  zoomedAlt: 'Expanded documentation figure',
  editHint: 'Docs ship with each release',
  backTerminal: 'Back to dashboard',
  backTerminalShort: 'Dashboard',
  tocBtn: 'Open contents',
  closeToc: 'Close contents',
  backHome: 'Back to home',
  openConsole: 'Open console',
  consoleShort: 'Console',
  zoomModalAria: 'Documentation illustration zoom preview',
  chapters: {
    overview: '1. Architecture & Core Workflow',
    dashboard: '2. Markets, decisions and trade history',
    agent_console: '3. AI Assistant, approvals and rollback',
    strategy_center: '4. Strategy settings and partial exits',
    llm_council: '5. Model connections and council settings',
    security_okx: '6. {api} Integration & Environment Isolation',
    notify_backup: '7. Notification Channels, Encrypted Backups & Recovery',
    deployment: '8. Docker Deployment & Common Pitfalls',
    license_rider: '9. Source-Available License & Riders',
    faq: '10. FAQ & Fee Rebate Program',
  },
  c1: {
    heading: 'Architecture & Core Workflow',
    introPre: 'is a self-hosted',
    introTitle: '{venue} USDT Perpetuals AI Quant Decision & Execution System',
    introMid: '. Orders execute over {api}, ledger metrics roll up in your configured business timezone (',
    introPost: '), and every factor snapshot, model verdict, and risk check is persisted per cycle.',
    card1Title: 'Market data and model inputs',
    card1Pre: '',
    card1Post:
      'summarizes moving averages, VWAP deviations, CVD divergence, funding rates and order book imbalances across 15-minute, hourly and 4-hour intervals for the model.',
    card2Title: 'Pure AI Portfolio / Optional Council',
    card2Body:
      'An LLM evaluates closed-bar multi-timeframe structure and microstructure factors across the universe to propose entries, stops, and exits autonomously, with an optional multi-seat Model Council.',
    card3Title: '62 Risk Guardrails & Scale-Out TP',
    card3Body:
      'Per-trade 1R risk budget, min R:R floor, leverage caps, daily loss circuit breakers, and environment isolation are enforced in Python; Scale-Out realizes TP1 automatically and trails SL to breakeven.',
    card4Title: 'Review strategies with the AI Assistant',
    card4Pre: 'At',
    card4Post:
      'inspect open positions, order-funnel blocks, and win-rate diagnostics in natural language. Proposed config edits render as Diff approval cards with automatic pre-apply snapshots for one-click rollback.',
    fig1Alt: 'AstraQuant trading workstation dashboard screenshot',
    fig1Caption:
      'Figure 1: AstraQuant Live Workstation (K-line levels, TP1/TP2 partial take-profit lines, active positions, and latest decisions)',
  },
  c2: {
    heading: 'Markets, decisions and trade history',
    introPre: 'Public views (',
    introPost:
      ') expose read-only, redacted market telemetry and performance statistics with zero write endpoints:',
    item1Label: 'Live Dashboard',
    item1Pre:
      'Displays total wallet equity, realized PnL today (in your configured business timezone), floating PnL, long/short positioning, margin utilization, and SL protection coverage; the chart plots avg entry, cloud SL, and dual ',
    item1Post:
      ' levels, with a built-in risk calculator for liquidation distance and expected R:R.',
    item2Label: 'AI Decisions',
    item2Body:
      'Logs recent inference cycles ordered by timestamp; click any row to inspect prompt size, market assessment, per-symbol quotes, risk blocks, and council debate transcript.',
    item3Label: 'Strategy Lab',
    item3Body:
      'Summarizes closed-trade attribution across win/loss drivers, risk review, pacing, and momentum alongside active self-improvement rules.',
    item4Label: 'Trading Ledger',
    item4And: 'and',
    item4News: 'Market News',
    item4Pre:
      'Verify open/close fill prices, funding and commission net deductions, hold durations, and canonical exit tags (such as',
    item4Post:
      '), export CSV reports, and monitor {venue} derivatives sentiment alongside real-time crypto/macro newsflow.',
    fig2Alt: 'AI decision timeline interface',
    fig2Caption: 'Figure 2: AI Decisions (/decisions) — per-cycle entries, SL trails, and wait verdicts',
    fig3Alt: 'Decision detail and Chain-of-Thought drawer',
    fig3Caption: 'Figure 3: Decision Detail Drawer — full context breakdown and model reasoning',
    fig4Alt: 'Strategy review and learned experience rules page',
    fig4Caption: 'Figure 4: Strategy Lab (/review) — attribution analytics and learned rules',
    fig5Alt: 'Closed trading ledger page',
    fig5Caption: 'Figure 5: Trading Ledger (/ledger) — net PnL, fees, funding ledger, and CSV export',
  },
  c3: {
    heading: 'AI Assistant, approvals and rollback',
    introPre: 'Signing in opens the',
    introLabel: 'AI Assistant',
    introPost:
      'paired with a live Strategy Status inspector (Overview, Risk, Prompt, Council, Snapshots) so troubleshooting and safe tuning happen in one place:',
    card1Title: '1. Read-Only Diagnostics',
    card1Body:
      'Automatically runs read-only diagnostics across recent cycles to explain WAIT reasons, risk-gate rejections, fee drag, model latency, and rule conflicts.',
    card2Title: '2. Structured Diff Proposals',
    card2Body:
      'Every parameter change is surfaced as a before/after Diff proposal card so administrators can preview exact effective values prior to applying.',
    card3Title: '3. Auto-Snapshot & Rollback',
    card3Body:
      'Every applied change archives a hashed policy snapshot first; revert anytime via the card Rollback button or the Snapshots panel.',
    boundaryTitle: 'AI Assistant permissions',
    boundaryBody:
      'The AI Assistant may only tune strategy risk settings, instrument watchlist, session schedule, prompt profiles, and council options. The runtime strictly forbids reading or exporting exchange/LLM secrets, switching trading environments, placing manual trades, or modifying admin credentials.',
    fig6Alt: 'AI Assistant console and Diff proposal card',
    fig6Caption:
      'Figure 6: AI Assistant (/admin/agent) — diagnostic tools, Diff proposal cards, snapshot rollback, and live Strategy sidebar',
  },
  c4: {
    heading: 'Strategy settings and partial exits',
    introPre: 'Under',
    introLabel: 'Strategy Config',
    introPost: ', import a preset from Suite Hub and inspect the version in Workbench. Use Factor Library to build your own rules.',
    starterTitle: 'Try VWAP reclaim',
    starterImport: 'Review the factors, AI instructions and optional risk limits. Importing creates an inactive version and leaves your active strategy in place.',
    starterSignal: 'The 4h trend sets direction. A 15m close back across VWAP needs at least 1.2 times the average volume of the previous 20 bars to qualify for review.',
    starterReview: 'AI can approve, halve risk or veto. If there is no fill, check the decision record, signal expiry, spread and position limits. Start in a demo environment.',
    orderTitle: 'Order Routing Modes',
    orderLimitLabel: 'Limit',
    orderLimitBody: 'Places passive limit orders to minimize slippage; expires automatically if unfilled.',
    orderMarketLabel: 'Market',
    orderMarketBody: 'Fills immediately at top-of-book to avoid missed breakouts at higher taker cost.',
    orderSmartLabel: 'Smart Hybrid',
    orderSmartPre:
      'Rests Post-Only limit quotes for Maker rebates, then sweeps residual size via IOC on timeout (pairs best with',
    orderSmartPost: '-minute polling).',
    scaleTitle: 'Dual-Stage Partial Take-Profit (Scale-Out TP1/TP2)',
    scaleItem1Pre:
      'Maintains protective legs natively on {venue}. When price reaches',
    scaleItem1Post: 'it locks in your configured partial ratio.',
    scaleItem2Pre: 'After TP1 fills or ATR breakeven triggers, SL automatically trails to',
    scaleItem2Highlight: 'entry breakeven',
    scaleItem2Mid: 'letting remaining size ride toward',
    scaleItem2Bold: 'TP2 / trailing exit',
    scaleItem2Post: '.',
    presetsTitle: 'Preset Risk Profiles & Hard Floors',
    consTitle: 'Conservative',
    consBody: '2x–3x leverage, margin ≤ 10%, min R:R ≥ 2.2:1, 3% daily loss breaker, pyramiding disabled.',
    balTitle: 'Balanced (Default)',
    balBody: '2x–5x leverage, 2% risk 1R, 20% margin cap, 2.0:1–3.5:1 R:R, 5% daily breaker, TP1 scale-out enabled.',
    aggTitle: 'Aggressive',
    aggBody: 'Up to 6x–9.9x leverage, 4.5% risk 1R, pyramiding enabled, 10% daily breaker for high-volatility trends.',
    fig7Alt: 'Strategy Config six-tab control center',
    fig7Caption:
      'Figure 7: Strategy Config (/admin/strategy) — Workbench, 62 risk guardrails, smart routing, scale-out controls, and conflict audit',
  },
  c5: {
    heading: 'Model connections and council settings',
    introPre: 'Manage model providers centrally in',
    introLabel: 'LLM Providers',
    introPost:
      'supporting OpenAI, Anthropic, and OpenAI-compatible Chat/Responses gateways:',
    item1Label: 'Auto-Discovery & Health Probe',
    item1Pre:
      'Fetch available models from your Base URL + API Key, benchmark latency, verify',
    item1Post: ', and validate structured JSON output.',
    item2Label: 'Sequential Failover',
    item2Body:
      'Configure 1–3 backup models; timeouts or rate limits fall through seamlessly, failing closed on entries if every provider is unreachable.',
    item3Label: 'Primary model and model council',
    item3Pre:
      'Disable multi-seat council in',
    item3Post:
      'for ultra-fast low-token single-model execution, or enable Trend / Momentum / Quant / CIO seats for consensus review.',
    item4Label: 'Modular Prompt Assembly',
    item4Body:
      'Compose system prompts from immutable safety baselines and swappable strategy modules across multiple saved language/strategy profiles.',
  },
  c6: {
    heading: '{api} Integration & Environment Isolation',
    stepTitle: 'API Onboarding & Setup Checklist',
    step1Body:
      'In {venue}, generate an API Key with Read + Perpetual Trading permissions only (never enable withdrawals).',
    step2Label: 'Account & Emergency',
    step2Prefix: 'Sign in to AstraQuant',
    step2Select: 'select',
    step2Enter: 'in the environment card, enter your',
    step2Test: 'and click Test Connection to verify wallet and position reads.',
    step3Pre: 'Once connected, inspect cloud SL/TP legs, TP1 scale-out, and net fees in',
    step3Mid: 'and',
    step3Post: '.',
    secretTitle: 'Encrypted Secret Storage & Audit Boundary',
    secretPre:
      'Exchange keys and webhook secrets are encrypted at rest inside permission-locked storage (',
    secretMid:
      '); APIs and logs mask sensitive suffixes automatically. Admin actions record immutable audit events visible in',
    secretLabel: 'System Logs',
    secretPost: '.',
  },
  c7: {
    heading: 'Notification Channels, Encrypted Backups & Recovery',
    item1Label: 'Multi-Channel Alerts',
    item1Body:
      'Supports Discord, Telegram, Slack, Lark/Feishu, SMTP Email, and custom Webhooks (plus regional WeCom/DingTalk/QQ) with per-event toggles and test sends.',
    item2Label: 'Encrypted Offsite Backups',
    item2Body:
      'Packages ledger databases, snapshots, and configs into AES-256-GCM archives shipped on schedule to WebDAV, S3 / Cloudflare R2 / Backblaze B2, Telegram, or Email.',
    item3Label: 'Admin Accounts & Releases',
    item3Body:
      'Provision read-only Observer accounts, revoke active sessions globally, check version tags, and upgrade cleanly.',
  },
  c8: {
    heading: 'Docker Deployment & Common Pitfalls',
    introPre: 'For production, run the official',
    introMid: 'stack (Node static bundle build + Python control plane behind HTTPS reverse proxy):',
    checkTitle: 'Post-Deploy Verification Checklist',
    check1Pre: 'Confirm',
    check1Mid: 'on the host is a',
    check1Strong: 'regular file',
    check1Post: 'and not a directory created accidentally before copying env.example.',
    check2Body:
      'Ensure host NTP clock sync is active; excessive skew causes {venue} HMAC request signatures to be rejected.',
    check3Pre: 'Disable CDN caching on',
    check3Post: 'routes so live equity and position streams stay real-time.',
  },
  c9: {
    heading: 'Source-Available License & Riders',
    prefix: 'GNU AGPL-3.0 + Commons Clause v1.0 + Anti-Scam Rider:',
    body: 'Free for personal research, self-hosted operation, and transparent source auditing. Unlicensed commercial SaaS resale or fraudulent signal-selling schemes are strictly prohibited. See the repository root LICENSE file for full legal terms.',
  },
  c10: {
    heading: 'FAQ & Fee Rebate Program',
    q1Title: 'Q: Can trading data leak across environments?',
    q1Body:
      'A: No. Each environment uses separate API credentials, exchange headers, and execution toggles while reading the saved strategy risk configuration.',
    q2Title: 'Q: Are open positions still protected if LLM APIs fail temporarily?',
    q2Body:
      'A: Yes. Stop-loss and take-profit legs reside directly on {venue} conditional orders while local trailing guards and circuit breakers operate independently of LLM availability, failing closed on new entries.',
    q3Title: 'Q: How does AstraQuant pair with TradeSkill and {venue} fee rebates?',
    q3Pre: 'Use the sister project',
    q3Post:
      'with Claude Code, Cursor, or Codex for conversational market checks, and optionally link {venue} rebates alongside AstraQuant Post-Only smart routing to reduce long-term fee drag.',
    skillHubBtn: 'TradeSkill Hub',
  },
};
