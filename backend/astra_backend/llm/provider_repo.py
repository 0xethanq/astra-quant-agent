"""LLM provider CRUD, toggle, model clearing, and cascading deletion."""
from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, Optional

from astra_backend.file_locks import file_lock
from astra_backend.llm.credential_sync import (
    save_llm_config_encrypted,
    sync_provider_credentials_to_env,
)
from astra_backend.llm.providers import _provider_holds_active_model
from astra_backend.net_security import validate_llm_url


def upsert_provider(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Add or update an LLM provider definition."""
    pid = str(provider_data.get("id", "")).strip().lower()
    name = str(provider_data.get("name", "")).strip() or pid
    p_type = str(provider_data.get("type", "")).strip() or name
    p_group = str(provider_data.get("group", "")).strip() or "其他"
    enabled = bool(provider_data.get("enabled", False)) if "enabled" in provider_data else None
    multi_key_enabled = bool(provider_data.get("multi_key_enabled", False))
    base_url = str(provider_data.get("base_url", "")).strip().rstrip("/")
    api_key = str(provider_data.get("api_key", "")).strip()
    api_format = str(provider_data.get("api_format", "openai_chat")).strip()
    api_path = str(provider_data.get("api_path", "/chat/completions")).strip()
    desc = str(provider_data.get("description", "")).strip()

    if not api_format:
        api_format = "claude_messages" if "claude" in pid or "anthropic" in base_url.lower() else "openai_chat"

    if api_path in ["/chat/completions", "/messages", "/responses", ""]:
        if api_format == "claude_messages":
            api_path = "/messages"
        elif api_format == "openai_responses":
            api_path = "/responses"
        else:
            api_path = "/chat/completions"

    response_api_enabled = api_format == "openai_responses"

    if not pid:
        pid = re.sub(r"[^a-zA-Z0-9_\-]", "", name.lower()) or f"prov-{int(time.time())}"

    if not base_url or not base_url.startswith(("http://", "https://")):
        raise ValueError("供应商 Base URL 必须以 http:// 或 https:// 开头")
    validate_llm_url(base_url, resolve_dns=False)

    with file_lock(config_file):
        config = reload_config()
        providers = config.setdefault("providers", [])
        existing = next((p for p in providers if p["id"] == pid), None)
        if existing:
            existing["name"] = name
            existing["type"] = p_type
            existing["group"] = p_group
            if enabled is not None:
                existing["enabled"] = enabled
            existing["multi_key_enabled"] = multi_key_enabled
            existing["response_api_enabled"] = response_api_enabled
            existing["base_url"] = base_url
            if api_key:
                existing["api_key"] = api_key
            existing["api_format"] = api_format
            existing["api_path"] = api_path
            existing["description"] = desc
        else:
            providers.append({
                "id": pid,
                "name": name,
                "type": p_type,
                "group": p_group,
                "enabled": enabled if enabled is not None else False,
                "multi_key_enabled": multi_key_enabled,
                "response_api_enabled": response_api_enabled,
                "base_url": base_url,
                "api_key": api_key,
                "api_format": api_format,
                "api_path": api_path,
                "description": desc,
                "models": [],
            })

        if existing:
            affected = [m for m in config.get("models", []) if m.get("provider_id") == pid]
            for mm in affected:
                mm["base_url"] = base_url
                if api_key:
                    mm["api_key"] = api_key
            active_mid = config.get("active_model_id", "")
            if affected and any(mm.get("id") == active_mid for mm in affected):
                sync_provider_credentials_to_env(base_url, api_key)

        save_llm_config_encrypted(config_file, config)
    return {"id": pid, "name": name, "base_url": base_url}


def toggle_provider(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
    enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Toggle a provider's enabled/disabled state."""
    with file_lock(config_file):
        config = reload_config()
        providers = config.get("providers", [])
        p = next((x for x in providers if x["id"] == provider_id), None)
        if not p:
            raise ValueError(f"供应商 {provider_id} 未找到")
        p["enabled"] = (not p.get("enabled", False)) if enabled is None else bool(enabled)
        save_llm_config_encrypted(config_file, config)
        return {"id": provider_id, "enabled": p["enabled"]}


def clear_provider_models(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
) -> bool:
    """Clear all models under a specific provider."""
    with file_lock(config_file):
        config = reload_config()
        providers = config.get("providers", [])
        p = next((x for x in providers if x["id"] == provider_id), None)
        if not p:
            return False
        active_mid = config.get("active_model_id", "")
        if _provider_holds_active_model(config, provider_id):
            raise ValueError(
                f"供应商 {provider_id} 名下挂着当前激活模型 {active_mid}；请先切换主脑模型再清空。"
            )
        p["models"] = []
        config["models"] = [m for m in config.get("models", []) if m.get("provider_id") != provider_id]
        save_llm_config_encrypted(config_file, config)
        return True


def delete_provider(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
) -> bool:
    """Delete a provider definition (cascades to its models)."""
    with file_lock(config_file):
        config = reload_config()
        providers = config.get("providers", [])
        target = next((p for p in providers if p.get("id") == provider_id), None)
        if not target:
            return False
        active_mid = config.get("active_model_id", "")
        if _provider_holds_active_model(config, provider_id):
            raise ValueError(
                f"供应商 {provider_id} 名下挂着当前激活模型 {active_mid}；请先切换主脑模型再删除。"
            )
        config["providers"] = [p for p in providers if p.get("id") != provider_id]
        config["models"] = [m for m in config.get("models", []) if m.get("provider_id") != provider_id]
        save_llm_config_encrypted(config_file, config)
        return True
