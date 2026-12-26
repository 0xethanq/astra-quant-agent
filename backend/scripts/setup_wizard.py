#!/usr/bin/env python3
"""AstraQuant 开箱部署引导向导（Setup Wizard）。

解决部署后手工配置 300+ 行 .env 繁重易错的痛点，提供 2 分钟极速交互式引导：
1. 交易所运行模式与 API Key（OKX 模拟盘/实盘）
2. AI 大脑服务商与模型（DeepSeek / OpenRouter / OpenAI / 硅基流动 / 自定义）
3. 风险偏好基线预设（稳健防守 / 均衡波段 / 进取猎手）
4. 超级管理员初始口令
"""
from __future__ import annotations

import getpass
import logging
import os

_logger = logging.getLogger(__name__)
import secrets
import shutil
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / "env.example"

from astra_backend.config import env_str

# ANSI Colors
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RED = "\033[31m"
DIM = "\033[2m"
RESET = "\033[0m"


def _setup_lang() -> str:
    """CLI wizard locale: explicit ASTRA_SETUP_LANG, then ASTRA_LOCALE, then LANG."""
    raw = (env_str("ASTRA_SETUP_LANG")
           or env_str("ASTRA_LOCALE")
           or "").strip().lower()
    return "zh" if raw.startswith("zh") else "en"


_SETUP_LANG = _setup_lang()


def _t(zh: str, en: str) -> str:
    return zh if _SETUP_LANG == "zh" else en


def print_banner() -> None:
    print(f"\n{CYAN}{BOLD}" + "=" * 72)
    print("   ★ AstraQuant Autonomous Quant OS · " + _t("开箱部署向导", "Setup Wizard"))
    print("   " + _t("多模型对抗质询 · 7层量化因子微积分 · 确定性物理风控",
                     "Multi-model adversarial review · 7-tier quant factors · deterministic physical risk control"))
    print("=" * 72 + f"{RESET}\n")
    print(_t(f"{DIM}欢迎使用 AstraQuant！本向导将引导你在 2 分钟内完成关键交易环境配置。{RESET}\n",
             f"{DIM}Welcome to AstraQuant. This wizard configures the essential trading environment in about 2 minutes.{RESET}\n"))


def generate_secure_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in pwd) and any(c.isupper() for c in pwd) and any(c.isdigit() for c in pwd):
            return pwd


def ensure_env_exists() -> None:
    if not ENV_FILE.exists():
        if ENV_EXAMPLE.exists():
            shutil.copy(ENV_EXAMPLE, ENV_FILE)
            try:
                os.chmod(ENV_FILE, 0o600)
            except OSError as exc:
                _logger.debug("Failed to chmod %s: %s", ENV_FILE, exc)
            print(f"{GREEN}" + _t("✓ 已从 env.example 自动创建基础 .env 文件", "✓ Created base .env from env.example") + f"{RESET}")
        else:
            ENV_FILE.touch(mode=0o600)


def update_env_keys(updates: dict[str, str]) -> None:
    ensure_env_exists()
    content = ENV_FILE.read_text(encoding="utf-8")
    lines = content.splitlines()
    new_lines = []
    seen = set()

    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            k = k.strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def print_help() -> None:
    usage = _t(
        """AstraQuant 开箱部署向导 (Setup Wizard)

用法:
  ./setup.sh [选项]
  或
  python3 scripts/setup_wizard.py [选项]

选项:
  -h, --help           显示此帮助信息并退出
  --non-interactive    使用安全默认配置直接初始化 .env（无需人工交互，适合容器/脚本部署）

说明:
  本向导引导配置 OKX 交易所模式 (模拟盘/实盘)、AI 大模型连接、
  风控基线与超级管理员初始口令，并写入安全的 .env 配置文件 (chmod 600)。
""",
        """AstraQuant Setup Wizard

Usage:
  ./setup.sh [options]
  or
  python3 scripts/setup_wizard.py [options]

Options:
  -h, --help           Show this help and exit
  --non-interactive    Initialize .env from safe defaults (no prompts; for containers/CI)

What it configures:
  OKX environment (demo/live), LLM connection, risk baseline, and the
  initial superadmin password, written to a permission-hardened .env (chmod 600).
""")
    print(f"{CYAN}{BOLD}{usage}{RESET}")


def run_wizard(non_interactive: bool = False) -> None:
    print_banner()
    ensure_env_exists()
    updates: dict[str, str] = {}

    from astra_backend.editions import get_edition
    edition = get_edition()
    venue_label = edition.display_name
    venue_prefix = edition.venue.upper()

    if non_interactive or not sys.stdin.isatty():
        print(f"{YELLOW}" + _t("检测到非交互式环境或 --non-interactive 标志，正在应用安全推荐基线...",
                               "Non-interactive environment or --non-interactive detected; applying safe defaults...") + f"{RESET}")
        updates[edition.env_var_name] = "demo"
        updates["LLM_BASE_URL"] = "https://api.deepseek.com/v1"
        updates["LLM_MODEL"] = "deepseek-chat"
        updates["LLM_REASONING_EFFORT"] = "high"
        updates["ASTRA_MIN_LEVERAGE"] = "3.0"
        updates["ASTRA_MAX_LEVERAGE"] = "8.0"
        updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.035"
        updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.35"
        updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.45"
        updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "4"
        updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "70.0"
        updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"
        configured_token = any(
            key.strip() == "ASTRA_ADMIN_TOKEN" and value.strip().strip('"').strip("'")
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines()
            for key, _, value in [line.partition("=")]
        )
        if not configured_token:
            updates["ASTRA_ADMIN_TOKEN"] = generate_secure_password(24)
        update_env_keys(updates)
        print(f"{GREEN}" + _t("✓ 已完成非交互式初始化，请在 .env 查看 ASTRA_ADMIN_TOKEN",
                               "✓ Non-interactive initialization complete. Read ASTRA_ADMIN_TOKEN from .env.") + f"{RESET}\n")
        return

    # -------------------------------------------------------------
    # 步骤 1: 交易所环境与凭证 (按当前版本自动适配 OKX / Gate / Binance)
    # -------------------------------------------------------------
    print(f"{BOLD}" + _t(f"[1/4] 交易所配置 ({venue_label})", f"[1/4] Exchange setup ({venue_label})") + f"{RESET}")
    print(_t("选择交易运行模式:", "Select trading environment:"))
    print(f"  {CYAN}1. " + _t("模拟盘 (Demo)", "Demo") + f"{RESET}")
    print(f"  {CYAN}2. " + _t("实盘 (Live Trading)", "Live Trading") + f"{RESET}")
    mode_choice = input(f"{BOLD}" + _t("请选择 [默认 1]: ", "Select [default 1]: ") + f"{RESET}").strip()
    is_live = mode_choice == "2"
    env_name = "live" if is_live else "demo"
    updates[edition.env_var_name] = env_name
    print("-> " + _t("已选定运行环境: ", "Selected environment: ") + f"{GREEN}" + (_t("实盘 (Live)", "Live") if is_live else _t("模拟盘 (Demo)", "Demo")) + f"{RESET}\n")

    prefix = f"{venue_prefix}_LIVE_" if is_live else f"{venue_prefix}_DEMO_"
    print(f"{DIM}" + _t(f"请输入 {venue_label} API 密钥（可回车跳过，稍后在 Web 界面配置）：",
                        f"Enter {venue_label} API credentials (press Enter to skip and configure later in the web UI):") + f"{RESET}")
    api_key = input("API Key: ").strip()
    secret_key = getpass.getpass("Secret Key: ").strip() if api_key else ""
    passphrase = getpass.getpass("Passphrase: ").strip() if (api_key and edition.requires_passphrase) else ""

    creds_complete = bool(api_key and secret_key and (passphrase or not edition.requires_passphrase))
    if creds_complete:
        updates[f"{prefix}API_KEY"] = api_key
        updates[f"{prefix}SECRET_KEY"] = secret_key
        if edition.requires_passphrase:
            updates[f"{prefix}PASSPHRASE"] = passphrase
        print(f"{GREEN}" + _t(f"✓ 已暂存 {venue_label} 凭证", f"✓ {venue_label} credentials staged") + f"{RESET}")
        test_venue = input(f"{DIM}" + _t(f"是否立即验证 {venue_label} 接口连通性？[y/N]: ", f"Test {venue_label} API connectivity now? [y/N]: ") + f"{RESET}").strip().lower()
        if test_venue in ("y", "yes"):
            print(f"{CYAN}" + _t(f"正在验证 {venue_label} 接口...", f"Testing {venue_label} API...") + f"{RESET}")
            try:
                from astra_backend.exchanges.diagnostics import diagnose_venue_connection
                diag = diagnose_venue_connection(
                    venue=edition.venue,
                    environment=env_name,
                    api_key=api_key,
                    secret_key=secret_key,
                    passphrase=passphrase,
                    timeout=8.0,
                )
                if diag.get("ok"):
                    print(f"{GREEN}" + _t(f"✓ {venue_label} 鉴权成功！(延迟 {diag.get('latency_ms', '--')}ms)", f"✓ {venue_label} authentication succeeded ({diag.get('latency_ms', '--')}ms)") + f"{RESET}\n")
                else:
                    raise RuntimeError(str(diag.get("error") or diag.get("detail") or "connection failed"))
            except Exception as exc:
                print(f"{YELLOW}" + _t(f"⚠ 探测提示: {exc}", f"⚠ Probe warning: {exc}") + f"{RESET}")
                print(f"{DIM}" + _t("  (凭证已保存，您仍可在启动后于控制台进一步配置 IP 白名单或排查网络)",
                                    "  (Credentials are saved; configure IP allowlists or network access later in the console)") + f"{RESET}\n")
        else:
            print("")
    else:
        print(f"{YELLOW}" + _t(f"⚠ 暂未填写完整 {venue_label} 凭证，部署后可在控制台 /admin/security 填入",
                               f"⚠ {venue_label} credentials incomplete; fill them later at /admin/security") + f"{RESET}\n")

    # -------------------------------------------------------------
    # 步骤 2: AI 推理大脑 (LLM)
    # -------------------------------------------------------------
    print(f"{BOLD}" + _t("[2/4] AI 推理主脑服务配置", "[2/4] AI reasoning brain (LLM)") + f"{RESET}")
    print(_t("选择大模型提供商预设:", "Select an LLM provider preset:"))
    print(f"  {CYAN}1. DeepSeek " + _t("官方", "official") + f"{RESET} (api.deepseek.com) {YELLOW}★ " + _t("推荐", "recommended") + f"{RESET}")
    print(f"  {CYAN}2. OpenRouter{RESET} (openrouter.ai)")
    print(f"  {CYAN}3. OpenAI " + _t("官方", "official") + f"{RESET} (api.openai.com)")
    print(f"  {CYAN}4. " + _t("硅基流动 SiliconFlow", "SiliconFlow") + f"{RESET} (api.siliconflow.cn)")
    print(f"  {CYAN}5. " + _t("自定义中继 / 自建大模型", "Custom relay / self-hosted LLM") + f"{RESET}")
    provider_choice = input(f"{BOLD}" + _t("请选择 [默认 1]: ", "Select [default 1]: ") + f"{RESET}").strip()

    base_url = "https://api.deepseek.com/v1"
    model = "deepseek-chat"
    effort = "high"

    if provider_choice == "2":
        base_url = "https://openrouter.ai/api/v1"
        model = "deepseek/deepseek-chat"
    elif provider_choice == "3":
        base_url = "https://api.openai.com/v1"
        model = "gpt-4o"
    elif provider_choice == "4":
        base_url = "https://api.siliconflow.cn/v1"
        model = "deepseek-ai/DeepSeek-V3"
    elif provider_choice == "5":
        custom_url = input(_t("请输入 Base URL (如 https://my-api.com/v1): ", "Base URL (e.g. https://my-api.com/v1): ")).strip()
        if custom_url:
            base_url = custom_url
        custom_model = input(_t("请输入模型名称 (如 deepseek-chat): ", "Model name (e.g. deepseek-chat): ")).strip()
        if custom_model:
            model = custom_model

    llm_key = getpass.getpass(_t(f"请输入 {model} 的 API Key: ", f"API key for {model}: ")).strip()
    updates["LLM_BASE_URL"] = base_url
    updates["LLM_MODEL"] = model
    updates["LLM_REASONING_EFFORT"] = effort
    if llm_key:
        updates["LLM_API_KEY"] = llm_key
        print(f"{GREEN}" + _t(f"✓ 已配置大模型: {model} @ {base_url}", f"✓ LLM configured: {model} @ {base_url}") + f"{RESET}")
        test_llm = input(f"{DIM}" + _t("是否测试大模型网络响应？[y/N]: ", "Test LLM connectivity? [y/N]: ") + f"{RESET}").strip().lower()
        if test_llm in ("y", "yes"):
            print(f"{CYAN}" + _t("正在测试大模型网络响应...", "Testing LLM connectivity...") + f"{RESET}")
            try:
                import urllib.request
                import time
                req_url = f"{base_url.rstrip('/')}/models"
                req = urllib.request.Request(req_url, headers={"Authorization": f"Bearer {llm_key}", "User-Agent": "AstraQuant-Setup/1.0"})
                t0 = time.time()
                with urllib.request.urlopen(req, timeout=5) as resp:
                    print(f"{GREEN}" + _t(f"✓ 大模型接口响应正常 (HTTP {resp.status}, 耗时: {time.time()-t0:.2f}s)",
                                          f"✓ LLM endpoint responded (HTTP {resp.status}, {time.time()-t0:.2f}s)") + f"{RESET}\n")
            except Exception as exc:
                print(f"{YELLOW}" + _t(f"⚠ 探测提示: 无法连通 /models 端点 ({exc})",
                                        f"⚠ Probe warning: /models endpoint unreachable ({exc})") + f"{RESET}")
                print(f"{DIM}" + _t("  (部分厂商可能未开放 /models 列表，密钥已成功保存)",
                                    "  (Some providers do not expose /models; the key is still saved)") + f"{RESET}\n")
        else:
            print("")
    else:
        print(f"{YELLOW}" + _t("⚠ 暂未填写 API Key，部署后可在后台 /admin/llm 填入",
                               "⚠ API key not provided; fill it later at /admin/llm") + f"{RESET}\n")

    # -------------------------------------------------------------
    # 步骤 3: 风险策略偏好预设
    # -------------------------------------------------------------
    print(f"{BOLD}" + _t("[3/4] 执行层风控与仓位基线", "[3/4] Execution-layer risk & position baseline") + f"{RESET}")
    print(_t("选择风控策略基线:", "Select a risk baseline:"))
    print(f"  {CYAN}1. " + _t("稳健防守", "Conservative") + f"{RESET} " + _t("(杠杆 2-3x, 单笔最大风险 1.5%, 适合大资金稳健收益)",
                                                                        "(leverage 2-3x, max risk/trade 1.5%, suited to large conservative accounts)") )
    print(f"  {CYAN}2. " + _t("均衡波段", "Balanced swing") + f"{RESET} " + _t("(杠杆 3-5x, 单笔最大风险 2.0%, 官方基准推荐)",
                                                                           "(leverage 3-5x, max risk/trade 2.0%, recommended baseline)") )
    print(f"  {CYAN}3. " + _t("进取猎手", "Aggressive") + f"{RESET} " + _t("(杠杆 5-7x, 单笔最大风险 3.0%, 适合高弹性波动)",
                                                                       "(leverage 5-7x, max risk/trade 3.0%, for high-volatility regimes)") )
    risk_choice = input(f"{BOLD}" + _t("请选择 [默认 2]: ", "Select [default 2]: ") + f"{RESET}").strip()

    if risk_choice == "1":
        updates["ASTRA_MIN_LEVERAGE"] = "2.0"
        updates["ASTRA_MAX_LEVERAGE"] = "3.0"
        updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.015"
        updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "2"
        updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "80.0"
        updates["ASTRA_MAX_SCALE_IN_COUNT"] = "0"
        print(f"{GREEN}" + _t("✓ 已应用「稳健防守」风控基线", "✓ Applied the Conservative risk baseline") + f"{RESET}\n")
    elif risk_choice == "3":
        updates["ASTRA_MIN_LEVERAGE"] = "6.0"
        updates["ASTRA_MAX_LEVERAGE"] = "9.9"
        updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.045"
        updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.40"
        updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.48"
        updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "5"
        updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "68.0"
        updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"
        print(f"{GREEN}" + _t("✓ 已应用「进取猎手」风控基线", "✓ Applied the Aggressive risk baseline") + f"{RESET}\n")
    else:
        updates["ASTRA_MIN_LEVERAGE"] = "3.0"
        updates["ASTRA_MAX_LEVERAGE"] = "8.0"
        updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.035"
        updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.35"
        updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.45"
        updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "4"
        updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "70.0"
        updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"
        print(f"{GREEN}" + _t("✓ 已应用「敏捷波段」高周转基准风控", "✓ Applied the Balanced swing baseline") + f"{RESET}\n")

    # -------------------------------------------------------------
    # 步骤 4: 管理员初始访问口令
    # -------------------------------------------------------------
    print(f"{BOLD}" + _t("[4/4] 管理员控制台安全口令", "[4/4] Admin console password") + f"{RESET}")
    while True:
        password = getpass.getpass(_t("输入自定义密码（留空则生成随机密码）: ", "Custom password (leave blank to generate one): ")).strip()
        if not password:
            password = generate_secure_password(24)
        if (12 <= len(password) <= 128 and any(c.isalpha() for c in password)
                and any(c.isdigit() for c in password)):
            updates["ASTRA_ADMIN_TOKEN"] = password
            break
        print(_t("密码必须为 12–128 字符，且包含字母和数字。",
                 "Password must be 12–128 characters and contain both letters and digits."))

    # 写入文件
    update_env_keys(updates)
    # 同步底层模型配置库 llm_models.json，杜绝环境变量与后台配置错位
    if "LLM_MODEL" in updates:
        try:
            import json
            cfg_file = ROOT / "data" / "llm_models.json"
            if cfg_file.exists():
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                new_mid = updates["LLM_MODEL"]
                new_base = updates.get("LLM_BASE_URL", "").rstrip("/")
                new_key = updates.get("LLM_API_KEY", "")
                cfg["active_model_id"] = new_mid
                cfg["active_provider_id"] = "custom"
                models = cfg.setdefault("models", [])
                m = next((item for item in models if item.get("id") == new_mid), None)
                if m:
                    if new_base:
                        m["base_url"] = new_base
                    if new_key:
                        m["api_key"] = new_key
                else:
                    models.append({
                        "id": new_mid,
                        "name": new_mid,
                        "provider_id": "custom",
                        "provider_name": "自定义",
                        "base_url": new_base,
                        "api_key": new_key,
                        "api_format": "openai_chat",
                        "reasoning_type": "auto",
                        "reasoning_effort": updates.get("LLM_REASONING_EFFORT", "high"),
                    })
                cfg_file.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            _logger.warning("Failed to seed llm_models.json during setup_wizard: %s", exc)

    print(f"\n{GREEN}{BOLD}" + "=" * 72)
    print("   " + _t("✓ 配置完成！.env 已经成功生成并加固权限 (600)",
                     "✓ Done. .env has been generated and hardened (600)"))
    print("=" * 72 + f"{RESET}\n")
    print(_t("控制台超级管理员用户: ", "Console superadmin user: ") + f"{BOLD}admin{RESET}")
    print(_t(f"{DIM}首次登录口令保存在 .env 的 ASTRA_ADMIN_TOKEN 中。{RESET}\n",
             f"{DIM}The first-login password is stored as ASTRA_ADMIN_TOKEN in .env.{RESET}\n"))
    print(_t("快速启动服务:", "Start the service:"))
    print(f"  {CYAN}./start.sh{RESET}  " + _t("或", "or") + f"  {CYAN}./deploy/docker-start.sh{RESET}\n")
    print(_t("访问链接:", "Open:"))
    print("  • " + _t("实盘交易大屏: ", "Trading dashboard: ") + f"{CYAN}http://localhost:8080/trading{RESET}")
    print("  • " + _t("管理控制中心: ", "Admin console: ") + f"{CYAN}http://localhost:8080/admin{RESET}")
    print("  • " + _t("系统参考文档: ", "Documentation: ") + f"{CYAN}http://localhost:8080/docs{RESET}\n")


if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print_help()
        sys.exit(0)
    non_interactive = "--non-interactive" in sys.argv
    try:
        run_wizard(non_interactive=non_interactive)
    except (KeyboardInterrupt, EOFError):
        print(f"\n{YELLOW}向导已取消或处于非交互式环境。若需非交互配置请使用 --non-interactive。{RESET}")
        sys.exit(0)
