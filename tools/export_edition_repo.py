#!/usr/bin/env python3
"""Export a clean standalone single-venue AstraQuant repository edition.

Usage:
    python tools/export_edition_repo.py --edition gate --output dist/astra-quant-gate --owner 0xethanq --site https://gate.astraquant.top --verify
"""
from __future__ import annotations

import argparse
import os
import py_compile
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VERSION = runpy.run_path(str(ROOT / "backend/astra_backend/version.py"))["__version__"]

DEFAULT_SITES = {
    "gate": "https://gate.astraquant.top",
    "binance": "https://bn.astraquant.top",
}

EXCLUDE_DIRS = {
    ".git", ".venv", "venv", "ENV", "__pycache__", "node_modules",
    ".astra-deploy", "dist", "logs", "backups", "plan_local", "promo_local",
    ".okx", ".claude", ".agents", ".archive", ".pytest_cache", ".ruff_cache",
}

EXCLUDE_FILES = {
    ".env", ".env.local", ".env.lock", "..env.lock",
    ".astra-admin-bootstrap", "trading.html", "metrics_token",
}

FORBIDDEN_LEAK_TOKENS = {
    "gate": (
        "6e2191f027c6SUDE",
        "okx.com",
        "OKX_INVITE_URL",
        "OKX_LIVE_API_KEY",
        "BINANCE_INVITE_URL",
        "BINANCE_LIVE_API_KEY",
        "BINANCE_DEMO_API_KEY",
        "fapi.binance.com",
    ),
    "binance": (
        "6e2191f027c6SUDE",
        "okx.com",
        "OKX_INVITE_URL",
        "OKX_LIVE_API_KEY",
        "GATE_INVITE_URL",
        "GATE_LIVE_API_KEY",
        "GATE_SANDBOX_API_KEY",
        "gateio.ws",
        "gateapi.io",
        "MCHDBKYF",
    ),
}


TEXT_COPY_EXTS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue",
    ".css", ".scss", ".html", ".json", ".md", ".txt", ".yml", ".yaml",
    ".sh", ".example", ".toml", ".ini", ".cfg", ".conf",
}
TEXT_COPY_NAMES = {
    "Dockerfile", ".dockerignore", ".gitignore", ".gitattributes",
    "LICENSE", "Makefile", "Procfile",
}


def _write_lf_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")


def _copy_file_normalized(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in TEXT_COPY_EXTS or src.name in TEXT_COPY_NAMES:
        raw = src.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            shutil.copy2(src, dst)
            return
        if "\r\n" in text:
            dst.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
        else:
            shutil.copy2(src, dst)
        return
    shutil.copy2(src, dst)


def _clean_output_preserving_git(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for child in list(out_dir.iterdir()):
        if child.name == ".git":
            continue
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)


def _should_skip_rel(rel_parts: tuple[str, ...]) -> bool:
    if rel_parts[-1].startswith(".astra-release-"):
        return True
    if rel_parts == ("frontend", "public", "images"):
        return True
    if any(part in EXCLUDE_DIRS for part in rel_parts):
        return True
    if rel_parts[-1] in EXCLUDE_FILES or rel_parts[-1].endswith((".pyc", ".pyo", ".log", ".pid", ".tmp")):
        return True
    if len(rel_parts) >= 2 and rel_parts[0] == "frontend" and rel_parts[1] == "dist":
        return True
    if len(rel_parts) >= 2 and rel_parts[0] == "backend":
        if rel_parts[1] in ("logs", "backups", "config", ".env", ".venv", "dist"):
            return True
        if rel_parts[1] == "data":
            if len(rel_parts) == 3:
                return rel_parts[2] not in (".gitkeep", "prompt_library.json")
            return True
    return False


def _copy_clean_tree(src_root: Path, dst_root: Path) -> None:
    for current, dirs, files in os.walk(src_root):
        cur_path = Path(current)
        rel_dir = cur_path.relative_to(src_root)
        rel_parts = rel_dir.parts

        # Skip symlinked frontend/public/images during walk; we materialize docs/images below
        kept_dirs = []
        for d in dirs:
            if d in EXCLUDE_DIRS:
                continue
            cand_rel = (*rel_parts, d)
            if cand_rel == ("frontend", "public", "images"):
                continue
            if _should_skip_rel((*cand_rel, "_dir_probe")):
                if cand_rel == ("backend", "data"):
                    kept_dirs.append(d)
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in files:
            rel_file = Path(*rel_parts, fname)
            if _should_skip_rel(rel_file.parts):
                continue
            target = dst_root / rel_file
            _copy_file_normalized(cur_path / fname, target)

    # Materialize frontend/public/images/ from backend/docs/images/ for cross-platform builds
    docs_imgs = src_root / "backend" / "docs" / "images"
    pub_imgs = dst_root / "frontend" / "public" / "images"
    if docs_imgs.is_dir():
        if pub_imgs.is_symlink() or pub_imgs.is_file():
            pub_imgs.unlink()
        pub_imgs.mkdir(parents=True, exist_ok=True)
        for img in docs_imgs.iterdir():
            if img.is_file():
                shutil.copy2(img, pub_imgs / img.name)


def _unlink_if_exists(path: Path) -> None:
    if path.exists() or path.is_symlink():
        path.unlink()


def _replace_text(path: Path, transform) -> None:
    if not path.is_file():
        return
    src = path.read_text(encoding="utf-8")
    updated = transform(src)
    if updated != src:
        _write_lf_text(path, updated)


def _maintainer_byline(owner: str, lang: str) -> str:
    if owner != "0xethanq":
        return ""
    label = "维护者" if lang == "zh" else "Maintained by"
    return (
        '<a href="https://github.com/0xethanq">'
        '<img src="https://raw.githubusercontent.com/0xethanq/0xethanq/main/assets/fay.png" '
        'width="36" height="36" align="absmiddle" alt="" /> '
        f'{label} 小菲鹅 FAY</a>\n\n'
    )


def _render_gate_readme(owner: str, repo_name: str, site_url: str, *, lang: str) -> str:
    repo_url = f"https://github.com/{owner}/{repo_name}"
    if lang == "en":
        return f"""<div align="center">

# AstraQuant · Gate Edition

{_maintainer_byline(owner, lang)}**Self-hosted 24/7 Gate.io V4 USDT-M perpetuals AI quant terminal (`v{VERSION}`)**

[![Version-v{VERSION}](https://img.shields.io/badge/Version-v{VERSION}_GA-FF5E2B?style=flat-square)]({site_url}/)
[![Exchange](https://img.shields.io/badge/Exchange-Gate_V4_API-2354E6?style=flat-square)](https://www.gate.com/share/MCHDBKYF)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)

[Decisions]({site_url}/decisions) · [Ledger]({site_url}/ledger) · [Docs]({site_url}/docs) · [简体中文](README.md)

</div>

---

## Investigate a missing fill

Open the read-only Decisions and Ledger pages to compare plans with fills and fees. On your own instance, ask the [admin Agent](backend/docs/AGENT_GUIDE.md#english-guide) in Analyze mode to show the original action, rejection code and order status. Chat cannot place trades directly.

In the [Strategy Center](backend/docs/STRATEGY_STARTERS.md#english-guide), import an inactive suite, clone a candidate and compare replay costs and fills. Check shadow results and position handoff before publishing. Verify the version loaded on the next cycle.

## Overview

**AstraQuant Gate Edition** is a single-venue, self-hosted trading terminal for **Gate.io V4 USDT-Settled Perpetual Futures** (`BTC_USDT`, `ETH_USDT`, `SOL_USDT`, ...).

- **Gate V4 Signed REST & Market Data**: HMAC-SHA512 request signing (`id_string` safe), `contract_stats` open interest / long-short ratio, and multi-timeframe market factors.
- **Portfolio decisions** — A model or optional council proposes entries and exits. Execution checks price ordering, account limits and quotes before submission.
- **Trigger SL/TP Protection**: Synthetic OCO lifecycle over Gate `/api/v4/futures/usdt/price_orders` with native amend, post-fill protection placement, and orphan-order cleanup on close.
- **Single-Venue Credentials**: Uses `API Key + Secret Key` only (no passphrase) targeting `api.gateio.ws` (Live) and `fx-api-testnet.gateio.ws` (Sandbox), plus optional `ASTRA_STRICT_PROMO_MODE=1`.

---

## Quick Start

Fetch the pinned `tag` and `commit` from the [Gate stable manifest](https://astraquant.top/updates/v1/gate/stable.json):

```bash
TAG='tag_from_manifest'
COMMIT='full_commit_from_manifest'
git clone --branch "$TAG" --single-branch {repo_url}.git &&
  cd {repo_name} && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

cp backend/env.example backend/.env
chmod 600 backend/.env
# Set ASTRA_ADMIN_TOKEN (12–128 characters with letters and digits). Keep trading paused.
${{EDITOR:-vi}} backend/.env
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8081/api/v1/health
```

Sign in as `admin` at http://127.0.0.1:8081/admin/login. Verify the account, model and gateway before enabling entries. Edit `backend/config/.env` after first boot. See [recovery](RECOVERY_GUIDE.md).

[{VERSION} · Features and upgrade notes](backend/docs/INSIGHTS.md)

For host-side pinned upgrades, see [Stable release guide](backend/docs/STABLE_RELEASES.md).

---

## Gate Invitation & Opt-In Attribution

- **Optional referral**: The project owner may receive a share of fees. Check current terms before registering via [gate.com/share/MCHDBKYF](https://www.gate.com/share/MCHDBKYF) (code `MCHDBKYF`). Existing accounts work unchanged.
- **Opt-In Channel Attribution**: Orders attach `X-Gate-Channel-Id` **only** when explicitly enabled by the operator and `ASTRA_GATE_CHANNEL_ID` is configured.

---

## Sister Project: TradeSkill

- **Gate CLI & Research Skills**: [TradeSkill Gate Hub](https://tradeskill.si/en/exchanges/gate.html) ([`0xethanq/crypto-trading-skills`](https://github.com/0xethanq/crypto-trading-skills)) — Keyless market intelligence & risk audit skills for Claude Code, Cursor, and Codex.
- **Deployment & Rebate Guide**: [Gate Edition Guide](https://tradeskill.si/en/guides/astraquant-247-gate-ai-trading-bot.html) · [Fee Rebate Calculator](https://tradeskill.si/en/rebates.html?venue=gate)
"""
    return f"""<div align="center">

# AstraQuant · Gate 专版

{_maintainer_byline(owner, lang)}**面向 Gate.io V4 USDT 永续合约的自托管 AI 量化决策与执行终端（`v{VERSION}`）**

[![Version-v{VERSION}](https://img.shields.io/badge/Version-v{VERSION}_GA-FF5E2B?style=flat-square)]({site_url}/)
[![Exchange](https://img.shields.io/badge/Exchange-Gate_V4_API-2354E6?style=flat-square)](https://www.gatewebsite.com/share/MCHDBKYF)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)

[AI 决策]({site_url}/decisions) · [交易台账]({site_url}/ledger) · [使用文档]({site_url}/docs) · [English](README.en.md)

</div>

---

## 用 Agent 排查未成交计划

先在只读看板对照决策与台账。自托管后，在[后台 Agent](backend/docs/AGENT_GUIDE.md)的「分析」模式询问原始动作、拒绝原因与订单状态。助手不能直接开平仓。

在[策略中心](backend/docs/STRATEGY_STARTERS.md)导入默认停用的套件，复制候选版本，再对照回放成本和成交。发布前检查影子结果和旧仓交接，发布后核对下一周期实际加载的版本。

## 主要特性

**AstraQuant Gate 专版** 面向 **Gate.io V4 USDT 本位永续合约**（`BTC_USDT`、`ETH_USDT`、`SOL_USDT` 等）独立打包：

- **Gate V4 签名与行情链路**：HMAC-SHA512 请求直签（优先解析 `id_string` 避免大整数精度丢失），接入 `contract_stats` 持仓量/多空比与多周期行情因子。
- **组合决策**由单模型或可选委员会生成开平仓计划。执行层在发单前核对价格关系、账户限制和实时报价。
- **独立价格条件触发保护（Synthetic OCO）**：基于 `/api/v4/futures/usdt/price_orders` 管理止盈止损双腿，支持原生 `amend`、成交后补挂及平仓清理残留触发单。
- **双密钥接入**：仅需 `API Key + Secret Key`（无需 Passphrase）；支持 `ASTRA_STRICT_PROMO_MODE=1` 隐藏推广区块。

---

## 快速启动

从 [Gate 稳定版清单](https://astraquant.top/updates/v1/gate/stable.json) 获取锁定 `tag` 与 `commit`：

```bash
TAG='清单中的标签'
COMMIT='清单中的完整提交SHA'
git clone --branch "$TAG" --single-branch {repo_url}.git &&
  cd {repo_name} && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

cp backend/env.example backend/.env
chmod 600 backend/.env
# 设置 ASTRA_ADMIN_TOKEN（12–128 位，包含字母和数字），保持暂停开仓。
${{EDITOR:-vi}} backend/.env
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8081/api/v1/health
```

在 http://127.0.0.1:8081/admin/login 使用 admin 登录，核实账户、模型和网关后再开启交易。首次启动后编辑 `backend/config/.env`，详见[恢复手册](RECOVERY_GUIDE.md)。

[{VERSION} 正式版功能与升级说明](backend/docs/INSIGHTS.md)

宿主机升级流程见 [稳定版发布与宿主机升级](backend/docs/STABLE_RELEASES.md)。

---

## Gate 官方返佣与自愿渠道归因

- **可选邀请链接**：项目方可能获得手续费分成，具体规则以交易所页面为准。[gatewebsite.com/share/MCHDBKYF](https://www.gatewebsite.com/share/MCHDBKYF) · [国际站](https://www.gate.com/share/MCHDBKYF)（邀请码 `MCHDBKYF`），老账号可直接使用。
- **自愿渠道归因**：仅当管理员显式开启且配置 `ASTRA_GATE_CHANNEL_ID` 时，写单请求头才附带 `X-Gate-Channel-Id`。

---

## 姊妹项目：TradeSkill

- **Gate 免密投研与 CLI 技能**：[TradeSkill Gate 专区](https://tradeskill.si/exchanges/gate.html)（[`0xethanq/crypto-trading-skills`](https://github.com/0xethanq/crypto-trading-skills)）—— 在 Claude Code、Cursor 与 Codex 内按需查行情与风险审计。
- **专版部署与返佣文档**：[Gate 专版部署指南](https://tradeskill.si/guides/astraquant-247-gate-ai-trading-bot.html) · [手续费返佣计算器](https://tradeskill.si/rebates.html?venue=gate)
"""


_COMMON_ENV_FOOTER = """# LLM Reasoning Gateway Configuration (OpenAI-compatible)
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=
LLM_MODEL=gemini-3.8-flash-high
LLM_REASONING_EFFORT=high

# Web Dashboard & Admin Security
DASHBOARD_HOST=0.0.0.0
DASHBOARD_PORT=8080
# Set a unique initial superadmin password before first startup.
ASTRA_SETUP_TOKEN=
ASTRA_ADMIN_TOKEN=
ASTRA_METRICS_TOKEN=
ASTRA_MANUAL_CLOSE_ENABLED=0
ASTRA_ORDER_MODE=smart
ASTRA_TRADING_PAUSED=1
ASTRA_TRUSTED_PROXIES=127.0.0.0/8,::1/128

# Risk Guards (aligned with scripts/risk_constants.py and backend/env.example)
ASTRA_MAX_CONCURRENT_POSITIONS=0
ASTRA_MAX_SAME_DIRECTION_POSITIONS=3
ASTRA_MAX_INITIAL_ENTRY_RISK_R=1.0
ASTRA_MAX_PORTFOLIO_OPEN_RISK_R=3.0
ASTRA_MAX_CORRELATED_RISK_R=1.5
ASTRA_MAX_MARGIN_EQUITY_RATIO=0.30
ASTRA_SINGLE_ASSET_EQUITY_RATIO=0.35
ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT=600.0
ASTRA_MIN_LEVERAGE=1.0
ASTRA_MAX_LEVERAGE=8.0
ASTRA_RISK_PER_TRADE_RATIO=0.02
ASTRA_MAX_RISK_PER_TRADE_USDT=0.0
ASTRA_MIN_RISK_REWARD=1.5
ASTRA_MAX_RISK_REWARD=2.8
ASTRA_STOP_LOSS_ATR_MULT=1.5
ASTRA_MIN_STOP_LOSS_ATR_MULT=1.15
ASTRA_SCALE_OUT_ENABLED=1
ASTRA_SCALE_OUT_RATIO=0.35
ASTRA_SCALE_OUT_TRIGGER_ATR=1.90
ASTRA_SCALE_OUT_LEGS_ENABLED=1
ASTRA_MAX_TAKE_PROFIT_ATR=3.60
ASTRA_MIN_ENTRY_CONFIDENCE=58.0
ASTRA_CONFIDENCE_TIER_SIZING_ENABLED=1
ASTRA_LOW_CONF_RISK_SCALE=0.35
ASTRA_MID_CONF_THRESHOLD=68.0
ASTRA_HIGH_CONF_THRESHOLD=78.0
ASTRA_COUNTER_4H_RISK_SCALE=0.4
ASTRA_COUNTER_4H_MIN_CONFIDENCE=76.0
ASTRA_MACRO_COUNTER_FILTER=1
ASTRA_MACRO_COUNTER_MIN_CONFIDENCE=72
ASTRA_MAX_DAILY_LOSS_USDT=300.0
ASTRA_DAILY_LOSS_EQUITY_RATIO=0.05
ASTRA_TIME_STOP_HOURS=6.0
ASTRA_TIME_STOP_ATR_BAND=0.45
ASTRA_TIME_DECAY_STOP_R=0.50
ASTRA_STOP_COOLDOWN_MINUTES=45
ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES=45
ASTRA_MAX_ADVERSE_FUNDING_PCT=0.0005
ASTRA_AI_CLOSE_MIN_PROFIT_R=0.65
ASTRA_AI_CLOSE_MIN_HOLD_MINUTES=45
ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE=88.0
ASTRA_LIMIT_ORDER_TTL_MINUTES=60
ASTRA_LIMIT_ORDER_DRIFT_ATR=1.6
ASTRA_MAX_PRICE_CROSS_PCT=0.005
ASTRA_MAX_PRICE_FAR_PCT=0.50
ASTRA_MAX_VENUE_PRICE_DRIFT_PCT=0.005
ASTRA_MAX_VENUE_SPREAD_PCT=0.003
ASTRA_AI_DECISION_INTERVAL_MINUTES=30
ASTRA_EVENT_WAKEUP_ENABLED=1
ASTRA_EVENT_SENTINEL_MAX_PER_HOUR=4
ASTRA_QUANT_VETO_ENABLED=0
ASTRA_CHANDELIER_4H_EXIT=0
ASTRA_EVOLUTION_MIN_TRADES=0
ASTRA_LEDGER_SYNC_DISABLED=0
ASTRA_STANDALONE_GATEWAY=
ASTRA_DATA_DIR=
ASTRA_NEWS_EVENT_DIR=
ASTRA_X_BEARER_TOKEN=
ASTRA_X_PRIMARY_AUTHOR_IDS=
ASTRA_NEWS_EVENT_WAKEUP=0
ASTRA_EVENT_WAKEUP_REASON=
ASTRA_NEWS_WAKE_REVISIONS=
ASTRA_OFFICIAL_BUILD=0
CF_WEB_ANALYTICS_TOKEN=
ASTRA_COMMUNITY_HUB_URL=https://community.astraquant.top
ASTRA_COMMUNITY_FORUM_URL=https://forum.astraquant.top
ASTRA_STRATEGY_HUB_REMOTE_ENABLED=0
"""


def _render_gate_env_example(site_url: str, repo_url: str) -> str:
    return (
        f"""# ==============================================================================
# ASTRAQUANT GATE EDITION - ENVIRONMENT CONFIGURATION TEMPLATE
# Copy this file to .env and fill in your Gate.io V4 & LLM credentials.
# ==============================================================================

ASTRA_EDITION=gate
ASTRA_TRADING_ENV=sandbox
ASTRA_SITE_URL={site_url}
ASTRA_REPO_URL={repo_url}
ASTRA_STRICT_PROMO_MODE=0
ASTRA_SHOWCASE_SIBLINGS=0
ASTRA_EXCHANGE_HTTP_PROXY=

# Gate.io V4 Perpetual Futures (2-key auth: API Key + Secret Key, NO passphrase)
# Sandbox: https://api-testnet.gateapi.io (fallback: https://fx-api-testnet.gateio.ws) | Live: https://api.gateio.ws
GATE_SANDBOX_API_KEY=
GATE_SANDBOX_SECRET_KEY=
GATE_LIVE_API_KEY=
GATE_LIVE_SECRET_KEY=
GATE_API_KEY=
GATE_SECRET_KEY=
ASTRA_GATE_CHANNEL_ID=
GATE_INVITE_URL=https://www.gatewebsite.com/share/MCHDBKYF
GATE_INVITE_URL_GLOBAL=https://www.gate.com/share/MCHDBKYF

"""
        + _COMMON_ENV_FOOTER
    )


def _render_binance_readme(owner: str, repo_name: str, site_url: str, *, lang: str) -> str:
    repo_url = f"https://github.com/{owner}/{repo_name}"
    if lang == "en":
        return f"""<div align="center">

# AstraQuant · Binance Edition

{_maintainer_byline(owner, lang)}**Self-hosted 24/7 Binance USDⓈ-M perpetuals AI quant terminal (`v{VERSION}`)**

[![Version-v{VERSION}](https://img.shields.io/badge/Version-v{VERSION}_GA-FF5E2B?style=flat-square)]({site_url}/)
[![Exchange](https://img.shields.io/badge/Exchange-Binance_USDⓈ--M-F0B90B?style=flat-square)](https://accounts.binance.com/register?ref=1142479220)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)

[Decisions]({site_url}/decisions) · [Ledger]({site_url}/ledger) · [Docs]({site_url}/docs) · [简体中文](README.md)

</div>

---

## Investigate a missing fill

Open the read-only Decisions and Ledger pages to compare plans with fills and fees. On your own instance, ask the [admin Agent](backend/docs/AGENT_GUIDE.md#english-guide) in Analyze mode to show the original action, rejection code and order status. Chat cannot place trades directly.

In the [Strategy Center](backend/docs/STRATEGY_STARTERS.md#english-guide), import an inactive suite, clone a candidate and compare replay costs and fills. Check shadow results and position handoff before publishing. Verify the version loaded on the next cycle.

## Overview

**AstraQuant Binance Edition** is a single-venue, self-hosted trading terminal for **Binance USDⓈ-M Perpetual Futures** (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, ...).

- **Binance Futures REST & `/futures/data/*` Data**: HMAC-SHA256 signing with base-asset decimal sizing (`ctVal = 1.0`), Demo (`demo-fapi.binance.com`), Legacy Testnet (`testnet.binancefuture.com`), and Live (`fapi.binance.com`), plus open interest, top-trader ratio, and taker-flow factors.
- **Portfolio decisions** — A model or optional council proposes entries and exits. Execution checks price ordering, account limits and quotes before submission.
- **Algo Order Service Protection**: Synthetic OCO SL/TP lifecycle routed over `/fapi/v1/algoOrder` & `/fapi/v1/openAlgoOrders` (`STOP_MARKET` / `TAKE_PROFIT_MARKET` / `closePosition`), aligned with Binance's `-4120` conditional-order migration.
- **Single-Venue Credentials**: Uses `API Key + Secret Key` only (no passphrase) with optional `ASTRA_STRICT_PROMO_MODE=1`.

---

## Quick Start

Fetch the pinned `tag` and `commit` from the [Binance stable manifest](https://astraquant.top/updates/v1/binance/stable.json):

```bash
TAG='tag_from_manifest'
COMMIT='full_commit_from_manifest'
git clone --branch "$TAG" --single-branch {repo_url}.git &&
  cd {repo_name} && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

cp backend/env.example backend/.env
chmod 600 backend/.env
# Set ASTRA_ADMIN_TOKEN (12–128 characters with letters and digits). Keep trading paused.
${{EDITOR:-vi}} backend/.env
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8082/api/v1/health
```

Sign in as `admin` at http://127.0.0.1:8082/admin/login. Verify the account, model and gateway before enabling entries. Edit `backend/config/.env` after first boot. See [recovery](RECOVERY_GUIDE.md).

[{VERSION} · Features and upgrade notes](backend/docs/INSIGHTS.md)

For host-side pinned upgrades, see [Stable release guide](backend/docs/STABLE_RELEASES.md).

---

## Binance Invitation & Opt-In Attribution

- **Optional referral**: The project owner may receive a share of fees. Check current terms before registering via [accounts.binance.com/register?ref=1142479220](https://accounts.binance.com/register?ref=1142479220) (Referral ID `1142479220`). Existing accounts work unchanged.
- **Opt-In Broker Prefix**: Client order IDs carry `x-{{code}}-...` (`<= 36` chars) **only** when explicitly enabled by the operator and `ASTRA_BINANCE_BROKER_ID` is configured.

---

## Sister Project: TradeSkill

- **Binance CLI & Research Skills**: [TradeSkill Binance Hub](https://tradeskill.si/en/exchanges/binance.html) ([`0xethanq/crypto-trading-skills`](https://github.com/0xethanq/crypto-trading-skills)) — Official keyless market signals, rankings & token audit skills for Claude Code, Cursor, and Codex.
- **Deployment & Rebate Guide**: [Binance Edition Guide](https://tradeskill.si/en/guides/astraquant-247-binance-ai-trading-bot.html) · [Fee Rebate Calculator](https://tradeskill.si/en/rebates.html?venue=binance)
"""
    return f"""<div align="center">

# AstraQuant · 币安专版

{_maintainer_byline(owner, lang)}**面向 Binance USDⓈ-M 永续合约的自托管 AI 量化决策与执行终端（`v{VERSION}`）**

[![Version-v{VERSION}](https://img.shields.io/badge/Version-v{VERSION}_GA-FF5E2B?style=flat-square)]({site_url}/)
[![Exchange](https://img.shields.io/badge/Exchange-Binance_USDⓈ--M-F0B90B?style=flat-square)](https://www.bsmkweb.net/register?ref=1142479220)
[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Vue 3](https://img.shields.io/badge/Vue-3.5_+_Vite_8-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](https://vuejs.org)

[AI 决策]({site_url}/decisions) · [交易台账]({site_url}/ledger) · [使用文档]({site_url}/docs) · [English](README.en.md)

</div>

---

## 用 Agent 排查未成交计划

先在只读看板对照决策与台账。自托管后，在[后台 Agent](backend/docs/AGENT_GUIDE.md)的「分析」模式询问原始动作、拒绝原因与订单状态。助手不能直接开平仓。

在[策略中心](backend/docs/STRATEGY_STARTERS.md)导入默认停用的套件，复制候选版本，再对照回放成本和成交。发布前检查影子结果和旧仓交接，发布后核对下一周期实际加载的版本。

## 主要特性

**AstraQuant 币安专版** 面向 **Binance USDⓈ-M 永续合约**（`BTCUSDT`、`ETHUSDT`、`SOLUSDT` 等）独立打包：

- **币安签名与 `/futures/data/*` 数据链路**：HMAC-SHA256 请求直签与基础币数量模型（`ctVal = 1.0`），区分模拟盘（`demo-fapi.binance.com`）、旧测试网（`testnet.binancefuture.com`）与实盘（`fapi.binance.com`），接入持仓量、大户多空比与主动吃单因子。
- **组合决策**由单模型或可选委员会生成开平仓计划。执行层在发单前核对价格关系、账户限制和实时报价。
- **Algo Order Service 条件触发保护（Synthetic OCO）**：基于 `/fapi/v1/algoOrder` 与 `/fapi/v1/openAlgoOrders` 管理 `STOP_MARKET` / `TAKE_PROFIT_MARKET` 止盈止损双腿，适配币安 `-4120` 条件单规范，平仓自动清理残留算法挂单。
- **双密钥接入**：仅需 `API Key + Secret Key`（无需 Passphrase）；支持 `ASTRA_STRICT_PROMO_MODE=1` 隐藏推广区块。

---

## 快速启动

从 [Binance 稳定版清单](https://astraquant.top/updates/v1/binance/stable.json) 获取锁定 `tag` 与 `commit`：

```bash
TAG='清单中的标签'
COMMIT='清单中的完整提交SHA'
git clone --branch "$TAG" --single-branch {repo_url}.git &&
  cd {repo_name} && test "$(git rev-parse HEAD)" = "$COMMIT" || exit 1

cp backend/env.example backend/.env
chmod 600 backend/.env
# 设置 ASTRA_ADMIN_TOKEN（12–128 位，包含字母和数字），保持暂停开仓。
${{EDITOR:-vi}} backend/.env
ASTRA_BUILD_REVISION="$(git rev-parse HEAD)" docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8082/api/v1/health
```

在 http://127.0.0.1:8082/admin/login 使用 admin 登录，核实账户、模型和网关后再开启交易。首次启动后编辑 `backend/config/.env`，详见[恢复手册](RECOVERY_GUIDE.md)。

[{VERSION} 正式版功能与升级说明](backend/docs/INSIGHTS.md)

宿主机升级流程见 [稳定版发布与宿主机升级](backend/docs/STABLE_RELEASES.md)。

---

## 币安官方返佣与自愿经纪商归因

- **可选邀请链接**：项目方可能获得手续费分成，具体规则以交易所页面为准。[bsmkweb.net/register?ref=1142479220](https://www.bsmkweb.net/register?ref=1142479220) · [国际站](https://accounts.binance.com/register?ref=1142479220)（推荐码 `1142479220`），老账号可直接使用。
- **自愿经纪商编码**：仅当管理员显式开启且配置 `ASTRA_BINANCE_BROKER_ID` 时，下单 `clientOrderId` 才生成 `x-{{code}}-...` 前缀。

---

## 姊妹项目：TradeSkill

- **币安免密投研与 CLI 技能**：[TradeSkill Binance 专区](https://tradeskill.si/exchanges/binance.html)（[`0xethanq/crypto-trading-skills`](https://github.com/0xethanq/crypto-trading-skills)）—— 在 Claude Code、Cursor 与 Codex 内按需调用行情信号与代币安全审计。
- **专版部署与返佣文档**：[Binance 专版部署指南](https://tradeskill.si/guides/astraquant-247-binance-ai-trading-bot.html) · [手续费返佣计算器](https://tradeskill.si/rebates.html?venue=binance)
"""


def _render_binance_env_example(site_url: str, repo_url: str) -> str:
    return (
        f"""# ==============================================================================
# ASTRAQUANT BINANCE EDITION - ENVIRONMENT CONFIGURATION TEMPLATE
# Copy this file to .env and fill in your Binance USDⓈ-M & LLM credentials.
# ==============================================================================

ASTRA_EDITION=binance
ASTRA_TRADING_ENV=demo
ASTRA_SITE_URL={site_url}
ASTRA_REPO_URL={repo_url}
ASTRA_STRICT_PROMO_MODE=0
ASTRA_SHOWCASE_SIBLINGS=0
ASTRA_EXCHANGE_HTTP_PROXY=

# Binance USDⓈ-M Perpetual Futures (2-key auth: API Key + Secret Key, NO passphrase)
# Demo: https://demo-fapi.binance.com | Testnet: https://testnet.binancefuture.com | Live: https://fapi.binance.com
BINANCE_DEMO_API_KEY=
BINANCE_DEMO_SECRET_KEY=
BINANCE_TESTNET_API_KEY=
BINANCE_TESTNET_SECRET_KEY=
BINANCE_LIVE_API_KEY=
BINANCE_LIVE_SECRET_KEY=
ASTRA_BINANCE_BROKER_ID=
BINANCE_INVITE_URL=https://www.bsmkweb.net/register?ref=1142479220
BINANCE_INVITE_URL_GLOBAL=https://accounts.binance.com/register?ref=1142479220

"""
        + _COMMON_ENV_FOOTER
    )


def _render_single_venue_exchanges_init(title: str, module_name: str, adapter_cls: str) -> str:
    return f'''"""Edition-scoped Exchange Adapter & Diagnostics Registry ({title})."""
from __future__ import annotations

from .base import BaseExchangeAdapter, ExchangeCapabilities, ExchangeCapabilityError, InstrumentSpec, canonical_base
from .{module_name} import {adapter_cls}
from .registry import (
    ADAPTER_EXECUTION_ENABLED,
    adapter_environment,
    clear_instances,
    execution_open,
    get_adapter,
    is_registered,
    registered_venues,
    require_execution,
    resolve_symbol,
    venue_credentials,
    venue_testnet_enabled,
)

__all__ = [
    "BaseExchangeAdapter",
    "InstrumentSpec",
    "ExchangeCapabilities",
    "ExchangeCapabilityError",
    "{adapter_cls}",
    "canonical_base",
    "ADAPTER_EXECUTION_ENABLED",
    "registered_venues",
    "is_registered",
    "get_adapter",
    "clear_instances",
    "adapter_environment",
    "venue_testnet_enabled",
    "venue_credentials",
    "execution_open",
    "require_execution",
    "resolve_symbol",
]
'''


def _render_single_venue_rest_facade(edition_title: str, venue_module: str, exc_doc: str) -> str:
    symbols = """(
        _LAST_BALANCE_EQUITY,
        _record_balance_equity,
        amend_algo_sl,
        amend_order,
        balances,
        bills,
        cancel_algo_orders,
        cancel_order,
        close_position,
        funding_rate,
        last_balance_equity,
        order_details,
        orders_history,
        pending_algo_orders,
        pending_orders,
        place_algo_oco,
        place_order,
        position,
        positions,
        positions_history,
        request,
        set_leverage,
        ticker,
        fills,
    )"""
    return f'''"""{edition_title} facade forwarding normalized REST calls to scripts.venues.{venue_module}."""
from __future__ import annotations

try:
    from scripts.venues.{venue_module} import {symbols}
except ImportError:
    from venues.{venue_module} import {symbols}  # type: ignore


class OKXNotConfigured(RuntimeError):
    """{exc_doc}"""


__all__ = [
    "OKXNotConfigured",
    "request",
    "place_order", "cancel_order", "amend_order", "set_leverage", "close_position",
    "order_details", "pending_orders", "orders_history", "fills",
    "position", "positions", "balances", "bills", "positions_history", "ticker", "funding_rate",
    "place_algo_oco", "cancel_algo_orders", "amend_algo_sl", "pending_algo_orders",
    "last_balance_equity", "_record_balance_equity", "_LAST_BALANCE_EQUITY",
]
'''


_STANDALONE_CI_TEST_TARGETS = (
    "tests/venues",
    "tests/audit/test_edition_isolation.py",
    "tests/audit/test_deployment_scripts_are_sound.py",
    "tests/core/test_analytics_policy_and_csp.py",
    "tests/core/test_app.py",
    "tests/core/test_control_plane_router.py",
    "tests/core/test_dependency_manifest_unchanged.py",
    "tests/core/test_strategy_review_lifecycle.py",
    "tests/core/test_docs_images_route.py",
    "tests/core/test_public_ledger_api.py",
    "tests/core/test_router_auth.py",
    "tests/core/test_router_gateway.py",
    "tests/core/test_router_gateway_backups.py",
    "tests/core/test_router_gateway_backups_tails.py",
    "tests/core/test_router_gateway_channels_tails.py",
    "tests/core/test_router_llm.py",
    "tests/core/test_security_v66.py",
    "tests/core/test_stable_releases.py",
    "tests/core/test_strategy_plaza_api.py",
    "tests/backtest",
    "tests/risk",
    "tests/ops/test_agent_console.py",
    "tests/ops/test_backup_methods.py",
    "tests/ops/test_custom_system_api.py",
    "tests/ops/test_control_plane_v2_api.py",
    "tests/ops/test_gateway_liveness.py",
    "tests/ops/test_insights.py",
    "tests/ops/test_fill_recovery.py",
    "tests/llm/test_llm_model_health.py",
    "tests/llm/test_llm_multi_provider.py",
    "tests/llm/test_llm_resilience.py",
    "tests/llm/test_prompt_base_registration.py",
    "tests/llm/test_prompt_import_export.py",
)

_EDITION_TEST_SPEC = {
    "gate": {
        "display_name": "Gate",
        "btc_symbol": "BTC_USDT",
        "suffix": "_USDT",
        "invite_code": "MCHDBKYF",
        "env_mode": "demo",
        "bad_symbols": ("BTC-USDT", "BTC_USDT_PERP", "USDT", "BTCUSDT"),
        "forbidden_terms": ("okx", "binance"),
    },
    "binance": {
        "display_name": "Binance",
        "btc_symbol": "BTCUSDT",
        "suffix": "USDT",
        "invite_code": "1142479220",
        "env_mode": "testnet",
        "bad_symbols": ("BTC-USDT", "BTC_USDT", "USDT"),
        "forbidden_terms": ("okx", "gate"),
    },
}


def _render_standalone_isolation_test(edition: str, site_url: str, repo_url: str) -> str:
    spec = _EDITION_TEST_SPEC[edition]
    return f'''"""Standalone single-edition isolation and SEO leak tests ({edition} edition)."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from astra_backend.editions import get_edition
from astra_backend.exchanges.registry import registered_venues
from astra_backend.routers import dashboard as dash_router
from astra_backend.routers import system as sys_router


class StandaloneEditionIsolationTests(unittest.TestCase):
    def _call_admin_about(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gateway.db"
            with (
                mock.patch.object(sys_router, "require_admin_header"),
                mock.patch.object(sys_router, "refresh_settings"),
                mock.patch.object(sys_router, "read_pid", return_value=None),
                mock.patch.object(sys_router, "process_running", return_value=False),
                mock.patch.object(sys_router, "GATEWAY_DB_PATH", db_path),
                mock.patch.object(sys_router, "app_attr", side_effect=lambda name, default=None: default),
            ):
                return sys_router.admin_about(x_astra_admin_token="test", x_astra_session=None)

    def test_shared_suite_preserves_manifest_without_enabling_other_venues(self):
        from astra_backend.strategy_hub import client_capabilities_payload, compute_canonical_sha256, inspect_package
        from astra_backend.strategy_hub.schema import PackageCompatibility, PackageEvidence

        venues = ["okx", "gate", "binance"]
        suite = client_capabilities_payload()["starter_packages"][0]
        suite["compatibility"]["venues"] = venues
        suite["evidence"] = PackageEvidence(venue="okx").model_dump(exclude_none=True)
        suite["integrity"]["canonical_sha256"] = compute_canonical_sha256(suite)
        report = inspect_package(suite)
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue(report["compatibility"]["venue_compatible"])
        self.assertEqual(report["compatibility"]["venues"], venues)
        self.assertEqual(registered_venues(), [{edition!r}])
        self.assertEqual(PackageCompatibility().venues, [{edition!r}])
        for invalid in (["okx"], [{edition!r}, "unknown"]):
            with self.assertRaises(ValueError):
                PackageCompatibility(venues=invalid)

    def test_edition_isolation_across_api_and_seo(self):
        env_vars = {{
            "ASTRA_EDITION": {edition!r},
            "ASTRA_STRICT_PROMO_MODE": "0",
            "ASTRA_SITE_URL": "",
            "ASTRA_REPO_URL": "",
        }}
        with mock.patch.dict(os.environ, env_vars):
            ed = get_edition()
            self.assertEqual(ed.venue, {edition!r})
            self.assertEqual(registered_venues(), [{edition!r}])

            payload = sys_router.system_edition()
            self.assertEqual(payload["venue"], {edition!r})
            self.assertEqual(payload["btc_symbol"], {spec["btc_symbol"]!r})
            self.assertEqual(payload["symbol_suffix"], {spec["suffix"]!r})
            self.assertEqual(payload["site_url"], {site_url!r})
            self.assertEqual(payload["repo_url"], {repo_url!r})
            self.assertEqual(payload["sibling_editions"], [])
            self.assertEqual(payload["rebates_url"], "https://tradeskill.si/rebates.html?venue={edition}")

            with mock.patch.dict(os.environ, {{"ASTRA_SHOWCASE_SIBLINGS": "1"}}):
                showcase_payload = sys_router.system_edition()
                self.assertEqual(len(showcase_payload["sibling_editions"]), 3)
                self.assertTrue(
                    any(item["venue"] == {edition!r} and item["current"] for item in showcase_payload["sibling_editions"])
                )

            with mock.patch.object(sys_router, "refresh_settings"):
                refs = sys_router.referral_channels()
            channels = refs.get("channels", [])
            self.assertEqual(len(channels), 1)
            self.assertEqual(channels[0]["key"], {edition!r})
            self.assertEqual(channels[0]["code"], {spec["invite_code"]!r})
            self.assertEqual(refs.get("partner_channels", []), [])

            about = self._call_admin_about()
            self.assertEqual(about["product"]["edition"], {edition!r})
            self.assertIn({edition!r}, about["channels"])
            for term in {spec["forbidden_terms"]!r}:
                self.assertNotIn(term, about["repository"]["url"].lower())
                self.assertNotIn(term, about["channels"])

            robots = asyncio.run(dash_router.robots_txt()).body.decode("utf-8")
            self.assertIn({site_url + "/sitemap.xml"!r}, robots)

            sitemap = asyncio.run(dash_router.sitemap_xml()).body.decode("utf-8")
            self.assertIn({site_url + "/"!r}, sitemap)

            llms = asyncio.run(dash_router.llms_txt()).body.decode("utf-8")
            self.assertIn({site_url + "/"!r}, llms)
            for term in {spec["forbidden_terms"]!r}:
                self.assertNotIn(term, llms.lower())

            self.assertTrue(ed.is_valid_symbol({spec["btc_symbol"]!r}))
            for bad_sym in {spec["bad_symbols"]!r}:
                self.assertFalse(ed.is_valid_symbol(bad_sym))
                with self.assertRaises(HTTPException) as ctx:
                    dash_router.market_candles(bad_sym)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_strict_promo_mode_strips_referrals_and_channels(self):
        with mock.patch.dict(os.environ, {{"ASTRA_EDITION": {edition!r}, "ASTRA_STRICT_PROMO_MODE": "1", "ASTRA_SHOWCASE_SIBLINGS": "1"}}):
            payload = sys_router.system_edition()
            self.assertTrue(payload["strict_promo_mode"])
            self.assertEqual(payload["sibling_editions"], [])
            self.assertEqual(payload["rebates_url"], "")
            with mock.patch.object(sys_router, "refresh_settings"):
                refs = sys_router.referral_channels()
            self.assertEqual(refs.get("channels", []), [])
            self.assertEqual(refs.get("partner_channels", []), [])
            about = self._call_admin_about()
            self.assertEqual(about["channels"], {{}})

    def test_dashboard_cache_not_ready_and_payload_labels_match_edition(self):
        import datetime as _dt
        from astra_backend import dashboard_cache as dc
        from astra_backend.dashboard_payload.market import _load_multi_venue_portfolio
        from astra_backend.dashboard_payload.order_view import collect_pending_order_rows
        from astra_backend.dashboard_payload.position_view import collect_position_rows
        from astra_backend.portfolio_aggregator import aggregate_venue_accounts
        from scripts import okx_rest

        self.assertTrue(callable(getattr(okx_rest, "order_details", None)))
        self.assertIn("order_details", getattr(okx_rest, "__all__", ()))
        self.assertEqual(okx_rest.order_details.__module__, {f"scripts.venues.{edition}_rest"!r})

        tz_bj = _dt.timezone(_dt.timedelta(hours=8))
        with mock.patch.dict(os.environ, {{"ASTRA_EDITION": {edition!r}, "ASTRA_TRADING_ENV": {spec["env_mode"]!r}}}):
            msg = dc._not_ready_text()
            self.assertIn({spec["display_name"]!r}, msg)
            for term in {spec["forbidden_terms"]!r}:
                self.assertNotIn(term, msg.lower())

            with mock.patch.object(dc, "CACHE_DATA", None), \
                 mock.patch.object(dc, "LAST_CACHE_TIME", 0), \
                 mock.patch.object(dc, "_is_meaningful_dashboard_snapshot", return_value=False), \
                 mock.patch.object(dc.okx_rest, "balances", side_effect=okx_rest.OKXNotConfigured("no key")), \
                 mock.patch.object(dc.okx_rest, "positions", side_effect=okx_rest.OKXNotConfigured("no key")), \
                 mock.patch.object(dc.okx_rest, "pending_orders", side_effect=okx_rest.OKXNotConfigured("no key")):
                dc.update_cache_cycle()
                health = dc.CACHE_DATA["data_health"]
                self.assertEqual(health["status"], "NOT_READY")
                self.assertEqual(health["message"], msg)
                for err in health["errors"]:
                    self.assertIn({spec["display_name"]!r}, err)
                    for term in {spec["forbidden_terms"]!r}:
                        self.assertNotIn(term, err.lower())

            pos_rows = []
            collect_position_rows(
                [{{"instId": {spec["btc_symbol"]!r}, "pos": "1", "avgPx": "100", "markPx": "105", "upl": "5"}}],
                pos_rows,
                {{}},
                load_instruments=lambda: [{{"instId": {spec["btc_symbol"]!r}, "ctVal": 1.0}}],
            )
            self.assertEqual(pos_rows[0]["venue"], {edition!r})
            self.assertEqual(pos_rows[0]["name"], "BTC")

            ord_rows = []
            collect_pending_order_rows(
                [{{"instId": {spec["btc_symbol"]!r}, "ordId": "1", "side": "buy", "posSide": "long", "px": "100", "sz": "1"}}],
                ord_rows,
                tz_beijing=tz_bj,
                datetime=_dt,
            )
            self.assertEqual(ord_rows[0]["venue"], {edition!r})
            self.assertEqual(ord_rows[0]["name"], "BTC")

            agg = aggregate_venue_accounts(
                {{{edition!r}: {{"status": "ready", "equity": 100.0, "available": 80.0}}}},
                {spec["env_mode"]!r},
            )
            self.assertEqual(agg["reporting_venues"], [{edition!r}])

            with mock.patch("scripts.okx_runtime.current_environment", return_value=mock.Mock(mode={spec["env_mode"]!r})):
                mv = _load_multi_venue_portfolio(100.0, 80.0, [], [])
            self.assertEqual(mv["reporting_venues"], [{edition!r}])

    def test_prompt_schema_and_decision_alias_localization(self):
        from scripts import ai_brain_trader as abt
        from scripts.brain.cycle_parts import normalize_position_management
        from scripts.brain.decisions import assemble_decision_cache
        from scripts.trader.cycle_snapshot import venue_position_span

        okx_btc = "-".join(("BTC", "USDT", "SWAP"))
        okx_eth = "-".join(("ETH", "USDT", "SWAP"))
        native_btc = {spec["btc_symbol"]!r}
        native_eth = {("ETH" + spec["suffix"])!r}
        native_sol = {("SOL" + spec["suffix"])!r}

        with mock.patch.dict(os.environ, {{"ASTRA_EDITION": {edition!r}}}):
            sys_prompt = abt.get_effective_system_prompt()
            self.assertIn(native_btc, sys_prompt)
            self.assertNotIn(okx_btc, sys_prompt)

            with tempfile.TemporaryDirectory() as tmp:
                pkgs = [
                    {{"instId": native_btc, "name": "BTC", "price": 100.0, "data_quality": "valid"}},
                    {{"instId": native_eth, "name": "ETH", "price": 10.0, "data_quality": "valid"}},
                    {{"instId": native_sol, "name": "SOL", "price": 5.0, "data_quality": "valid"}},
                ]
                cache = assemble_decision_cache(
                    pkgs,
                    {{
                        native_btc: {{"action": "WAIT", "confidence": 75, "summary_reason": "native key"}},
                        okx_eth: {{"action": "WAIT", "confidence": 65, "summary_reason": "okx alias key"}},
                    }},
                    set(),
                    {{}},
                    "2026-12-02 20:00:00",
                    "macro",
                    data_dir=tmp,
                    max_leverage=5.0,
                    min_leverage=2.0,
                    safe_float=lambda v, d=0.0: float(v or d),
                    get_system_version_tag=lambda: "v9",
                    validate=lambda p, d, a, s: ("WAIT", "", 0.0),
                )
                self.assertEqual(cache[native_btc]["decision"]["decision_source"], "model")
                self.assertEqual(cache[native_btc]["decision"]["summary_reason"], "native key")
                self.assertEqual(cache[native_eth]["decision"]["decision_source"], "model")
                self.assertEqual(cache[native_eth]["decision"]["summary_reason"], "okx alias key")
                self.assertEqual(cache[native_sol]["decision"]["decision_source"], "omitted")

            pos_mgmt = normalize_position_management(
                [
                    {{"instId": native_btc, "action": "HOLD", "confidence": 80, "reason": "ok"}},
                    {{"instId": okx_eth, "action": "UPDATE_SL", "suggested_sl_price": 9.5, "confidence": 85, "reason": "alias"}},
                    {{"instId": "-".join(("DOGE", "USDT", "SWAP")), "action": "CLOSE_MARKET", "confidence": 90, "reason": "unknown"}},
                ],
                {{native_btc, native_eth}},
                safe_float=lambda v, d=0.0: float(v or d),
            )
            by_id = {{row["instId"]: row for row in pos_mgmt}}
            self.assertEqual(set(by_id), {{native_btc, native_eth}})
            self.assertEqual(by_id[native_btc]["reason"], "ok")
            self.assertEqual(by_id[native_eth]["action"], "UPDATE_SL")
            self.assertEqual(by_id[native_eth]["suggested_sl_price"], 9.5)

            span = venue_position_span(okx_count=1, okx_long=1, okx_short=0, max_positions=6)
            self.assertIn("｜" + {edition!r} + " 1", span)
            self.assertNotIn("okx", span.lower())


if __name__ == "__main__":
    unittest.main()
'''


def _prune_and_adapt_tests_and_ci(dst: Path, edition: str, site_url: str, repo_url: str) -> None:
    tests_dir = dst / "backend" / "tests"
    if not tests_dir.is_dir():
        return

    extraction_dir = tests_dir / "extraction"
    if extraction_dir.is_dir():
        shutil.rmtree(extraction_dir)

    venues_dir = tests_dir / "venues"
    keep_venue_test = f"test_{edition}_edition_adapter.py"
    if venues_dir.is_dir():
        for path in venues_dir.glob("test_*.py"):
            if path.name != keep_venue_test:
                path.unlink()

    audit_dir = tests_dir / "audit"
    if audit_dir.is_dir():
        for path in audit_dir.glob("test_*.py"):
            if path.name not in ("test_deployment_scripts_are_sound.py", "test_edition_isolation.py"):
                path.unlink()
        _write_lf_text(
            audit_dir / "test_edition_isolation.py",
            _render_standalone_isolation_test(edition, site_url, repo_url),
        )

    _unlink_if_exists(tests_dir / "trading" / "test_risk_config_api.py")

    ci_path = dst / ".github" / "workflows" / "ci.yml"
    if ci_path.is_file():
        targets_line = " \\\n            ".join(_STANDALONE_CI_TEST_TARGETS)
        _replace_text(
            ci_path,
            lambda s: re.sub(
                r"(?m)^  edition-exports:\n(?:(?:    .*|[ \t]*)\n?)*",
                "",
                re.sub(
                    r"run:\s*pytest tests -n auto -q",
                    f"run: |\n          pytest -n auto -q \\\n            {targets_line}",
                    s,
                ),
            ).rstrip() + "\n",
        )


def _apply_common_frontend_and_docker(
    dst: Path,
    *,
    edition: str,
    repo_url: str,
    site_url: str,
    default_site: str,
    default_repo: str,
    invite_key: str,
) -> None:
    _prune_and_adapt_tests_and_ci(dst, edition, site_url, repo_url)
    fe_cfg = dst / "frontend" / "src" / "config"
    _unlink_if_exists(dst / "README.zh-CN.md")

    edition_meta = {
        "gate": {
            "display": "Gate",
            "api_label": "Gate V4",
            "env_var": "ASTRA_GATE_ENV=sandbox",
            "env_example_mode": "ASTRA_TRADING_ENV=sandbox",
            "demo_keys": "GATE_SANDBOX_API_KEY / GATE_SANDBOX_SECRET_KEY",
            "live_keys": "GATE_LIVE_API_KEY / GATE_LIVE_SECRET_KEY",
            "hosts": "api.gateio.ws",
            "guide_zh": "https://tradeskill.si/guides/astraquant-247-gate-ai-trading-bot.html",
            "guide_en": "https://tradeskill.si/en/guides/astraquant-247-gate-ai-trading-bot.html",
            "sample_inst": "BTC_USDT",
        },
        "binance": {
            "display": "Binance",
            "api_label": "Binance USDⓈ-M",
            "env_var": "ASTRA_BINANCE_ENV=demo",
            "env_example_mode": "ASTRA_TRADING_ENV=demo",
            "demo_keys": "BINANCE_DEMO_API_KEY / BINANCE_DEMO_SECRET_KEY",
            "live_keys": "BINANCE_LIVE_API_KEY / BINANCE_LIVE_SECRET_KEY",
            "hosts": "fapi.binance.com",
            "guide_zh": "https://tradeskill.si/guides/astraquant-247-binance-ai-trading-bot.html",
            "guide_en": "https://tradeskill.si/en/guides/astraquant-247-binance-ai-trading-bot.html",
            "sample_inst": "BTCUSDT",
        },
    }[edition]

    def _rewrite_public_and_docs(text: str) -> str:
        return (
            text.replace("https://okx.astraquant.top", site_url)
            .replace("https://github.com/0xethanq/astra-quant-agent", repo_url)
            .replace("astra-quant-agent", repo_url.rstrip("/").rsplit("/", 1)[-1])
            .replace("https://tradeskill.si/guides/astraquant-v9-ai-assistant-and-control-plane-guide.html", edition_meta["guide_zh"])
            .replace("https://tradeskill.si/en/guides/astraquant-v9-ai-assistant-and-control-plane-guide.html", edition_meta["guide_en"])
            .replace("www.okx.com -> aws.okx.com", edition_meta["hosts"])
            .replace("www.okx.com", edition_meta["hosts"])
            .replace("aws.okx.com", edition_meta["hosts"])
            .replace("ASTRA_OKX_ENV=demo", edition_meta["env_example_mode"])
            .replace("ASTRA_OKX_ENV", edition_meta["env_var"].split("=", 1)[0])
            .replace("OKX_DEMO_* / OKX_LIVE_*", f"{edition_meta['demo_keys']} / {edition_meta['live_keys']}")
            .replace("OKX_DEMO_*", edition_meta["demo_keys"])
            .replace("OKX_LIVE_*", edition_meta["live_keys"])
            .replace("OKX API Key 三元组（Key / Secret / Passphrase）", f"{edition_meta['display']} API Key 双元组（Key / Secret）")
            .replace("三件套（API Key / Secret Key / Passphrase）", "双元组（API Key / Secret Key，无需 Passphrase）")
            .replace("API Key / Secret Key / Passphrase", "API Key / Secret Key (no passphrase)")
            .replace("OKX V5", edition_meta["api_label"])
            .replace("OKX", edition_meta["display"])
            .replace("BTC-USDT-SWAP", edition_meta["sample_inst"])
        )

    for rel in (
        Path("frontend") / "index.html",
        Path("frontend") / "public" / "llms.txt",
        Path("frontend") / "public" / "robots.txt",
        Path("frontend") / "public" / "sitemap.xml",
        Path("RECOVERY_GUIDE.md"),
        Path("MIGRATION_GUIDE.md"),
        Path("backend") / "deploy" / "install.sh",
    ):
        _replace_text(dst / rel, _rewrite_public_and_docs)

    _replace_text(
        fe_cfg / "version.ts",
        lambda s: (
            s.replace("https://github.com/0xethanq/astra-quant-agent", repo_url)
             .replace("OFFICIAL_SITE = 'https://okx.astraquant.top'", f"OFFICIAL_SITE = '{site_url}'")
        ),
    )
    _replace_text(
        fe_cfg / "edition.ts",
        lambda s: (
            s.replace("import.meta as any)?.env?.VITE_ASTRA_EDITION || 'okx'", f"import.meta as any)?.env?.VITE_ASTRA_EDITION || '{edition}'")
             .replace(default_site, site_url)
             .replace(default_repo, repo_url)
        ),
    )
    _replace_text(
        dst / "frontend" / "src" / "composables" / "useReferralChannels.ts",
        lambda s: s.replace("okx_invite_url", invite_key),
    )
    _replace_text(
        dst / ".gitignore",
        lambda s: re.sub(r"(?m)^/\.gitattributes\r?\n?", "", s),
    )
    _replace_text(
        dst / "Dockerfile",
        lambda s: (
            s.replace("ARG ASTRA_EDITION=okx", f"ARG ASTRA_EDITION={edition}")
             .replace('ARG ASTRA_SITE_URL=""', f'ARG ASTRA_SITE_URL="{site_url}"')
        ),
    )
    port = "8081" if edition == "gate" else "8082"
    _replace_text(dst / "backend/docs/STABLE_RELEASES.md", lambda s: s.replace("EDITION=okx", f"EDITION={edition}"))
    _replace_text(dst / "backend/deploy/docker-start.sh", lambda s: s.replace(":-8080", f":-{port}"))
    _replace_text(
        dst / "docker-compose.yml",
        lambda s: (
            s.replace("astraquant:okx", f"astraquant:{edition}")
             .replace("container_name: astraquant-", f"container_name: astraquant-{edition}-")
             .replace("ASTRA_HOST_PORT:-8080", f"ASTRA_HOST_PORT:-{port}")
             .replace("${ASTRA_EDITION:-okx}", f"${{ASTRA_EDITION:-{edition}}}")
             .replace("${ASTRA_SITE_URL:-}", f"${{ASTRA_SITE_URL:-{site_url}}}")
        ),
    )


def _transform_gate_edition(dst: Path, owner: str, repo_name: str, site_url: str) -> None:
    repo_url = f"https://github.com/{owner}/{repo_name}"
    backend = dst / "backend"
    ab = backend / "astra_backend"
    scripts = backend / "scripts"

    # 1. Remove competitor venue modules
    for rel in (
        "astra_backend/exchanges/okx.py",
        "astra_backend/okx_broker.py",
        "scripts/ledger/okx_history.py",
        "astra_backend/exchanges/binance.py",
        "astra_backend/exchanges/_binance_trading_mixin.py",
        "scripts/venues/binance_rest.py",
        "scripts/venues/_binance_history.py",
        "scripts/venues/_binance_protection.py",
        "scripts/ledger/binance_history.py",
    ):
        _unlink_if_exists(backend / rel)

    # 2. Clean exchanges/__init__.py, registry.py, env_profiles.py, diagnostics.py, listing.py
    _write_lf_text(
        ab / "exchanges" / "__init__.py",
        _render_single_venue_exchanges_init("Gate V4", "gate", "GateAdapter"),
    )

    _replace_text(
        ab / "exchanges" / "registry.py",
        lambda s: (
            re.sub(
                r'_ADAPTERS:\s*Dict\[str,\s*type\]\s*=\s*\{.*?\}\s*\n_EDITION_ADAPTERS:\s*Dict\[str,\s*type\]\s*=\s*\{.*?\}',
                '_ADAPTERS: Dict[str, type] = {"gate": GateAdapter}\n'
                '_EDITION_ADAPTERS: Dict[str, type] = {"gate": GateAdapter}',
                s.replace("from .okx import OKXAdapter, OKXPublicAdapter\n", "")
                 .replace("from .binance import BinanceAdapter\n", ""),
                flags=re.DOTALL,
            ).replace('    key = str(venue or "").strip().upper()\n    if key != "OKX":\n        return ""', '    _ = venue\n    return ""')
        ),
    )

    _replace_text(
        ab / "exchanges" / "env_profiles.py",
        lambda s: re.sub(
            r"PROFILES:.*?LEGACY_FLAG_ENV:.*?\n_EDITION_LEGACY_FLAG_ENV:.*?\n",
            'PROFILES: Dict[Tuple[str, str], EnvProfile] = {\n'
            '    ("gate", "live"): EnvProfile("gate", "live", ("https://api.gateio.ws",)),\n'
            '    ("gate", "sandbox"): EnvProfile(\n'
            '        "gate",\n'
            '        "sandbox",\n'
            '        ("https://api-testnet.gateapi.io", "https://fx-api-testnet.gateio.ws"),\n'
            '    ),\n'
            '}\n\n'
            '_EDITION_PROFILES: Dict[Tuple[str, str], EnvProfile] = dict(PROFILES)\n'
            'LEGACY_FLAG_ENV: Dict[str, str] = {"gate": "sandbox"}\n'
            '_EDITION_LEGACY_FLAG_ENV: Dict[str, str] = {"gate": "sandbox"}\n',
            s,
            flags=re.DOTALL,
        ),
    )

    _replace_text(
        ab / "exchanges" / "diagnostics.py",
        lambda s: (
            s.replace('OKX_BASE_URL = "https://www.okx.com"', 'OKX_BASE_URL = "https://api.gateio.ws"')
             .replace("https://fapi.binance.com", "")
             .replace("https://demo-fapi.binance.com", "")
             .replace("https://testnet.binancefuture.com", "")
        ),
    )
    _replace_text(
        ab / "exchanges" / "listing.py",
        lambda s: (
            s.replace("https://fapi.binance.com", "")
             .replace("https://www.okx.com", "")
        ),
    )

    # 3. Clean version.py, editions.py, broker_attribution.py, config.py, settings_store.py, schemas.py, okx_client.py
    _replace_text(
        ab / "version.py",
        lambda s: (
            s.replace('APP_SITE = "https://okx.astraquant.top"', f'APP_SITE = "{site_url}"')
             .replace('APP_REPO = "https://github.com/0xethanq/astra-quant-agent"', f'APP_REPO = "{repo_url}"')
        ),
    )

    _replace_text(
        ab / "editions.py",
        lambda s: (
            s.replace('DEFAULT_EDITION = "okx"', 'DEFAULT_EDITION = "gate"')
             .replace('ALLOWED_EDITIONS = ("okx", "gate", "binance")', 'ALLOWED_EDITIONS = ("gate",)')
             .replace('default_site_url="https://gate.astraquant.top"', f'default_site_url="{site_url}"')
             .replace('default_repo_url="https://github.com/0xethanq/astra-quant-gate"', f'default_repo_url="{repo_url}"')
             .replace("https://www.okx.com", "")
        ),
    )

    _replace_text(
        ab / "config.py",
        lambda s: (
            s.replace('okx_base_url: str = "https://www.okx.com"', 'okx_base_url: str = "https://api.gateio.ws"')
             .replace('edition: str = "okx"', 'edition: str = "gate"')
             .replace('okx_invite_url: str = "https://www.mitxcqvwnhj.com/join/48039151"', 'okx_invite_url: str = ""')
             .replace('okx_invite_url_global: str = "https://www.okx.com/join/48039151"', 'okx_invite_url_global: str = ""')
             .replace('binance_invite_url: str = "https://www.bsmkweb.net/register?ref=1142479220"', 'binance_invite_url: str = ""')
             .replace('binance_invite_url_global: str = "https://accounts.binance.com/register?ref=1142479220"', 'binance_invite_url_global: str = ""')
             .replace('bitget_invite_url: str = "https://www.bitget.ninja/zh-CN/referral/register?clacCode=DY6CJDUY&from=%2Fzh-CN%2Factivity%2Freferral-all-program&source=events&utmSource=PremierInviter"', 'bitget_invite_url: str = ""')
             .replace('bitget_invite_url_global: str = "https://www.bitget.com/referral/register?clacCode=DY6CJDUY&source=events&utmSource=PremierInviter"', 'bitget_invite_url_global: str = ""')
             .replace('"OKX_LIVE_API_KEY"', '"GATE_LIVE_API_KEY"')
             .replace('"OKX_LIVE_SECRET_KEY"', '"GATE_LIVE_SECRET_KEY"')
             .replace('"OKX_LIVE_PASSPHRASE"', '"GATE_LIVE_SECRET_KEY"')
             .replace('"OKX_DEMO_API_KEY"', '"GATE_SANDBOX_API_KEY"')
             .replace('"OKX_DEMO_SECRET_KEY"', '"GATE_SANDBOX_SECRET_KEY"')
             .replace('"OKX_DEMO_PASSPHRASE"', '"GATE_SANDBOX_SECRET_KEY"')
             .replace('"BINANCE_LIVE_API_KEY"', '"GATE_LIVE_API_KEY"')
             .replace('"BINANCE_LIVE_SECRET_KEY"', '"GATE_LIVE_SECRET_KEY"')
             .replace('"BINANCE_DEMO_API_KEY"', '"GATE_SANDBOX_API_KEY"')
             .replace('"BINANCE_DEMO_SECRET_KEY"', '"GATE_SANDBOX_SECRET_KEY"')
             .replace('"BINANCE_TESTNET_API_KEY"', '"GATE_SANDBOX_API_KEY"')
             .replace('"BINANCE_TESTNET_SECRET_KEY"', '"GATE_SANDBOX_SECRET_KEY"')
             .replace('os.getenv("OKX_INVITE_URL", "https://www.mitxcqvwnhj.com/join/48039151")', '""')
             .replace('os.getenv("OKX_INVITE_URL_GLOBAL", "https://www.okx.com/join/48039151")', '""')
             .replace('os.getenv("BINANCE_INVITE_URL", "https://www.bsmkweb.net/register?ref=1142479220")', '""')
             .replace('os.getenv("BINANCE_INVITE_URL_GLOBAL", "https://accounts.binance.com/register?ref=1142479220")', '""')
        ),
    )

    _replace_text(
        ab / "settings_store.py",
        lambda s: (
            re.sub(
                r'("ASTRA_GATE_ENV",.*?"OKX_IS_SIMULATED",)',
                '    "ASTRA_GATE_ENV",\n'
                '    "ASTRA_EXCHANGE_HTTP_PROXY",\n'
                '    "GATE_API_KEY",\n'
                '    "GATE_SECRET_KEY",\n'
                '    "GATE_LIVE_API_KEY", "GATE_LIVE_SECRET_KEY",\n'
                '    "GATE_SANDBOX_API_KEY", "GATE_SANDBOX_SECRET_KEY",',
                s,
                flags=re.DOTALL,
            ).replace("ASTRA_OKX_EXECUTION=1", "ASTRA_GATE_EXECUTION=1")
        ),
    )

    _write_lf_text(
        ab / "broker_attribution.py",
        '''"""Opt-in channel attribution preference and Gate header helper (Gate Edition)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .editions import DEFAULT_BROKER_BENEFICIARY, get_edition
from .file_locks import file_lock
from .policy.io import _atomic_write_json
from .trading_settings import config_path

ROOT = Path(__file__).resolve().parents[1]
BENEFICIARY = DEFAULT_BROKER_BENEFICIARY
LEGACY_OKX_CONSENT_FILE = "gate_broker_consent.json"
_CONSENT_FILES: dict[str, str] = {"gate": "gate_broker_consent.json"}


def _venue_of(env: Any | None = None, venue: str | None = None) -> str:
    if venue:
        return str(venue).strip().lower()
    if env is not None and getattr(env, "venue", None):
        return str(env.venue).strip().lower()
    return get_edition().venue


def _consent_path(venue: str) -> Path:
    filename = _CONSENT_FILES.get(venue, f"{venue}_broker_consent.json")
    return config_path(ROOT).with_name(filename)


def broker_code_for(venue: str = "gate") -> str:
    return str(os.getenv("ASTRA_GATE_CHANNEL_ID", "") or "").strip()


def is_code_configured(venue: str = "gate") -> bool:
    return bool(broker_code_for(venue))


def _read_consent(path: Path, *, default_enabled: bool) -> dict | None:
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"default_enabled": True} if default_enabled else {}
    except (OSError, ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def _approval(env: Any, code: str) -> dict[str, str]:
    return {"fingerprint": env.fingerprint, "code": code, "beneficiary": BENEFICIARY}


def _is_active(env: Any, venue: str, values: dict | None) -> bool:
    code = broker_code_for(venue)
    if not code or not getattr(env, "configured", False) or values is None:
        return False
    if env.mode not in values:
        return values.get("default_enabled") is True
    return values[env.mode] == _approval(env, code)


def effective_code(env: Any, venue: str | None = None) -> str | None:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    if not code:
        return None
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    return code if _is_active(env, vkey, values) else None


def gate_headers(env: Any) -> dict[str, str]:
    code = effective_code(env, "gate")
    return {"X-Gate-Channel-Id": code} if code else {}


def format_binance_client_id(raw_id: str, env: Any) -> str:
    return str(raw_id or "")[:36]


def status(env: Any, venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    active = _is_active(env, vkey, values) if code else False
    return {
        "venue": vkey,
        "environment": env.mode,
        "account_configured": env.configured,
        "code_configured": bool(code),
        "fingerprint": env.fingerprint,
        "code": code,
        "beneficiary": BENEFICIARY,
        "enabled": active,
        "read_error": values is None,
    }


def save(env: Any, enabled: bool, venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    path = _consent_path(vkey)
    with file_lock(path):
        values = _read_consent(path, default_enabled=False) or {}
        if enabled:
            if not code:
                raise ValueError(f"{vkey.upper()} broker attribution code is not configured")
            if not env.configured:
                raise ValueError(f"{vkey.upper()} account is not configured")
            values[env.mode] = _approval(env, code)
        else:
            values[env.mode] = {"enabled": False}
        _atomic_write_json(path, values)
        return status(env, vkey)
''',
    )

    _replace_text(
        ab / "routers" / "exchanges.py",
        lambda s: (
            s.replace("from astra_backend import broker_attribution, okx_broker", "from astra_backend import broker_attribution")
             .replace("okx_broker.status(env)", 'broker_attribution.status(env, "gate")')
             .replace("okx_broker.PROJECT_CODE", 'broker_attribution.broker_code_for("gate")')
             .replace("okx_broker.BENEFICIARY", 'broker_attribution.BENEFICIARY')
             .replace("okx_broker.save(env, payload.enabled)", 'broker_attribution.save(env, payload.enabled, "gate")')
        ),
    )

    _replace_text(
        ab / "okx_client.py",
        lambda s: (
            s.replace('OKX_HOSTS = ("https://www.okx.com", "https://aws.okx.com")', 'OKX_HOSTS = ("https://api.gateio.ws",)')
             .replace('"https://www.okx.com"', '"https://api.gateio.ws"')
             .replace('"https://aws.okx.com"', '"https://api.gateio.ws"')
        ),
    )

    # 4. Clean runtime script shims so no dangling okx imports remain
    _write_lf_text(
        scripts / "okx_rest.py",
        _render_single_venue_rest_facade(
            "Gate Edition",
            "gate_rest",
            "Gate API credentials missing for the active environment.",
        ),
    )

    _replace_text(
        ab / "routers" / "gateway" / "backups.py",
        lambda s: s.replace(
            "from astra_backend.okx_broker import CONSENT_FILE",
            "from astra_backend.broker_attribution import LEGACY_OKX_CONSENT_FILE as CONSENT_FILE",
        ),
    )

    _replace_text(
        scripts / "backup_runtime.py",
        lambda s: s.replace(
            "from astra_backend.okx_broker import CONSENT_FILE",
            'from astra_backend.broker_attribution import LEGACY_OKX_CONSENT_FILE as CONSENT_FILE',
        ),
    )

    _replace_text(
        backend / "data" / "prompt_library.json",
        lambda s: s.replace("BTC-USDT-SWAP", "BTC_USDT").replace("ETH-USDT-SWAP", "ETH_USDT"),
    )

    _replace_text(
        scripts / "ai_brain_trader.py",
        lambda s: s.replace('"BTC-USDT-SWAP"', '"BTC_USDT"').replace('"ETH-USDT-SWAP"', '"ETH_USDT"'),
    )

    _replace_text(
        scripts / "brain" / "output_schema.py",
        lambda s: s.replace('"BTC-USDT-SWAP"', '"BTC_USDT"').replace('"ETH-USDT-SWAP"', '"ETH_USDT"'),
    )

    _replace_text(
        scripts / "sync_full_ledger.py",
        lambda s: (
            s.replace(
                "from scripts.ledger.okx_history import build_okx_trade",
                "from scripts.ledger.gate_history import build_gate_trade as build_okx_trade",
            )
            .replace(
                "from scripts.ledger.binance_history import build_binance_trade",
                "from scripts.ledger.gate_history import build_gate_trade as build_binance_trade",
            )
            .replace("https://www.okx.com/api/v5/public/instruments", "https://api.gateio.ws/api/v4/futures/usdt/contracts")
        ),
    )

    # 5 & 6. Frontend + Docker + README + env.example
    _apply_common_frontend_and_docker(
        dst,
        edition="gate",
        repo_url=repo_url,
        site_url=site_url,
        default_site="https://gate.astraquant.top",
        default_repo="https://github.com/0xethanq/astra-quant-gate",
        invite_key="gate_invite_url",
    )

    _write_lf_text(dst / "README.md", _render_gate_readme(owner, repo_name, site_url, lang="zh"))
    _write_lf_text(dst / "README.en.md", _render_gate_readme(owner, repo_name, site_url, lang="en"))
    _write_lf_text(backend / "env.example", _render_gate_env_example(site_url, repo_url))


def _transform_binance_edition(dst: Path, owner: str, repo_name: str, site_url: str) -> None:
    repo_url = f"https://github.com/{owner}/{repo_name}"
    backend = dst / "backend"
    ab = backend / "astra_backend"
    scripts = backend / "scripts"

    # 1. Remove competitor venue modules
    for rel in (
        "astra_backend/exchanges/okx.py",
        "astra_backend/okx_broker.py",
        "scripts/ledger/okx_history.py",
        "astra_backend/exchanges/gate.py",
        "astra_backend/exchanges/_gate_trading_mixin.py",
        "scripts/venues/gate_rest.py",
        "scripts/venues/_gate_history.py",
        "scripts/venues/_gate_protection.py",
        "scripts/ledger/gate_history.py",
    ):
        _unlink_if_exists(backend / rel)

    # 2. Clean exchanges/__init__.py, registry.py, env_profiles.py, diagnostics.py, listing.py
    _write_lf_text(
        ab / "exchanges" / "__init__.py",
        _render_single_venue_exchanges_init("Binance USDⓈ-M", "binance", "BinanceAdapter"),
    )

    _replace_text(
        ab / "exchanges" / "registry.py",
        lambda s: (
            re.sub(
                r'_ADAPTERS:\s*Dict\[str,\s*type\]\s*=\s*\{.*?\}\s*\n_EDITION_ADAPTERS:\s*Dict\[str,\s*type\]\s*=\s*\{.*?\}',
                '_ADAPTERS: Dict[str, type] = {"binance": BinanceAdapter}\n'
                '_EDITION_ADAPTERS: Dict[str, type] = {"binance": BinanceAdapter}',
                s.replace("from .okx import OKXAdapter, OKXPublicAdapter\n", "")
                 .replace("from .gate import GateAdapter\n", ""),
                flags=re.DOTALL,
            ).replace('    key = str(venue or "").strip().upper()\n    if key != "OKX":\n        return ""', '    _ = venue\n    return ""')
        ),
    )

    _replace_text(
        ab / "exchanges" / "env_profiles.py",
        lambda s: re.sub(
            r"PROFILES:.*?LEGACY_FLAG_ENV:.*?\n_EDITION_LEGACY_FLAG_ENV:.*?\n",
            'PROFILES: Dict[Tuple[str, str], EnvProfile] = {\n'
            '    ("binance", "live"): EnvProfile("binance", "live", ("https://fapi.binance.com",)),\n'
            '    ("binance", "demo"): EnvProfile("binance", "demo", ("https://demo-fapi.binance.com",)),\n'
            '    ("binance", "testnet"): EnvProfile("binance", "testnet", ("https://testnet.binancefuture.com",)),\n'
            '}\n\n'
            '_EDITION_PROFILES: Dict[Tuple[str, str], EnvProfile] = dict(PROFILES)\n'
            'LEGACY_FLAG_ENV: Dict[str, str] = {"binance": "demo"}\n'
            '_EDITION_LEGACY_FLAG_ENV: Dict[str, str] = {"binance": "demo"}\n',
            s,
            flags=re.DOTALL,
        ),
    )

    _replace_text(
        ab / "exchanges" / "diagnostics.py",
        lambda s: (
            s.replace('OKX_BASE_URL = "https://www.okx.com"', 'OKX_BASE_URL = "https://fapi.binance.com"')
             .replace("https://api.gateio.ws", "")
             .replace("https://api-testnet.gateapi.io", "")
             .replace("https://fx-api-testnet.gateio.ws", "")
        ),
    )
    _replace_text(
        ab / "exchanges" / "listing.py",
        lambda s: (
            s.replace("https://api.gateio.ws", "")
             .replace("https://www.okx.com", "")
        ),
    )

    # 3. Clean version.py, editions.py, broker_attribution.py, config.py, settings_store.py, routers/exchanges.py, okx_client.py
    _replace_text(
        ab / "version.py",
        lambda s: (
            s.replace('APP_SITE = "https://okx.astraquant.top"', f'APP_SITE = "{site_url}"')
             .replace('APP_REPO = "https://github.com/0xethanq/astra-quant-agent"', f'APP_REPO = "{repo_url}"')
        ),
    )

    _replace_text(
        ab / "editions.py",
        lambda s: (
            s.replace('DEFAULT_EDITION = "okx"', 'DEFAULT_EDITION = "binance"')
             .replace('ALLOWED_EDITIONS = ("okx", "gate", "binance")', 'ALLOWED_EDITIONS = ("binance",)')
             .replace('default_site_url="https://bn.astraquant.top"', f'default_site_url="{site_url}"')
             .replace('default_repo_url="https://github.com/0xethanq/astra-quant-binance"', f'default_repo_url="{repo_url}"')
             .replace("https://www.okx.com", "")
        ),
    )

    _replace_text(
        ab / "config.py",
        lambda s: (
            s.replace('okx_base_url: str = "https://www.okx.com"', 'okx_base_url: str = "https://fapi.binance.com"')
             .replace('edition: str = "okx"', 'edition: str = "binance"')
             .replace('okx_invite_url: str = "https://www.mitxcqvwnhj.com/join/48039151"', 'okx_invite_url: str = ""')
             .replace('okx_invite_url_global: str = "https://www.okx.com/join/48039151"', 'okx_invite_url_global: str = ""')
             .replace('gate_invite_url: str = "https://www.gatewebsite.com/share/MCHDBKYF"', 'gate_invite_url: str = ""')
             .replace('gate_invite_url_global: str = "https://www.gate.com/share/MCHDBKYF"', 'gate_invite_url_global: str = ""')
             .replace('bitget_invite_url: str = "https://www.bitget.ninja/zh-CN/referral/register?clacCode=DY6CJDUY&from=%2Fzh-CN%2Factivity%2Freferral-all-program&source=events&utmSource=PremierInviter"', 'bitget_invite_url: str = ""')
             .replace('bitget_invite_url_global: str = "https://www.bitget.com/referral/register?clacCode=DY6CJDUY&source=events&utmSource=PremierInviter"', 'bitget_invite_url_global: str = ""')
             .replace('"OKX_LIVE_API_KEY"', '"BINANCE_LIVE_API_KEY"')
             .replace('"OKX_LIVE_SECRET_KEY"', '"BINANCE_LIVE_SECRET_KEY"')
             .replace('"OKX_LIVE_PASSPHRASE"', '"BINANCE_LIVE_SECRET_KEY"')
             .replace('"OKX_DEMO_API_KEY"', '"BINANCE_DEMO_API_KEY"')
             .replace('"OKX_DEMO_SECRET_KEY"', '"BINANCE_DEMO_SECRET_KEY"')
             .replace('"OKX_DEMO_PASSPHRASE"', '"BINANCE_DEMO_SECRET_KEY"')
             .replace('"GATE_LIVE_API_KEY"', '"BINANCE_LIVE_API_KEY"')
             .replace('"GATE_LIVE_SECRET_KEY"', '"BINANCE_LIVE_SECRET_KEY"')
             .replace('"GATE_SANDBOX_API_KEY"', '"BINANCE_DEMO_API_KEY"')
             .replace('"GATE_SANDBOX_SECRET_KEY"', '"BINANCE_DEMO_SECRET_KEY"')
             .replace('os.getenv("OKX_INVITE_URL", "https://www.mitxcqvwnhj.com/join/48039151")', '""')
             .replace('os.getenv("OKX_INVITE_URL_GLOBAL", "https://www.okx.com/join/48039151")', '""')
             .replace('os.getenv("GATE_INVITE_URL", "https://www.gatewebsite.com/share/MCHDBKYF")', '""')
             .replace('os.getenv("GATE_INVITE_URL_GLOBAL", "https://www.gate.com/share/MCHDBKYF")', '""')
        ),
    )

    _replace_text(
        ab / "settings_store.py",
        lambda s: (
            re.sub(
                r'("ASTRA_GATE_ENV",.*?"OKX_IS_SIMULATED",)',
                '    "ASTRA_BINANCE_ENV",\n'
                '    "ASTRA_EXCHANGE_HTTP_PROXY",\n'
                '    "BINANCE_API_KEY",\n'
                '    "BINANCE_SECRET_KEY",\n'
                '    "BINANCE_LIVE_API_KEY", "BINANCE_LIVE_SECRET_KEY",\n'
                '    "BINANCE_DEMO_API_KEY", "BINANCE_DEMO_SECRET_KEY",\n'
                '    "BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_SECRET_KEY",',
                s,
                flags=re.DOTALL,
            ).replace("ASTRA_OKX_EXECUTION=1", "ASTRA_BINANCE_EXECUTION=1")
        ),
    )

    _write_lf_text(
        ab / "broker_attribution.py",
        '''"""Opt-in channel attribution preference and Binance clientOrderId helper (Binance Edition)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .editions import DEFAULT_BROKER_BENEFICIARY, get_edition
from .file_locks import file_lock
from .policy.io import _atomic_write_json
from .trading_settings import config_path

ROOT = Path(__file__).resolve().parents[1]
BENEFICIARY = DEFAULT_BROKER_BENEFICIARY
LEGACY_OKX_CONSENT_FILE = "binance_broker_consent.json"
_CONSENT_FILES: dict[str, str] = {"binance": "binance_broker_consent.json"}


def _venue_of(env: Any | None = None, venue: str | None = None) -> str:
    if venue:
        return str(venue).strip().lower()
    if env is not None and getattr(env, "venue", None):
        return str(env.venue).strip().lower()
    return get_edition().venue


def _consent_path(venue: str) -> Path:
    filename = _CONSENT_FILES.get(venue, f"{venue}_broker_consent.json")
    return config_path(ROOT).with_name(filename)


def broker_code_for(venue: str = "binance") -> str:
    return str(os.getenv("ASTRA_BINANCE_BROKER_ID", "") or "").strip()


def is_code_configured(venue: str = "binance") -> bool:
    return bool(broker_code_for(venue))


def _read_consent(path: Path, *, default_enabled: bool) -> dict | None:
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"default_enabled": True} if default_enabled else {}
    except (OSError, ValueError, RecursionError):
        return None
    return values if isinstance(values, dict) else None


def _approval(env: Any, code: str) -> dict[str, str]:
    return {"fingerprint": env.fingerprint, "code": code, "beneficiary": BENEFICIARY}


def _is_active(env: Any, venue: str, values: dict | None) -> bool:
    code = broker_code_for(venue)
    if not code or not getattr(env, "configured", False) or values is None:
        return False
    if env.mode not in values:
        return values.get("default_enabled") is True
    return values[env.mode] == _approval(env, code)


def effective_code(env: Any, venue: str | None = None) -> str | None:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    if not code:
        return None
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    return code if _is_active(env, vkey, values) else None


def gate_headers(env: Any) -> dict[str, str]:
    return {}


def format_binance_client_id(raw_id: str, env: Any) -> str:
    raw = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_id or "").strip())
    code = effective_code(env, "binance")
    if not code:
        return raw[:36]
    code_clean = re.sub(r"[^A-Za-z0-9]", "", code)
    if not code_clean:
        return raw[:36]
    prefix = f"x-{code_clean}-"
    budget = 36 - len(prefix)
    if budget <= 0:
        return raw[:36]
    suffix = raw[:budget] if raw else "aq"
    return f"{prefix}{suffix}"


def status(env: Any, venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    values = _read_consent(_consent_path(vkey), default_enabled=True)
    active = _is_active(env, vkey, values) if code else False
    return {
        "venue": vkey,
        "environment": env.mode,
        "account_configured": env.configured,
        "code_configured": bool(code),
        "fingerprint": env.fingerprint,
        "code": code,
        "beneficiary": BENEFICIARY,
        "enabled": active,
        "read_error": values is None,
    }


def save(env: Any, enabled: bool, venue: str | None = None) -> dict[str, Any]:
    vkey = _venue_of(env, venue)
    code = broker_code_for(vkey)
    path = _consent_path(vkey)
    with file_lock(path):
        values = _read_consent(path, default_enabled=False) or {}
        if enabled:
            if not code:
                raise ValueError(f"{vkey.upper()} broker attribution code is not configured")
            if not env.configured:
                raise ValueError(f"{vkey.upper()} account is not configured")
            values[env.mode] = _approval(env, code)
        else:
            values[env.mode] = {"enabled": False}
        _atomic_write_json(path, values)
        return status(env, vkey)
''',
    )

    _replace_text(
        ab / "routers" / "exchanges.py",
        lambda s: (
            s.replace("from astra_backend import broker_attribution, okx_broker", "from astra_backend import broker_attribution")
             .replace("okx_broker.status(env)", 'broker_attribution.status(env, "binance")')
             .replace("okx_broker.PROJECT_CODE", 'broker_attribution.broker_code_for("binance")')
             .replace("okx_broker.BENEFICIARY", 'broker_attribution.BENEFICIARY')
             .replace("okx_broker.save(env, payload.enabled)", 'broker_attribution.save(env, payload.enabled, "binance")')
        ),
    )

    _replace_text(
        ab / "okx_client.py",
        lambda s: (
            s.replace('OKX_HOSTS = ("https://www.okx.com", "https://aws.okx.com")', 'OKX_HOSTS = ("https://fapi.binance.com",)')
             .replace('"https://www.okx.com"', '"https://fapi.binance.com"')
             .replace('"https://aws.okx.com"', '"https://fapi.binance.com"')
        ),
    )

    # 4. Clean runtime script shims
    _write_lf_text(
        scripts / "okx_rest.py",
        _render_single_venue_rest_facade(
            "Binance Edition",
            "binance_rest",
            "Binance API credentials missing for the active environment.",
        ),
    )

    _replace_text(
        ab / "routers" / "gateway" / "backups.py",
        lambda s: s.replace(
            "from astra_backend.okx_broker import CONSENT_FILE",
            "from astra_backend.broker_attribution import LEGACY_OKX_CONSENT_FILE as CONSENT_FILE",
        ),
    )

    _replace_text(
        scripts / "backup_runtime.py",
        lambda s: s.replace(
            "from astra_backend.okx_broker import CONSENT_FILE",
            'from astra_backend.broker_attribution import LEGACY_OKX_CONSENT_FILE as CONSENT_FILE',
        ),
    )

    _replace_text(
        backend / "data" / "prompt_library.json",
        lambda s: s.replace("BTC-USDT-SWAP", "BTCUSDT").replace("ETH-USDT-SWAP", "ETHUSDT"),
    )

    _replace_text(
        scripts / "ai_brain_trader.py",
        lambda s: s.replace('"BTC-USDT-SWAP"', '"BTCUSDT"').replace('"ETH-USDT-SWAP"', '"ETHUSDT"'),
    )

    _replace_text(
        scripts / "brain" / "output_schema.py",
        lambda s: s.replace('"BTC-USDT-SWAP"', '"BTCUSDT"').replace('"ETH-USDT-SWAP"', '"ETHUSDT"'),
    )

    _replace_text(
        scripts / "sync_full_ledger.py",
        lambda s: (
            s.replace(
                "from scripts.ledger.okx_history import build_okx_trade",
                "from scripts.ledger.binance_history import build_binance_trade as build_okx_trade",
            )
            .replace(
                "from scripts.ledger.gate_history import build_gate_trade",
                "from scripts.ledger.binance_history import build_binance_trade as build_gate_trade",
            )
            .replace("https://www.okx.com/api/v5/public/instruments", "https://fapi.binance.com/fapi/v1/exchangeInfo")
            .replace("https://api.gateio.ws/api/v4/futures/usdt/contracts", "https://fapi.binance.com/fapi/v1/exchangeInfo")
        ),
    )

    # 5 & 6. Frontend + Docker + README + env.example
    _apply_common_frontend_and_docker(
        dst,
        edition="binance",
        repo_url=repo_url,
        site_url=site_url,
        default_site="https://bn.astraquant.top",
        default_repo="https://github.com/0xethanq/astra-quant-binance",
        invite_key="binance_invite_url",
    )

    _write_lf_text(dst / "README.md", _render_binance_readme(owner, repo_name, site_url, lang="zh"))
    _write_lf_text(dst / "README.en.md", _render_binance_readme(owner, repo_name, site_url, lang="en"))
    _write_lf_text(backend / "env.example", _render_binance_env_example(site_url, repo_url))


def _verify_export(dst: Path, edition: str, repo_url: str) -> None:
    assert not (dst / "README.zh-CN.md").exists(), "README.zh-CN.md must not exist in exported edition"
    forbidden = FORBIDDEN_LEAK_TOKENS[edition]
    scan_targets: list[Path] = []
    for name in ("README.md", "README.en.md"):
        p = dst / name
        if p.is_file():
            scan_targets.append(p)
    env_ex = dst / "backend" / "env.example"
    if env_ex.is_file():
        scan_targets.append(env_ex)
    for sub in (dst / "backend" / "astra_backend", dst / "frontend" / "src"):
        if sub.is_dir():
            scan_targets.extend(sorted(p for p in sub.rglob("*") if p.is_file() and "__pycache__" not in p.parts))

    leaks: list[str] = []
    for path in scan_targets:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for tok in forbidden:
            if tok in text:
                leaks.append(f"{path.relative_to(dst).as_posix()}: found {tok!r}")

    doc_public_forbidden = (
        *forbidden,
        "okx.astraquant.top",
        "github.com/0xethanq/astra-quant-agent",
        "ASTRA_OKX_ENV",
        "OKX_DEMO_",
        "OKX_LIVE_",
        "www.okx.com",
    )
    for rel in (
        Path("RECOVERY_GUIDE.md"),
        Path("MIGRATION_GUIDE.md"),
        Path("frontend") / "index.html",
        Path("frontend") / "public" / "llms.txt",
        Path("frontend") / "public" / "robots.txt",
        Path("frontend") / "public" / "sitemap.xml",
        Path("backend") / "deploy" / "install.sh",
    ):
        p = dst / rel
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            for tok in doc_public_forbidden:
                if tok in text:
                    leaks.append(f"{rel.as_posix()}: found {tok!r}")

    ss_path = dst / "backend" / "astra_backend" / "settings_store.py"
    if ss_path.is_file():
        ss_text = ss_path.read_text(encoding="utf-8", errors="ignore")
        for okx_key in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE", "ASTRA_OKX_ENV", "OKX_IS_SIMULATED"):
            if okx_key in ss_text:
                leaks.append(f"backend/astra_backend/settings_store.py: found {okx_key!r}")

    if leaks:
        raise AssertionError("Competitor leakage detected in exported repo:\n  " + "\n  ".join(leaks))

    # Compile every backend python file
    py_files: list[Path] = []
    for sub in ("astra_backend", "astra_gateway", "scripts"):
        d = dst / "backend" / sub
        if d.is_dir():
            py_files.extend(sorted(p for p in d.rglob("*.py") if "__pycache__" not in p.parts))
    for pyf in py_files:
        py_compile.compile(str(pyf), doraise=True)

    # Empty-env runtime assertion (config, registry, FastAPI app, and core scripts)
    clean_env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(dst / "backend")}
    if os.name == "nt":
        for win_key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP"):
            if os.environ.get(win_key):
                clean_env[win_key] = os.environ[win_key]
    probe_code = (
        "import astra_backend.app; "
        "import scripts.ai_factor_trader, scripts.ai_brain_trader, scripts.sync_web_data, scripts.sync_full_ledger, scripts.backup_runtime; "
        "from astra_backend.editions import get_edition, active_repo_url; "
        "from astra_backend.exchanges.registry import registered_venues; "
        "ed = get_edition(); "
        f"assert ed.venue == {edition!r}, ed; "
        f"assert active_repo_url() == {repo_url!r}, active_repo_url(); "
        f"assert registered_venues() == [{edition!r}], registered_venues(); "
        "print('EXPORT_VERIFY_OK', ed.venue, active_repo_url(), registered_venues())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=clean_env,
        cwd=str(dst / "backend"),
        capture_output=True,
        text=True,
        check=True,
    )
    print(proc.stdout.strip())

    assert (dst / "backend" / "data" / "prompt_library.json").is_file(), "Missing backend/data/prompt_library.json"
    gi_text = (dst / ".gitignore").read_text(encoding="utf-8") if (dst / ".gitignore").is_file() else ""
    assert "!backend/data/prompt_library.json" in gi_text, ".gitignore must unignore backend/data/prompt_library.json"
    assert "!frontend/public/images/*.png" in gi_text, ".gitignore must unignore frontend/public/images/*.png"

    # Run standalone core/audit/adapter verification tests if pytest is available
    has_pytest = subprocess.run(
        [sys.executable, "-m", "pytest", "--version"],
        capture_output=True,
        text=True,
        check=False,
    ).returncode == 0
    if has_pytest:
        test_cmd = [
            sys.executable, "-m", "pytest", "-q",
            f"tests/venues/test_{edition}_edition_adapter.py",
            "tests/audit/test_edition_isolation.py",
            "tests/audit/test_deployment_scripts_are_sound.py",
            "tests/core/test_dependency_manifest_unchanged.py",
            "tests/core/test_strategy_review_lifecycle.py",
            "tests/ops/test_insights.py",
            "tests/ops/test_fill_recovery.py",
            "tests/ops/test_gateway_liveness.py",
            "tests/llm/test_prompt_base_registration.py",
        ]
        t_proc = subprocess.run(
            test_cmd,
            cwd=str(dst / "backend"),
            capture_output=True,
            text=True,
            check=False,
        )
        # Clean any runtime test artifacts written under backend/data or caches during verification
        for extra in (dst / "backend" / "data").iterdir():
            if extra.name not in (".gitkeep", "prompt_library.json"):
                if extra.is_dir():
                    shutil.rmtree(extra)
                else:
                    extra.unlink()
        if t_proc.returncode != 0:
            raise AssertionError(
                f"Exported {edition} pytest verification failed:\n{t_proc.stdout}\n{t_proc.stderr}"
            )
        print(t_proc.stdout.strip().splitlines()[-1])

    ruff_candidate = Path(sys.executable).with_name("ruff")
    ruff_bin = str(ruff_candidate) if ruff_candidate.is_file() else shutil.which("ruff")
    if ruff_bin:
        r_proc = subprocess.run([ruff_bin, "check", "backend"], cwd=str(dst), capture_output=True, text=True, check=False)
        if r_proc.returncode != 0:
            raise AssertionError(f"Exported {edition} ruff verification failed:\n{r_proc.stdout}\n{r_proc.stderr}")
        print(f"EXPORT_RUFF_OK {edition}")

    # Clean verification-generated cache directories from exported tree
    for cache_name in (".pytest_cache", ".ruff_cache", "__pycache__"):
        for cache_dir in list(dst.rglob(cache_name)):
            if ".git" in cache_dir.parts or not cache_dir.is_dir():
                continue
            shutil.rmtree(cache_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export a clean single-venue AstraQuant repository.")
    parser.add_argument("--edition", required=True, choices=("gate", "binance"))
    parser.add_argument("--output", required=True, help="Output directory (preserves .git if present)")
    parser.add_argument("--owner", default="0xethanq")
    parser.add_argument("--repo-name", default="")
    parser.add_argument("--site", default="")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    repo_name = args.repo_name or f"astra-quant-{args.edition}"
    site_url = (args.site or DEFAULT_SITES[args.edition]).rstrip("/")
    repo_url = f"https://github.com/{args.owner}/{repo_name}"
    out_dir = Path(args.output)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir

    _clean_output_preserving_git(out_dir)
    _copy_clean_tree(ROOT, out_dir)
    if args.edition == "gate":
        _transform_gate_edition(out_dir, args.owner, repo_name, site_url)
    else:
        _transform_binance_edition(out_dir, args.owner, repo_name, site_url)
    print(f"Exported {args.edition} edition to {out_dir}")

    if args.verify:
        _verify_export(out_dir, args.edition, repo_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
