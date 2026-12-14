"""Bootstrap configuration and persisted trading overrides for AstraQuant."""
from dataclasses import dataclass
import os
from pathlib import Path
import threading

from .env_loader import parse_dotenv_file

ROOT = Path(__file__).resolve().parents[1]
_SETTINGS_LOCK = threading.RLock()
_DOTENV_MTIME_CACHE: dict[str, tuple[int, int]] = {}
_SECRETS_CACHE_SIG: tuple[str, int, int] | None = None
_SECRETS_CACHE_VALUES: dict[str, str] = {}


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def resolve_data_dir(root: Path = ROOT) -> Path:
    """Resolve the runtime data directory, honoring ``ASTRA_DATA_DIR`` when set."""
    override = (os.environ.get("ASTRA_DATA_DIR") or "").strip()
    return Path(override) if override else (root / "data")


def _cached_encrypted_secrets() -> dict[str, str]:
    global _SECRETS_CACHE_SIG, _SECRETS_CACHE_VALUES
    try:
        from astra_gateway import secrets as gw_secrets
        store_path = gw_secrets.STORE_FILE
        sig = _file_sig(store_path)
        key_sig = _file_sig(gw_secrets._effective_key_file())
        full_sig = (str(store_path), sig[0] if sig else -1, (sig[1] if sig else -1) ^ (key_sig[0] if key_sig else 0))
        if _SECRETS_CACHE_SIG == full_sig:
            return dict(_SECRETS_CACHE_VALUES)
        loaded = gw_secrets.load_secrets()
        _SECRETS_CACHE_SIG = full_sig
        _SECRETS_CACHE_VALUES = dict(loaded)
        return dict(loaded)
    except Exception:
        return {}


def load_encrypted_secrets() -> None:
    try:
        loaded = _cached_encrypted_secrets()
        for key, value in loaded.items():
            os.environ[key] = value
    except Exception:
        pass


def load_dotenv(path: Path, *, force: bool = False) -> None:
    if path.is_dir():
        raise IsADirectoryError(f"Expected a configuration file: {path}")
    if not path.exists():
        _DOTENV_MTIME_CACHE.pop(str(path), None)
        return
    sig = _file_sig(path)
    cache_key = str(path)
    if not force and sig is not None and _DOTENV_MTIME_CACHE.get(cache_key) == sig:
        return
    for key, value in parse_dotenv_file(path, include_empty=False).items():
        if key == "ASTRA_STANDALONE_GATEWAY" and os.getenv("ASTRA_CONTAINER_MANAGED_GATEWAY") == "1":
            continue
        os.environ[key] = value
    if sig is not None:
        _DOTENV_MTIME_CACHE[cache_key] = sig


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
    with _SETTINGS_LOCK:
        return _refresh_settings_unlocked()


def _refresh_settings_unlocked() -> Settings:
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
    secret_values = _cached_encrypted_secrets()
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
