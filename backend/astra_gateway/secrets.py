"""Local encrypted secret store with explicit migration only."""
from __future__ import annotations
import json
import logging
import os
from astra_backend.env_loader import env_value, pop_env, set_env
import shutil
import tempfile
import time
from pathlib import Path
from typing import Mapping
_logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)

from cryptography.fernet import Fernet, InvalidToken
from astra_backend.file_locks import file_lock

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(env_value("ASTRA_DATA_DIR", "").strip() or ROOT / "data")
KEY_FILE = DATA_DIR / ".astra_secret_key"
STORE_FILE = DATA_DIR / "astra_secrets.enc"
SECRET_KEYS = {
    "OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE",
    "OKX_LIVE_API_KEY", "OKX_LIVE_SECRET_KEY", "OKX_LIVE_PASSPHRASE",
    "OKX_DEMO_API_KEY", "OKX_DEMO_SECRET_KEY", "OKX_DEMO_PASSPHRASE", "LLM_API_KEY",
    "ASTRA_NOTIFICATION_WEBHOOK", "ASTRA_WECHAT_WEBHOOK",
    "ASTRA_DISCORD_WEBHOOK", "ASTRA_SLACK_WEBHOOK",
    "ASTRA_FEISHU_WEBHOOK", "ASTRA_FEISHU_SECRET",
    "ASTRA_DINGTALK_WEBHOOK", "ASTRA_DINGTALK_SECRET",
    "ASTRA_TELEGRAM_BOT_TOKEN", "ASTRA_QQ_CLIENT_SECRET",
    "ASTRA_ADMIN_TOKEN", "ASTRA_SETUP_TOKEN", "ASTRA_X_BEARER_TOKEN",
    # 已退役场所的历史凭证槽位：**保留**以免下次写入时把已存密文过筛丢弃
    # （`_decrypt_store` 按本表白名单过滤；删键会让旧凭证在下次 RMW 时永久消失，
    # 而收益为零）。这些场所已不再参与交易：既无消费方，也无可写入它们的入口。
    # ⚠️ 清理这些槽位属**运营动作**（用户执行），不要在重构里顺手删。
    "BINANCE_API_KEY", "BINANCE_SECRET_KEY",
    "BINANCE_LIVE_API_KEY", "BINANCE_LIVE_SECRET_KEY",
    "BINANCE_DEMO_API_KEY", "BINANCE_DEMO_SECRET_KEY",
    "BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_SECRET_KEY",
    "GATE_API_KEY", "GATE_SECRET_KEY",
    "GATE_LIVE_API_KEY", "GATE_LIVE_SECRET_KEY",
    "GATE_DEMO_API_KEY", "GATE_DEMO_SECRET_KEY",
    "GATE_TESTNET_API_KEY", "GATE_TESTNET_SECRET_KEY",
    "GATE_SANDBOX_API_KEY", "GATE_SANDBOX_SECRET_KEY",
}


def _is_allowed_secret_key(key: str) -> bool:
    return key in SECRET_KEYS or key.startswith(("LLM_PROVIDER_KEY_", "LLM_MODEL_KEY_"))


def _effective_key_file(key_file: Path | None = None) -> Path:
    if key_file is not None:
        return key_file
    override = env_value("ASTRA_SECRET_KEY_FILE", "").strip()
    return Path(override) if override else KEY_FILE


def _cleanup_orphan_temps(path: Path, *, max_age_seconds: float = 300.0) -> int:
    """Best-effort cleanup of stale mkstemp siblings (`.<name>-*`) left behind by killed writers."""
    if not path.parent.exists():
        return 0
    prefix = f".{path.name}-"
    now = time.time()
    removed = 0
    for entry in path.parent.iterdir():
        if not entry.name.startswith(prefix) or not entry.is_file():
            continue
        try:
            if (now - entry.stat().st_mtime) >= max_age_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError as exc:
            logger.debug("Skipped cleanup for temp secret file %s: %s", entry.name, exc)
    return removed


def _atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _fernet_at(key_file: Path, create: bool = False) -> Fernet | None:
    if not key_file.exists():
        if not create:
            return None
        _atomic_write(key_file, Fernet.generate_key())
    return Fernet(key_file.read_bytes().strip())


def _fernet(create: bool = False) -> Fernet | None:
    return _fernet_at(_effective_key_file(), create=create)


class SecretsStoreError(RuntimeError):
    """密文库存在但无法解密（密钥丢失或损坏）；写路径遇到即拒绝，避免以空库覆盖已有凭证。"""


_CORRUPT_REPORTED = False


def _report_corrupt(reason: str) -> None:
    global _CORRUPT_REPORTED
    if not _CORRUPT_REPORTED:
        _CORRUPT_REPORTED = True
        logger.critical(
            "[secrets] CRITICAL 加密凭证库不可解读（写入路径已熔断拒写）：%s；上一版密文备份可能在 %s.bak",
            reason,
            STORE_FILE,
        )


def _decrypt_store_at(store_file: Path, key_file: Path, strict: bool) -> dict[str, str]:
    if not store_file.exists():
        if (store_file == STORE_FILE and DATA_DIR.resolve() != (ROOT / "data").resolve()
                and (ROOT / "data" / "astra_secrets.enc").exists()):
            raise SecretsStoreError("Move the existing encrypted store and key to ASTRA_DATA_DIR before switching.")
        return {}
    if not key_file.exists():
        if strict:
            raise SecretsStoreError("store 存在但 key 文件缺失，拒绝以空库覆盖")
        _report_corrupt("store 存在但 key 文件缺失")
        return {}
    try:
        fernet = Fernet(key_file.read_bytes().strip())
        payload = json.loads(fernet.decrypt(store_file.read_bytes()).decode("utf-8"))
    except (InvalidToken, OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        if strict:
            raise SecretsStoreError(f"store/key 损坏无法解密: {exc}") from exc
        _report_corrupt(f"无法解密: {exc.__class__.__name__}")
        return {}
    return {key: str(value) for key, value in payload.items() if _is_allowed_secret_key(key) and value}


def _decrypt_store(strict: bool) -> dict[str, str]:
    """strict=False（读面）：损坏时告警并回退空 dict，保持既有 fail-soft 契约；
    strict=True（写面 RMW 基底）：损坏即抛 SecretsStoreError，绝不以空库为底覆盖。"""
    return _decrypt_store_at(STORE_FILE, _effective_key_file(), strict=strict)


def load_secrets_at(store_file: Path, key_file: Path) -> dict[str, str]:
    return _decrypt_store_at(store_file, key_file, strict=False)


def save_secrets_at(store_file: Path, key_file: Path, values: Mapping[str, str]) -> None:
    global _CORRUPT_REPORTED
    with file_lock(store_file):
        current = _decrypt_store_at(store_file, key_file, strict=True)
        current.update({key: value for key, value in values.items() if _is_allowed_secret_key(key) and value})
        fernet = _fernet_at(key_file, create=True)
        assert fernet is not None
        if store_file.exists():
            try:
                shutil.copy2(store_file, store_file.with_name(store_file.name + ".bak"))
                os.chmod(store_file.with_name(store_file.name + ".bak"), 0o600)
            except OSError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        ciphertext = fernet.encrypt(json.dumps(current, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        _atomic_write(store_file, ciphertext)
        _cleanup_orphan_temps(store_file)
        _CORRUPT_REPORTED = False


def load_secrets() -> dict[str, str]:
    return _decrypt_store(strict=False)


def _backup_store_file() -> None:
    if STORE_FILE.exists():
        try:
            shutil.copy2(STORE_FILE, STORE_FILE.with_name(STORE_FILE.name + ".bak"))
            os.chmod(STORE_FILE.with_name(STORE_FILE.name + ".bak"), 0o600)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)


def save_secrets(values: Mapping[str, str]) -> None:
    global _CORRUPT_REPORTED
    with file_lock(STORE_FILE):
        current = _decrypt_store(strict=True)  # 损坏 → 抛错拒写，现场保全
        current.update({key: value for key, value in values.items() if _is_allowed_secret_key(key) and value})
        fernet = _fernet(True)
        assert fernet is not None
        _backup_store_file()
        ciphertext = fernet.encrypt(json.dumps(current, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        _atomic_write(STORE_FILE, ciphertext)
        _cleanup_orphan_temps(STORE_FILE)
        _CORRUPT_REPORTED = False  # 写成功说明库恢复健康，重置告警位


def delete_secrets(keys: list[str] | tuple[str, ...] | set[str]) -> None:
    with file_lock(STORE_FILE):
        current = _decrypt_store(strict=True)  # 同上：损坏拒做 RMW
        for key in keys:
            current.pop(str(key), None)
        fernet = _fernet(True)
        assert fernet is not None
        _backup_store_file()
        ciphertext = fernet.encrypt(json.dumps(current, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        _atomic_write(STORE_FILE, ciphertext)
        for key in keys:
            pop_env(str(key))
        _cleanup_orphan_temps(STORE_FILE)


def inject_into_environment() -> int:
    secrets = load_secrets()
    for key, value in secrets.items():
        set_env(key, value)
    return len(secrets)


def status() -> dict[str, object]:
    secrets = load_secrets()
    key_file = _effective_key_file()
    return {
        "initialized": key_file.exists() and STORE_FILE.exists(),
        "count": len(secrets),
        "keys": sorted(secrets),
        "key_mode": oct(key_file.stat().st_mode & 0o777) if key_file.exists() else "",
        "store_mode": oct(STORE_FILE.stat().st_mode & 0o777) if STORE_FILE.exists() else "",
        "source_priority": "encrypted-store-over-env",
    }
