"""Bootstrap configuration and persisted trading overrides for AstraQuant."""
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import threading

from .env_loader import parse_dotenv_file

ROOT = Path(__file__).resolve().parents[1]
_logger = logging.getLogger(__name__)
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


def resolve_data_dir(root: Path | str = ROOT) -> Path:
    """Resolve the runtime data directory, honoring ``ASTRA_DATA_DIR`` when set."""
    override = (os.environ.get("ASTRA_DATA_DIR") or "").strip()
    return Path(override) if override else (Path(root) / "data")


def env_str(key: str, default: str = "") -> str:
    """Read a stripped environment string dynamically at call time."""
    raw = os.environ.get(key)
    if raw is None:
        return default
    return str(raw)


def env_bool(key: str, default: bool = False) -> bool:
    """Read a boolean flag from environment dynamically at call time."""
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def env_int(key: str, default: int = 0) -> int:
    """Parse an integer environment variable dynamically with safe default fallback."""
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def env_float(key: str, default: float = 0.0) -> float:
    """Parse a floating-point environment variable dynamically with safe default fallback."""
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def env_path(key: str, default: Path | str) -> Path:
    """Resolve an optional path override from environment dynamically."""
    raw = (os.environ.get(key) or "").strip()
    return Path(raw) if raw else Path(default)


def resolve_db_path(env_key: str, default_name: str, *, root: Path | str = ROOT) -> Path:
    """Resolve a SQLite DB path honoring explicit env override then ``ASTRA_DATA_DIR``."""
    explicit = (os.environ.get(env_key) or "").strip()
    if explicit:
        return Path(explicit)
    return resolve_data_dir(root) / default_name


def resolve_order_mode(default: str = "limit") -> str:
    """Resolve the active execution order mode dynamically with settings fallback."""
    mode = (os.environ.get("ASTRA_ORDER_MODE") or getattr(settings, "order_mode", default) or default).strip().lower()
    return mode or default


def is_testing_env() -> bool:
    """Return True when running under ``ASTRA_TESTING=1``."""
    return (os.environ.get("ASTRA_TESTING") or "").strip() == "1"


def env_snapshot() -> dict[str, str]:
    """Return a shallow copy of current process environment variables."""
    return dict(os.environ)


def set_env(key: str, value: str) -> None:
    """Set a runtime environment variable override."""
    os.environ[key] = value


def pop_env(key: str) -> str | None:
    """Remove a runtime environment variable override if present."""
    return os.environ.pop(key, None)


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
    except Exception as exc:
        _logger.warning("Failed to load encrypted secrets into environ: %s", exc)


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


def load_trading_env() -> dict[str, object]:
    """Read trading runtime flags and risk overrides dynamically from environment."""
    return {
        "order_mode": (os.getenv("ASTRA_ORDER_MODE", "limit").strip().lower() or "limit"),
        "trading_paused": os.getenv("ASTRA_TRADING_PAUSED", "0").strip().lower() in ("1", "true", "yes", "on"),
        "manual_close_enabled": os.getenv("ASTRA_MANUAL_CLOSE_ENABLED", "0") == "1",
        "session_force": os.getenv("ASTRA_SESSION_FORCE", "") == "1",
        "event_wakeup_reason": os.getenv("ASTRA_EVENT_WAKEUP_REASON", "").strip(),
        "evolution_start_time": os.getenv("ASTRA_EVOLUTION_START_TIME", "").strip(),
        "scale_out_enabled": bool(int(os.getenv("ASTRA_SCALE_OUT_ENABLED", "1") or 1)),
        "scale_out_ratio": float(os.getenv("ASTRA_SCALE_OUT_RATIO", "0.5") or 0.5),
        "scale_out_trigger_atr": float(os.getenv("ASTRA_SCALE_OUT_TRIGGER_ATR", "1.2") or 1.2),
        "max_leverage": os.getenv("ASTRA_MAX_LEVERAGE", ""),
        "min_leverage": os.getenv("ASTRA_MIN_LEVERAGE", ""),
        "min_risk_reward": os.getenv("ASTRA_MIN_RISK_REWARD", ""),
        "max_risk_reward": os.getenv("ASTRA_MAX_RISK_REWARD", ""),
        "stop_loss_atr_mult": os.getenv("ASTRA_STOP_LOSS_ATR_MULT", ""),
        "max_take_profit_atr": os.getenv("ASTRA_MAX_TAKE_PROFIT_ATR", ""),
        "initial_capital": os.getenv("INITIAL_CAPITAL", "10000.0"),
        "decision_interval_minutes": int(float(os.getenv("ASTRA_AI_DECISION_INTERVAL_MINUTES", "0") or 0)),
    }


def load_llm_env() -> dict[str, object]:
    """Read LLM endpoint, credentials, and reasoning configuration dynamically."""
    return {
        "base_url": os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1",
        "raw_base_url": os.getenv("LLM_BASE_URL", ""),
        "api_key": os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or "",
        "raw_api_key": os.getenv("LLM_API_KEY", ""),
        "model": os.getenv("LLM_MODEL", "gemini-3.7-flash-high"),
        "raw_model": os.getenv("LLM_MODEL", ""),
        "reasoning_effort": os.getenv("LLM_REASONING_EFFORT", "high"),
        "thinking_timeout": float(os.getenv("LLM_THINKING_TIMEOUT", os.getenv("LLM_TIMEOUT_SECONDS", "120.0"))),
        "raw_thinking_timeout": os.getenv("LLM_THINKING_TIMEOUT") or os.getenv("LLM_TIMEOUT_SECONDS") or "",
    }


def load_gateway_env() -> dict[str, object]:
    """Read gateway, auth, metrics, and proxy configuration dynamically."""
    return {
        "host": os.getenv("DASHBOARD_HOST", "0.0.0.0"),
        "port": int(os.getenv("DASHBOARD_PORT", "8080")),
        "setup_token": os.getenv("ASTRA_SETUP_TOKEN", ""),
        "admin_token": os.getenv("ASTRA_ADMIN_TOKEN", ""),
        "metrics_token": os.getenv("ASTRA_METRICS_TOKEN", ""),
        "gateway_db": os.getenv("ASTRA_GATEWAY_DB", ""),
        "site_url": os.getenv("ASTRA_SITE_URL", "").strip(),
    }


def load_notify_env() -> dict[str, str]:
    """Read notification channel tokens and webhook targets dynamically."""
    return {
        "webhook": os.getenv("ASTRA_NOTIFICATION_WEBHOOK", ""),
        "wechat_webhook": os.getenv("ASTRA_WECHAT_WEBHOOK", ""),
        "qq_app_id": os.getenv("ASTRA_QQ_APP_ID", "").strip(),
        "qq_openid": os.getenv("ASTRA_QQ_OPENID", "").strip(),
        "telegram_bot_token": os.getenv("ASTRA_TELEGRAM_BOT_TOKEN", ""),
        "telegram_chat_id": os.getenv("ASTRA_TELEGRAM_CHAT_ID", ""),
        "x_bearer_token": os.getenv("ASTRA_X_BEARER_TOKEN", ""),
        "news_event_wakeup": os.getenv("ASTRA_NEWS_EVENT_WAKEUP", ""),
    }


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
