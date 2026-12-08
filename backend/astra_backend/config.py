"""Bootstrap configuration and persisted trading overrides for AstraQuant."""
from dataclasses import dataclass
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def resolve_data_dir(root: Path = ROOT) -> Path:
    """Resolve the runtime data directory, honoring ``ASTRA_DATA_DIR`` when set."""
    override = (os.environ.get("ASTRA_DATA_DIR") or "").strip()
    return Path(override) if override else (root / "data")


def load_encrypted_secrets() -> None:
    try:
        from astra_gateway.secrets import inject_into_environment
        inject_into_environment()
    except Exception:
        pass


def load_dotenv(path: Path) -> None:
    if path.is_dir():
        raise IsADirectoryError(f"Expected a configuration file: {path}")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key == "ASTRA_STANDALONE_GATEWAY" and os.getenv("ASTRA_CONTAINER_MANAGED_GATEWAY") == "1":
            continue
        value = value.strip().strip('"').strip("'")
        # 空值 = 未配置。env.example 里大量占位键（`ASTRA_DATA_DIR=` 等）若被写入
        # os.environ，会**覆盖调用方显式传入的环境变量**（子进程沙箱就踩过：
        # 父进程传了 ASTRA_DATA_DIR，子进程 load_dotenv 又把它清空 ⇒ 回退生产路径）。
        if not value:
            continue
        os.environ[key] = value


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
    edition: str = "okx"
    venue_environment: str = "demo"
    venue_simulated: bool = True
    venue_live_configured: bool = False
    venue_demo_configured: bool = False
    strict_promo_mode: bool = False
    exchange_http_proxy: str = ""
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
    from .editions import exchange_http_proxy, get_edition, strict_promo_mode

    edition_spec = get_edition()
    settings.edition = edition_spec.venue
    settings.strict_promo_mode = strict_promo_mode()
    settings.exchange_http_proxy = exchange_http_proxy()
    selected = selected_environment()
    settings.okx_base_url = selected.base_url
    settings.okx_environment = selected.mode
    settings.okx_api_key = selected.api_key
    settings.okx_secret_key = selected.secret_key
    settings.okx_passphrase = selected.passphrase
    settings.venue_environment = selected.mode
    try:
        from astra_gateway.secrets import load_secrets
        secret_values = load_secrets()
    except Exception: secret_values = {}
    effective = {**os.environ, **secret_values}
    vprefix = edition_spec.venue.upper()
    if edition_spec.venue == "okx":
        live_ok = bool(effective.get("OKX_LIVE_API_KEY") and effective.get("OKX_LIVE_SECRET_KEY") and effective.get("OKX_LIVE_PASSPHRASE"))
        demo_ok = bool(effective.get("OKX_DEMO_API_KEY") and effective.get("OKX_DEMO_SECRET_KEY") and effective.get("OKX_DEMO_PASSPHRASE"))
    else:
        live_ok = bool(effective.get(f"{vprefix}_LIVE_API_KEY") and effective.get(f"{vprefix}_LIVE_SECRET_KEY"))
        demo_ok = bool(
            (effective.get(f"{vprefix}_DEMO_API_KEY") and effective.get(f"{vprefix}_DEMO_SECRET_KEY"))
            or (edition_spec.venue == "gate" and effective.get("GATE_SANDBOX_API_KEY") and effective.get("GATE_SANDBOX_SECRET_KEY"))
            or (edition_spec.venue == "binance" and effective.get("BINANCE_TESTNET_API_KEY") and effective.get("BINANCE_TESTNET_SECRET_KEY"))
        )
    settings.okx_live_configured = live_ok
    settings.okx_demo_configured = demo_ok
    settings.okx_simulated = selected.simulated
    settings.venue_live_configured = live_ok
    settings.venue_demo_configured = demo_ok
    settings.venue_simulated = selected.simulated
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
