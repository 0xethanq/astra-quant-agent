"""Bootstrap configuration and persisted trading overrides for AstraQuant."""
from dataclasses import dataclass
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_encrypted_secrets() -> None:
    try:
        from astra_gateway.secrets import inject_into_environment
        inject_into_environment()
    except Exception:
        pass


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        # 空值 = 未配置。env.example 里大量占位键（`ASTRA_DATA_DIR=` 等）若被写入
        # os.environ，会**覆盖调用方显式传入的环境变量**（子进程沙箱就踩过：
        # 父进程传了 ASTRA_DATA_DIR，子进程 load_dotenv 又把它清空 ⇒ 回退生产路径）。
        if not value:
            continue
        os.environ[key.strip()] = value


load_dotenv(ROOT / ".env")
load_encrypted_secrets()


@dataclass
class Settings:
    root: Path = ROOT
    host: str = "0.0.0.0"
    port: int = 8080
    okx_base_url: str = "https://www.okx.com"
    okx_environment: str = "demo"
    okx_api_key: str = ""
    okx_secret_key: str = ""
    okx_passphrase: str = ""
    okx_live_configured: bool = False
    okx_demo_configured: bool = False
    okx_simulated: bool = True
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gemini-3.7-flash-high"
    llm_reasoning_effort: str = "high"
    llm_thinking_timeout: float = 120.0
    notification_webhook: str = ""
    setup_token: str = ""
    admin_token: str = ""
    manual_close_enabled: bool = False
    order_mode: str = "limit"
    trading_paused: bool = False
    #: 注册/返佣通道的**展示**用地址（后台「关于」页与开户引导渲染成可复制入口）。
    #: 可用同名环境变量覆盖，便于分发副本时替换成自己的通道。
    okx_invite_url: str = "https://www.mitxcqvwnhj.com/join/48039151"
    okx_invite_url_global: str = "https://www.okx.com/join/48039151"
    binance_invite_url: str = "https://www.bsmkweb.net/register?ref=1142479220"
    binance_invite_url_global: str = "https://accounts.binance.com/register?ref=1142479220"
    gate_invite_url: str = "https://www.gatewebsite.com/share/MCHDBKYF"
    gate_invite_url_global: str = "https://www.gate.com/share/MCHDBKYF"
    bitget_invite_url: str = "https://www.bitget.ninja/zh-CN/referral/register?clacCode=DY6CJDUY&from=%2Fzh-CN%2Factivity%2Freferral-all-program&source=events&utmSource=PremierInviter"
    bitget_invite_url_global: str = "https://www.bitget.com/referral/register?clacCode=DY6CJDUY&source=events&utmSource=PremierInviter"


def refresh_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    load_encrypted_secrets()
    from .trading_settings import CONTROL_KEYS, config_path, load_into_environment
    from scripts.risk_constants import RISK_ENV_KEYS

    load_into_environment(config_path(ROOT), (*RISK_ENV_KEYS, *CONTROL_KEYS))
    settings.host = os.getenv("DASHBOARD_HOST", "0.0.0.0")
    settings.port = int(os.getenv("DASHBOARD_PORT", "8080"))
    from scripts.okx_runtime import selected_environment
    selected = selected_environment()
    settings.okx_base_url = selected.base_url
    settings.okx_environment = selected.mode
    settings.okx_api_key = selected.api_key
    settings.okx_secret_key = selected.secret_key
    settings.okx_passphrase = selected.passphrase
    try:
        from astra_gateway.secrets import load_secrets
        secret_values = load_secrets()
    except Exception: secret_values = {}
    effective = {**os.environ, **secret_values}
    settings.okx_live_configured = bool(effective.get("OKX_LIVE_API_KEY") and effective.get("OKX_LIVE_SECRET_KEY") and effective.get("OKX_LIVE_PASSPHRASE"))
    settings.okx_demo_configured = bool(effective.get("OKX_DEMO_API_KEY") and effective.get("OKX_DEMO_SECRET_KEY") and effective.get("OKX_DEMO_PASSPHRASE"))
    settings.okx_simulated = selected.simulated
    settings.llm_base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
    settings.llm_api_key = os.getenv("LLM_API_KEY", "")
    settings.llm_model = os.getenv("LLM_MODEL", "gemini-3.7-flash-high")
    settings.llm_reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "high")
    settings.llm_thinking_timeout = float(os.getenv("LLM_THINKING_TIMEOUT", os.getenv("LLM_TIMEOUT_SECONDS", "120.0")))
    settings.notification_webhook = os.getenv("ASTRA_NOTIFICATION_WEBHOOK", "")
    settings.setup_token = os.getenv("ASTRA_SETUP_TOKEN", "")
    settings.admin_token = os.getenv("ASTRA_ADMIN_TOKEN", "")
    settings.manual_close_enabled = os.getenv("ASTRA_MANUAL_CLOSE_ENABLED", "0") == "1"
    settings.order_mode = os.getenv("ASTRA_ORDER_MODE", "limit").strip().lower() or "limit"
    settings.trading_paused = os.getenv("ASTRA_TRADING_PAUSED", "0").strip().lower() in ("1", "true", "yes", "on")
    settings.okx_invite_url = os.getenv("OKX_INVITE_URL", "https://www.mitxcqvwnhj.com/join/48039151")
    settings.okx_invite_url_global = os.getenv("OKX_INVITE_URL_GLOBAL", "https://www.okx.com/join/48039151")
    settings.binance_invite_url = os.getenv("BINANCE_INVITE_URL", "https://www.bsmkweb.net/register?ref=1142479220")
    settings.binance_invite_url_global = os.getenv("BINANCE_INVITE_URL_GLOBAL", "https://accounts.binance.com/register?ref=1142479220")
    settings.gate_invite_url = os.getenv("GATE_INVITE_URL", "https://www.gatewebsite.com/share/MCHDBKYF")
    settings.gate_invite_url_global = os.getenv("GATE_INVITE_URL_GLOBAL", "https://www.gate.com/share/MCHDBKYF")
    settings.bitget_invite_url = os.getenv(
        "BITGET_INVITE_URL",
        "https://www.bitget.ninja/zh-CN/referral/register?clacCode=DY6CJDUY&from=%2Fzh-CN%2Factivity%2Freferral-all-program&source=events&utmSource=PremierInviter",
    )
    settings.bitget_invite_url_global = os.getenv(
        "BITGET_INVITE_URL_GLOBAL",
        "https://www.bitget.com/referral/register?clacCode=DY6CJDUY&source=events&utmSource=PremierInviter",
    )
    return settings


settings = Settings()
refresh_settings()
