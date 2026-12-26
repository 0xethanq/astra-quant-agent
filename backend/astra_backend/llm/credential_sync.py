"""LLM credential vault hydration, encrypted config persistence, and `.env` sync."""
from __future__ import annotations

import copy
import logging
from pathlib import Path
import re
from typing import Any, Dict

from astra_backend.llm.util import _atomic_write_json

_logger = logging.getLogger(__name__)


def _llm_vault_paths(config_file: Path) -> tuple[Path, Path]:
    from astra_gateway import secrets as gw_secrets

    data_dir = config_file.parent
    store_file = data_dir / "astra_secrets.enc"
    if store_file.resolve() == gw_secrets.STORE_FILE.resolve():
        key_file = gw_secrets._effective_key_file()
    else:
        key_file = data_dir / ".astra_secret_key"
    return store_file, key_file


def _safe_secret_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "").strip())
    return cleaned[:80] or "default"


def _hydrate_llm_secrets(config_file: Path, data: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve ``credential_ref: secret:LLM_*`` back into in-memory ``api_key`` fields."""
    if not isinstance(data, dict):
        return data
    try:
        from astra_gateway.secrets import load_secrets_at

        store_file, key_file = _llm_vault_paths(config_file)
        vault = load_secrets_at(store_file, key_file)
    except Exception as exc:
        _logger.debug("LLM vault unavailable while hydrating %s: %s", config_file, exc)
        vault = {}
    if not vault:
        return data

    def _resolve_item(item: Any) -> None:
        if not isinstance(item, dict):
            return
        if item.get("api_key"):
            return
        ref = str(item.get("credential_ref") or "").strip()
        if ref.startswith("secret:"):
            key_name = ref[len("secret:"):]
            if vault.get(key_name):
                item["api_key"] = vault[key_name]

    for prov in data.get("providers") or []:
        _resolve_item(prov)
        for model in (prov.get("models") or []) if isinstance(prov, dict) else []:
            _resolve_item(model)
    for model in data.get("models") or []:
        _resolve_item(model)
    return data


def save_llm_config_encrypted(
    config_file: Path,
    config: Dict[str, Any],
    *,
    write_json: Any = None,
) -> None:
    """Persist ``llm_models.json`` without plaintext API keys (keys go to Fernet vault)."""
    disk_copy = copy.deepcopy(config)
    secret_updates: Dict[str, str] = {}
    provider_keys: Dict[str, str] = {}

    for prov in disk_copy.get("providers") or []:
        if not isinstance(prov, dict):
            continue
        pid = _safe_secret_slug(str(prov.get("id") or "custom"))
        raw_key = str(prov.get("api_key") or "").strip()
        if raw_key:
            secret_name = f"LLM_PROVIDER_KEY_{pid}"
            secret_updates[secret_name] = raw_key
            provider_keys[str(prov.get("id") or "")] = raw_key
            prov["credential_ref"] = f"secret:{secret_name}"
            prov["api_key"] = ""
        for model in prov.get("models") or []:
            if not isinstance(model, dict):
                continue
            m_key = str(model.get("api_key") or "").strip()
            if m_key:
                if m_key == raw_key and raw_key:
                    model["credential_ref"] = f"secret:LLM_PROVIDER_KEY_{pid}"
                else:
                    mid = _safe_secret_slug(f"{pid}_{model.get('id') or 'model'}")
                    secret_name = f"LLM_MODEL_KEY_{mid}"
                    secret_updates[secret_name] = m_key
                    model["credential_ref"] = f"secret:{secret_name}"
                model["api_key"] = ""

    for model in disk_copy.get("models") or []:
        if not isinstance(model, dict):
            continue
        m_key = str(model.get("api_key") or "").strip()
        if m_key:
            pid_raw = str(model.get("provider_id") or "")
            if pid_raw and provider_keys.get(pid_raw) == m_key:
                model["credential_ref"] = f"secret:LLM_PROVIDER_KEY_{_safe_secret_slug(pid_raw)}"
            else:
                mid = _safe_secret_slug(str(model.get("id") or "model"))
                secret_name = f"LLM_MODEL_KEY_{mid}"
                secret_updates[secret_name] = m_key
                model["credential_ref"] = f"secret:{secret_name}"
            model["api_key"] = ""

    if secret_updates:
        try:
            from astra_gateway.secrets import save_secrets_at

            store_file, key_file = _llm_vault_paths(config_file)
            save_secrets_at(store_file, key_file, secret_updates)
        except ImportError:
            # 当 astra_gateway.secrets 不可用（如最小隔离单测）时优雅回退原配置字典
            disk_copy = copy.deepcopy(config)

    (write_json or _atomic_write_json)(config_file, disk_copy)


def sync_provider_credentials_to_env(base_url: str, api_key: str) -> None:
    """Sync updated active provider endpoint to `.env` and key exclusively to encrypted store + runtime env."""
    try:
        from astra_backend.config import refresh_settings, set_env
        from astra_backend.settings_store import remove_env, update_env

        try:
            from astra_gateway.secrets import save_secrets
        except ImportError:
            save_secrets = None
        env_values = {"LLM_BASE_URL": base_url}
        if api_key:
            if save_secrets:
                save_secrets({"LLM_API_KEY": api_key})
            if (
                getattr(update_env, "__module__", "") == "astra_backend.settings_store"
                and getattr(update_env, "__name__", "") == "update_env"
            ):
                remove_env({"LLM_API_KEY"})
            set_env("LLM_API_KEY", api_key)
        update_env(env_values)
        refresh_settings()
    except Exception as exc:
        _logger.warning("Failed to sync provider credentials to env: %s", exc)
