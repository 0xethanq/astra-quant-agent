"""LLM model activation, global resilience settings, and model CRUD operations."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from astra_backend.llm.capabilities import (
    _detect_api_format,
    _detect_capabilities,
    _detect_reasoning_type,
)
from astra_backend.llm.config_loader import get_active_llm_runtime
from astra_backend.llm.credential_sync import save_llm_config_encrypted
from astra_backend.llm.env_sync import build_env_values, resolve_effective_endpoint
from astra_backend.llm.policy import (
    DEFAULT_REQUEST_ATTEMPTS,
    MAX_FALLBACK_MODELS,
    MAX_REQUEST_ATTEMPTS,
    MIN_REQUEST_ATTEMPTS,
    STANDARD_REASONING_EFFORTS,
    SUPPORTED_API_FORMATS,
)
from astra_backend.llm.providers import _resolve_active_provider_id
from astra_backend.llm.store_upsert import (
    write_model_into_providers_local_list,
    write_model_into_top_level_list,
)

_logger = logging.getLogger(__name__)


def activate_provider_model(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
    model_id: str,
    reasoning_effort: Optional[str] = None,
    thinking_timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """One-click switch to activate a model. Updates config, .env, and encrypted store."""
    from ..config import load_llm_env, refresh_settings
    from ..settings_store import update_env

    try:
        from astra_gateway.secrets import save_secrets
    except ImportError:
        save_secrets = None

    from astra_backend.file_locks import file_lock
    from ..settings_store import remove_env

    with file_lock(config_file):
        config = reload_config()
        flat_model = next((m for m in config.get("models", []) if m["id"] == model_id), None)
        target_model: Optional[Dict[str, Any]] = None
        scoped_pid = str(provider_id or "").strip()
        scoped_prov: Optional[Dict[str, Any]] = None

        if scoped_pid and scoped_pid != "custom":
            scoped_prov = next((p for p in config.get("providers", []) if p.get("id") == scoped_pid), None)
            if scoped_prov is None:
                raise ValueError(f"供应商 {scoped_pid} 未找到，无法激活")
            nested = next((m for m in scoped_prov.get("models", []) if m.get("id") == model_id), None)
            if nested is None and not (flat_model and str(flat_model.get("provider_id") or "") == scoped_pid):
                raise ValueError(
                    f"供应商 {scoped_prov.get('name')} 名下没有模型 {model_id}；请先在该供应商下添加，再设为主脑。"
                )
            nested = nested or {}
            target_model = {
                "id": model_id,
                "name": nested.get("name") or (flat_model or {}).get("name") or model_id,
                "provider_id": scoped_prov.get("id"),
                "provider_name": scoped_prov.get("name", scoped_pid),
                "base_url": scoped_prov.get("base_url", "") or (flat_model or {}).get("base_url", ""),
                "api_key": scoped_prov.get("api_key", ""),
                "api_format": nested.get("api_format")
                or (flat_model or {}).get("api_format")
                or scoped_prov.get("api_format", "openai_chat"),
                "reasoning_type": nested.get("reasoning_type")
                or (flat_model or {}).get("reasoning_type")
                or _detect_reasoning_type(model_id),
                "reasoning_effort": nested.get("reasoning_effort")
                or nested.get("default_effort")
                or (flat_model or {}).get("reasoning_effort", "high"),
                "capabilities": nested.get("capabilities") or (flat_model or {}).get("capabilities", []),
                "context_length": nested.get("context_length") or (flat_model or {}).get("context_length"),
                "description": nested.get("description") or (flat_model or {}).get("description", ""),
            }
            if flat_model is not None:
                flat_model.update(target_model)
            else:
                config.setdefault("models", []).append(target_model)

        if target_model is None:
            target_model = flat_model
        if not target_model:
            for p in config.get("providers", []):
                m_found = next((m for m in p.get("models", []) if m.get("id") == model_id), None)
                if m_found:
                    target_model = {
                        "id": model_id,
                        "name": m_found.get("name", model_id),
                        "provider_id": p.get("id"),
                        "provider_name": p.get("name"),
                        "base_url": p.get("base_url"),
                        "api_key": p.get("api_key"),
                        "api_format": p.get("api_format", "openai_chat"),
                        "reasoning_type": m_found.get("reasoning_type", _detect_reasoning_type(model_id)),
                        "reasoning_effort": m_found.get("reasoning_effort", "high"),
                        "description": m_found.get("description", ""),
                    }
                    config.setdefault("models", []).append(target_model)
                    break

        if not target_model:
            _llm_env = load_llm_env()
            target_model = {
                "id": model_id,
                "name": model_id,
                "provider_name": "自定义",
                "base_url": str(_llm_env["base_url"]),
                "api_key": str(_llm_env["raw_api_key"]),
                "api_format": "openai_chat",
                "reasoning_type": _detect_reasoning_type(model_id),
                "reasoning_effort": "high",
                "description": "一键激活时自动收录",
            }
            config.setdefault("models", []).append(target_model)

        effort = reasoning_effort or target_model.get("reasoning_effort") or "high"
        if effort not in STANDARD_REASONING_EFFORTS:
            effort = "auto"

        config["active_model_id"] = model_id
        config["active_provider_id"] = str(target_model.get("provider_id") or "")
        config["active_reasoning_effort"] = effort
        if thinking_timeout is not None:
            timeout_val = max(5.0, min(float(thinking_timeout), 1800.0))
            config["thinking_timeout"] = timeout_val
        save_llm_config_encrypted(config_file, config)

        (base_url, api_key) = resolve_effective_endpoint(
            config=config,
            os=os,
            target_model=target_model,
        )

        env_values = build_env_values(
            api_key=api_key,
            base_url=base_url,
            effort=effort,
            model_id=model_id,
            save_secrets=save_secrets,
            thinking_timeout=thinking_timeout,
        )

        if api_key and save_secrets is not None:
            env_values.pop("LLM_API_KEY", None)
        update_env(env_values)
        if api_key:
            if (
                getattr(update_env, "__module__", "") == "astra_backend.settings_store"
                and getattr(update_env, "__name__", "") == "update_env"
            ):
                remove_env({"LLM_API_KEY"})
            from ..config import set_env
            set_env("LLM_API_KEY", api_key)
        refresh_settings()

    return {
        "success": True,
        "active_model_id": model_id,
        "active_model_name": target_model.get("name"),
        "active_reasoning_effort": effort,
        "thinking_timeout": config.get("thinking_timeout", 120.0),
        "base_url": base_url,
        "api_format": target_model.get("api_format", "openai_chat"),
        "provider_name": target_model.get("provider_name", "自定义"),
        "active_provider_id": target_model.get("provider_id", "openai"),
        "active_provider_name": target_model.get("provider_name", "自定义"),
    }


def update_llm_settings(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    active_model_id: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    thinking_timeout: Optional[float] = None,
    request_attempts: Optional[int] = None,
    fallback_model_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Update global LLM settings: model, reasoning effort, thinking timeout, retry attempts and fallback chain."""
    from astra_backend.file_locks import file_lock
    from ..config import refresh_settings
    from ..settings_store import update_env

    with file_lock(config_file):
        config = reload_config()
        env_values: Dict[str, Any] = {}

        if active_model_id:
            config["active_model_id"] = active_model_id
            env_values["LLM_MODEL"] = active_model_id
            config["active_provider_id"] = _resolve_active_provider_id(config)

        if reasoning_effort:
            config["active_reasoning_effort"] = reasoning_effort
            env_values["LLM_REASONING_EFFORT"] = reasoning_effort

        if thinking_timeout is not None:
            val = max(5.0, min(float(thinking_timeout), 1800.0))
            config["thinking_timeout"] = val
            env_values["LLM_THINKING_TIMEOUT"] = str(int(val) if val.is_integer() else val)

        if request_attempts is not None:
            try:
                att = int(request_attempts)
            except (TypeError, ValueError) as exc:
                raise ValueError("请求次数必须是整数") from exc
            if not (MIN_REQUEST_ATTEMPTS <= att <= MAX_REQUEST_ATTEMPTS):
                raise ValueError(f"请求次数需在 {MIN_REQUEST_ATTEMPTS}~{MAX_REQUEST_ATTEMPTS} 之间")
            config["request_attempts"] = att

        if fallback_model_ids is not None:
            known_ids = {m.get("id") for m in config.get("models", [])}
            new_active = config.get("active_model_id", "")
            cleaned: List[str] = []
            for fid in fallback_model_ids:
                fid = str(fid or "").strip()
                if not fid:
                    continue
                if fid == new_active:
                    continue
                if fid not in known_ids:
                    raise ValueError(f"回退模型不存在：{fid}（请先在模型列表中添加）")
                if fid not in cleaned:
                    cleaned.append(fid)
            if len(cleaned) > MAX_FALLBACK_MODELS:
                raise ValueError(f"回退模型最多 {MAX_FALLBACK_MODELS} 个，避免整轮推演超时")
            config["fallback_model_ids"] = cleaned

        save_llm_config_encrypted(config_file, config)
        if env_values:
            update_env(env_values)
            refresh_settings()

    return {
        "success": True,
        "active_model_id": config.get("active_model_id"),
        "active_reasoning_effort": config.get("active_reasoning_effort"),
        "thinking_timeout": config.get("thinking_timeout", 120.0),
        "request_attempts": config.get("request_attempts", DEFAULT_REQUEST_ATTEMPTS),
        "fallback_model_ids": config.get("fallback_model_ids", []),
    }


def upsert_model(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
    model_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Add or update a custom model definition."""
    mid = str(model_data.get("id", "")).strip()
    provider_id = str(provider_id or "").strip()
    payload_pid = str(model_data.get("provider_id", "") or "").strip()
    if (not provider_id or provider_id == "custom") and payload_pid and payload_pid != "custom":
        provider_id = payload_pid
    name = str(model_data.get("name", "")).strip() or mid
    base_url = str(model_data.get("base_url", "")).strip().rstrip("/")
    api_key = str(model_data.get("api_key", "")).strip()
    api_format = str(model_data.get("api_format", "openai_chat")).strip()
    provider_name = str(model_data.get("provider_name", "")).strip()
    reasoning_type = str(model_data.get("reasoning_type", "auto")).strip()
    default_effort = str(model_data.get("default_effort") or model_data.get("reasoning_effort", "high")).strip()
    desc = str(model_data.get("description", "")).strip()
    caps = model_data.get("capabilities") or _detect_capabilities(mid)
    ctx_len = model_data.get("context_length")

    if not mid:
        raise ValueError("模型 ID 不能为空")

    from astra_backend.file_locks import file_lock
    from astra_backend.net_security import validate_llm_url

    with file_lock(config_file):
        config = reload_config()

        prov = None
        if provider_id and provider_id != "custom":
            prov = next((p for p in config.get("providers", []) if p["id"] == provider_id), None)
        if not prov and provider_name:
            prov = next((p for p in config.get("providers", []) if p.get("name") == provider_name), None)

        if prov:
            if not base_url:
                base_url = prov.get("base_url", "")
            if not provider_name:
                provider_name = prov.get("name", "自定义")
            if not provider_id:
                provider_id = prov.get("id", "openai")

        if not base_url or not base_url.startswith(("http://", "https://")):
            active = get_active_llm_runtime(config)
            base_url = active.get("base_url", "https://api.openai.com/v1")
        validate_llm_url(base_url, resolve_dns=False)

        valid_formats = [f["id"] for f in SUPPORTED_API_FORMATS]
        if api_format not in valid_formats:
            api_format = _detect_api_format(base_url, mid)

        models = config.setdefault("models", [])
        existing = next((m for m in models if m["id"] == mid), None)

        write_model_into_top_level_list(
            api_format=api_format,
            api_key=api_key,
            base_url=base_url,
            caps=caps,
            ctx_len=ctx_len,
            default_effort=default_effort,
            desc=desc,
            existing=existing,
            mid=mid,
            models=models,
            name=name,
            provider_id=provider_id,
            provider_name=provider_name,
            reasoning_type=reasoning_type,
        )

        write_model_into_providers_local_list(
            caps=caps,
            ctx_len=ctx_len,
            default_effort=default_effort,
            desc=desc,
            mid=mid,
            name=name,
            prov=prov,
            reasoning_type=reasoning_type,
        )

        if mid == config.get("active_model_id") and default_effort:
            config["active_reasoning_effort"] = default_effort
            try:
                from ..settings_store import update_env

                update_env({"LLM_REASONING_EFFORT": default_effort})
            except Exception as exc:
                _logger.warning("Failed to persist LLM_REASONING_EFFORT to env: %s", exc)

        save_llm_config_encrypted(config_file, config)
    return {
        "model_id": mid,
        "name": name,
        "base_url": base_url,
        "api_format": api_format,
        "provider_id": provider_id or "openai",
    }


def delete_model(
    config_file: Path,
    reload_config: Callable[[], Dict[str, Any]],
    provider_id: str,
    model_id: str,
) -> bool:
    """Delete a custom model with scoped provider ownership protection."""
    from astra_backend.file_locks import file_lock

    with file_lock(config_file):
        config = reload_config()
        scoped = bool(provider_id) and provider_id != "custom"
        active_mid = config.get("active_model_id", "")

        if active_mid and model_id == active_mid:
            active_pid = _resolve_active_provider_id(config)
            if not scoped:
                raise ValueError(
                    "不能删除当前正在使用的模型；请先切换到其他模型后再删除。"
                    "若只想删某家供应商名下的副本，请进入该供应商的模型页操作。"
                )
            if active_pid:
                if active_pid == provider_id:
                    prov_name = next(
                        (p.get("name", provider_id) for p in config.get("providers", []) if p.get("id") == provider_id),
                        provider_id,
                    )
                    raise ValueError(
                        f"{model_id} 是供应商「{prov_name}」名下正在使用的主脑模型；"
                        "请先切换主脑或删除其他供应商名下的同名副本。"
                    )
            else:
                raise ValueError(
                    f"多个供应商名下挂有同名主脑模型 {model_id}，无法判定启用的是哪一家；"
                    "请先在该供应商的模型页点「设为主脑」明确归属，再执行删除。"
                )

        models = config.get("models", [])
        providers = config.get("providers", [])

        nested_removed = False
        if scoped:
            prov = next((p for p in providers if p.get("id") == provider_id), None)
            if prov is None:
                raise ValueError(f"供应商 {provider_id} 未找到")
            before = len(prov.get("models", []))
            prov["models"] = [m for m in prov.get("models", []) if m.get("id") != model_id]
            nested_removed = len(prov["models"]) < before
            filtered = [
                m
                for m in models
                if not (m.get("id") == model_id and str(m.get("provider_id") or "") == provider_id)
            ]
        else:
            for prov in providers:
                before = len(prov.get("models", []))
                prov["models"] = [m for m in prov.get("models", []) if m.get("id") != model_id]
                nested_removed = nested_removed or len(prov["models"]) < before
            filtered = [m for m in models if m["id"] != model_id]

        if len(filtered) == len(models) and not nested_removed:
            return False

        config["models"] = filtered
        save_llm_config_encrypted(config_file, config)
        return True
