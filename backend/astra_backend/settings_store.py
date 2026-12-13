"""Persist trading settings and legacy bootstrap settings for the admin plane."""
from __future__ import annotations
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping
from .config import ROOT, refresh_settings
from .file_locks import file_lock
from .redact import mask as _redact_mask
from . import trading_settings

ENV_FILE = ROOT / ".env"
MANAGED_KEYS = {
    "ASTRA_EDITION",
    "ASTRA_TRADING_ENV",
    "ASTRA_GATE_ENV",
    "ASTRA_BINANCE_ENV",
    "OKX_BASE_URL",
    "ASTRA_OKX_ENV",
    "OKX_API_KEY",
    "OKX_SECRET_KEY",
    "OKX_PASSPHRASE",
    "OKX_LIVE_API_KEY", "OKX_LIVE_SECRET_KEY", "OKX_LIVE_PASSPHRASE",
    "OKX_DEMO_API_KEY", "OKX_DEMO_SECRET_KEY", "OKX_DEMO_PASSPHRASE",
    "OKX_IS_SIMULATED",
    # 同向合并敞口上限（USDT，用于入场闸门判定）
    "ASTRA_MAX_TOTAL_EXPOSURE_USDT",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_REASONING_EFFORT",
    "ASTRA_NOTIFICATION_WEBHOOK",
    "ASTRA_NOTIFY_WEBHOOK_ENABLED",
    "ASTRA_DISCORD_WEBHOOK",
    "ASTRA_NOTIFY_DISCORD_ENABLED",
    "ASTRA_SLACK_WEBHOOK",
    "ASTRA_NOTIFY_SLACK_ENABLED",
    "ASTRA_NOTIFY_WECHAT_ENABLED",
    "ASTRA_WECHAT_WEBHOOK",
    "ASTRA_NOTIFY_FEISHU_ENABLED",
    "ASTRA_FEISHU_WEBHOOK",
    "ASTRA_FEISHU_SECRET",
    "ASTRA_NOTIFY_DINGTALK_ENABLED",
    "ASTRA_DINGTALK_WEBHOOK",
    "ASTRA_DINGTALK_SECRET",
    "ASTRA_NOTIFY_TELEGRAM_ENABLED",
    "ASTRA_TELEGRAM_BOT_TOKEN",
    "ASTRA_TELEGRAM_CHAT_ID",
    "ASTRA_TELEGRAM_API_BASE",
    "ASTRA_NOTIFY_QQ_ENABLED",
    "ASTRA_QQ_APP_ID",
    "ASTRA_QQ_CLIENT_SECRET",
    "ASTRA_QQ_OPENID",
    "ASTRA_SETUP_TOKEN",
    "ASTRA_ADMIN_TOKEN",
    "ASTRA_MANUAL_CLOSE_ENABLED",
    "ASTRA_ORDER_MODE",
    "ASTRA_TRADING_PAUSED",
    "ASTRA_TIMEZONE",
    "ASTRA_LOCALE",
    "ASTRA_AI_LOCALE",
    "ASTRA_NEWS_REGIONAL_CN",
}

# 执行层风控参数（后台「风控管理页」写入，scripts/risk_constants.py 读取）
try:
    from scripts.risk_constants import RISK_ENV_KEYS as _RISK_ENV_KEYS
    MANAGED_KEYS.update(_RISK_ENV_KEYS)
except Exception:
    _RISK_ENV_KEYS = ()

_TRADING_KEYS = trading_settings.CONTROL_KEYS.union(_RISK_ENV_KEYS)


def trading_settings_path() -> Path:
    return trading_settings.config_path(ENV_FILE.parent, use_data_dir=ENV_FILE == ROOT / ".env")


def _read_dotenv_keys(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        resolved = path.resolve()
        if not resolved.is_file():
            return values
        for line in resolved.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val != "":
                values[key] = val
    except OSError:
        return {}
    return values


def _save_trading_settings(updates: Mapping[str, str | None]) -> None:
    # Only capture legacy keys that were explicitly configured in .env or os.environ;
    # never snapshot unmodified code DEFAULTS so future strategy releases are not shadowed.
    dotenv_vals = _read_dotenv_keys(ENV_FILE)
    initial: dict[str, str | None] = {}
    for key in (*_RISK_ENV_KEYS, *trading_settings.CONTROL_KEYS):
        raw = os.environ.get(key)
        if raw is None or raw == "":
            raw = dotenv_vals.get(key)
        if raw is not None and raw != "":
            initial[key] = str(raw)
    trading_settings.save(trading_settings_path(), updates, initial)


def mask(value: str, visible: int = 4) -> str:
    """凭证脱敏（转发到 astra_backend.redact.mask，保留导出供路由与测试直接导入）。"""
    return _redact_mask(value, visible)


def is_masked(value: str) -> bool:
    """识别 mask()/mask_url() 生成的脱敏字符串（含连续 8 个星号或纯星号串），防止掩码写回覆盖真实凭证。"""
    if not value:
        return False
    v = value.strip()
    return "*" * 8 in v or set(v) == {"*"}


def mask_url(url: str, visible_tail: int = 6) -> str:
    """Mask token/key inside webhook URLs like https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxx."""
    if not url:
        return ""
    if "?" in url:
        base, query = url.split("?", 1)
        if len(query) <= visible_tail:
            return f"{base}?{'*' * 8}"
        return f"{base}?key={'*' * 8}{query[-visible_tail:]}"
    if len(url) <= 12:
        return "*" * len(url)
    return f"{url[:12]}{'*' * 8}{url[-visible_tail:]}"


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class EnvValueError(ValueError):
    """非法的环境变量写入（值含换行/控制字符、键名非法）——路由层映射为 400。"""


def sanitize_env_value(key: str, value: Any) -> str:
    """.env 是"每行一个 KEY=VALUE"的格式，值里出现换行就等于
    追加新键（密钥页/通知页/LLM 页任一输入框都能伪造 `ASTRA_OKX_EXECUTION=1` 这类
    执行开闸键）。这里统一拒绝换行/NUL，并顺带拒绝控制字符与首尾空白污染。
    """
    text = "" if value is None else str(value)
    if any(ch in text for ch in ("\n", "\r", "\0")):
        raise EnvValueError(f"环境变量 {key} 的值不得包含换行或空字符（防止注入新配置键）")
    if any(ord(ch) < 32 for ch in text):
        raise EnvValueError(f"环境变量 {key} 的值包含控制字符，已拒绝写入")
    return text.strip()


def _safe_commit_file(temp_path: str, target: Path) -> None:
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, target)


def remove_env(keys: set[str] | list[str] | tuple[str, ...]) -> None:
    targets = {str(k) for k in keys}
    invalid = sorted(k for k in targets if not _ENV_KEY_RE.match(k))
    if invalid:
        raise EnvValueError(f"非法的环境变量键名: {', '.join(invalid)}")
    trading_keys = targets & _TRADING_KEYS
    if trading_keys:
        # Truly delete overrides from trading_settings.json (and strip matching legacy
        # lines from .env if present) so keys revert to following live code defaults.
        trading_settings.delete_keys(trading_settings_path(), trading_keys)
        # Still allow removing matching legacy lines from .env below if .env exists.
        if not ENV_FILE.exists():
            targets -= trading_keys
    if not targets:
        return
    env_file = ENV_FILE.resolve()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    # .env 是全站配置唯一写入口，此处读-改-写必须整体持锁。
    # 基于同一份旧文本回写，后写者静默覆盖先写者；而两者都会改写本进程 os.environ，
    # 于是接口双双返回「已保存」，磁盘却只剩一份。锁文件与被保护文件同目录（flock，
    # 进程崩溃自动释放）。锁只覆盖 RMW，不覆盖 os.environ 同步（后者无 I/O）。
    with file_lock(env_file):
        existing = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
        result = []
        for line in existing:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped and stripped.split("=", 1)[0].strip() in targets:
                continue
            result.append(line)
        fd, temp_path = tempfile.mkstemp(prefix=".astra-env-", dir=env_file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(result).rstrip() + "\n"); handle.flush(); os.fsync(handle.fileno())
            _safe_commit_file(temp_path, env_file)
        finally:
            if os.path.exists(temp_path): os.unlink(temp_path)
    for key in targets: os.environ.pop(key, None)


def update_env(values: Mapping[str, str | bool | None]) -> None:
    updates = {
        str(key): sanitize_env_value(str(key), value)
        for key, value in values.items()
        if key in MANAGED_KEYS and value is not None
    }
    trading_updates = {key: updates.pop(key) for key in tuple(updates) if key in _TRADING_KEYS}
    if trading_updates:
        _save_trading_settings(trading_updates)
    if not updates:
        refresh_settings()
        return
    env_file = ENV_FILE.resolve()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    # 同上，整个 RMW 持 file_lock；丢更新与「UI 显示已生效、
    # 磁盘未生效」的谎报都源于此处无锁。绝不能只锁写那一半（会退化成另一种丢更新）。
    with file_lock(env_file):
        existing: list[str] = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
        remaining = updates.copy()
        result: list[str] = []
        for line in existing:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                result.append(line)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key not in remaining:
                result.append(line)
                continue
            value = remaining.pop(key)
            result.append(f"{key}={value}")
        if remaining:
            if result and result[-1]:
                result.append("")
            result.extend(f"{key}={value}" for key, value in remaining.items())

        fd, temp_path = tempfile.mkstemp(prefix=".astra-env-", dir=env_file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(result) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            _safe_commit_file(temp_path, env_file)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
    os.environ.update(updates)
    refresh_settings()
