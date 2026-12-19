"""LLM config initialization, normalization, and runtime endpoint resolution."""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from astra_backend.llm.capabilities import (
    _detect_api_format,
    _detect_capabilities,
    _detect_reasoning_type,
)
from astra_backend.llm.credential_sync import _hydrate_llm_secrets, save_llm_config_encrypted
from astra_backend.llm.policy import (
    DEFAULT_PROVIDERS,
    DEFAULT_REQUEST_ATTEMPTS,
    MAX_FALLBACK_MODELS,
    MAX_REQUEST_ATTEMPTS,
    MIN_REQUEST_ATTEMPTS,
    STANDARD_REASONING_EFFORTS,
    SUPPORTED_API_FORMATS,
)
from astra_backend.llm.providers import _resolve_active_provider_id
from astra_backend.llm.store_normalize import (
    finalize_config_document,
    flatten_models_into_result,
    normalize_providers_into_result,
    resolve_brain_provider_attribution,
)
from astra_backend.llm.util import mask_secret

_logger = logging.getLogger(__name__)
_atomic_write_json = save_llm_config_encrypted


def init_llm_config(config_file: Path) -> Dict[str, Any]:
    """Load or initialize clean, user-centric model configuration with multi-provider support."""
    from ..config import load_llm_env, settings

    data: Dict[str, Any] = {}
    if config_file.exists():
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = _hydrate_llm_secrets(config_file, loaded)
        except Exception as exc:
            _logger.warning("Failed to load LLM config %s; reinitializing defaults: %s", config_file, exc)
            data = {}

    llm_env = load_llm_env()
    cur_url = getattr(settings, "llm_base_url", "") or str(llm_env["raw_base_url"])
    cur_key = getattr(settings, "llm_api_key", "") or str(llm_env["raw_api_key"])
    cur_model = getattr(settings, "llm_model", "") or str(llm_env["raw_model"])
    cur_effort = getattr(settings, "llm_reasoning_effort", "") or str(llm_env["reasoning_effort"])

    existing_providers = data.get("providers", [])
    merged_providers: List[Dict[str, Any]] = []

    seed_defaults = not data.get("defaults_seeded")
    default_by_id = {dp["id"]: dp for dp in DEFAULT_PROVIDERS}
    legacy_ids = {
        "siliconflow", "openrouter", "kelivoin", "tensdaq", "deepseek",
        "alhubmix", "suixiang", "dashscope", "zhipu", "grok", "volcengine",
    }

    for found in existing_providers:
        pid = found.get("id")
        if not pid:
            continue
        if seed_defaults and pid in legacy_ids and not found.get("api_key"):
            continue
        dp = default_by_id.get(pid)
        if dp:
            p_obj = copy.deepcopy(dp)
            p_obj.update(found)
            if "models" in found:
                p_obj["models"] = list(found.get("models", []))
            if pid == "openai":
                if not p_obj.get("api_key") and cur_key:
                    p_obj["api_key"] = cur_key
                if not p_obj.get("base_url"):
                    p_obj["base_url"] = cur_url
                if seed_defaults:
                    p_obj["enabled"] = True
            merged_providers.append(p_obj)
        else:
            merged_providers.append(found)

    if seed_defaults:
        have_ids = {p.get("id") for p in merged_providers}
        for dp in DEFAULT_PROVIDERS:
            if dp["id"] in have_ids:
                continue
            p_obj = copy.deepcopy(dp)
            if dp["id"] == "openai":
                if cur_key:
                    p_obj["api_key"] = cur_key
                if cur_url:
                    p_obj["base_url"] = cur_url
                p_obj["enabled"] = True
            merged_providers.append(p_obj)

    active_m_id = data.get("active_model_id") or cur_model or ""
    active_effort = data.get("active_reasoning_effort") or cur_effort or "high"
    cur_timeout = getattr(settings, "llm_thinking_timeout", 120.0) or float(llm_env["thinking_timeout"])
    raw_timeout = data.get("thinking_timeout")
    thinking_timeout = float(raw_timeout) if raw_timeout is not None else float(cur_timeout or 120.0)

    models_map: Dict[str, Dict[str, Any]] = {}
    for p in merged_providers:
        p_id = p.get("id", "")
        p_name = p.get("name", p_id)
        p_base = p.get("base_url", "")
        p_key = p.get("api_key", "")
        p_fmt = p.get("api_format", "openai_chat")
        for m in p.get("models", []):
            mid = m.get("id", "")
            if not mid:
                continue
            models_map[mid] = {
                "id": mid,
                "name": m.get("name", mid),
                "provider_id": p_id,
                "provider_name": p_name,
                "base_url": m.get("base_url") or p_base,
                "api_key": m.get("api_key") or p_key,
                "api_format": m.get("api_format") or p_fmt,
                "api_path": m.get("api_path") or p.get("api_path", ""),
                "reasoning_type": m.get("reasoning_type", _detect_reasoning_type(mid)),
                "reasoning_effort": m.get("reasoning_effort") or m.get("default_effort", "high"),
                "capabilities": m.get("capabilities", _detect_capabilities(mid)),
                "context_length": m.get("context_length"),
                "description": m.get("description", ""),
            }

    prov_by_id = {p.get("id"): p for p in merged_providers}
    for m in data.get("models", []):
        mid = m.get("id")
        if mid:
            if mid in models_map:
                fresh = models_map[mid]
                merged = dict(m)
                if fresh.get("api_key"):
                    merged["api_key"] = fresh["api_key"]
                if fresh.get("base_url"):
                    merged["base_url"] = fresh["base_url"]
                fresh.update(merged)
            else:
                entry = dict(m)
                prov = prov_by_id.get(entry.get("provider_id"))
                if prov:
                    if prov.get("api_key"):
                        entry["api_key"] = prov["api_key"]
                    if prov.get("base_url"):
                        entry["base_url"] = prov["base_url"]
                    if not entry.get("api_format"):
                        entry["api_format"] = prov.get("api_format", "openai_chat")
                models_map[mid] = entry

    flat_models = list(models_map.values())
    if not any(m["id"] == active_m_id for m in flat_models) and flat_models:
        active_m_id = flat_models[0]["id"]

    active_pid = resolve_brain_provider_attribution(
        _resolve_active_provider_id=_resolve_active_provider_id,
        active_m_id=active_m_id,
        data=data,
        flat_models=flat_models,
        merged_providers=merged_providers,
    )

    return finalize_config_document(
        DEFAULT_REQUEST_ATTEMPTS=DEFAULT_REQUEST_ATTEMPTS,
        List=List,
        MAX_FALLBACK_MODELS=MAX_FALLBACK_MODELS,
        MAX_REQUEST_ATTEMPTS=MAX_REQUEST_ATTEMPTS,
        MIN_REQUEST_ATTEMPTS=MIN_REQUEST_ATTEMPTS,
        _atomic_write_json=_atomic_write_json,
        active_effort=active_effort,
        active_m_id=active_m_id,
        active_pid=active_pid,
        config_file=config_file,
        data=data,
        flat_models=flat_models,
        merged_providers=merged_providers,
        os=os,
        thinking_timeout=thinking_timeout,
    )


def load_llm_config(config: Dict[str, Any], mask_keys: bool = True) -> Dict[str, Any]:
    """Return clean model configurations and configured providers matching modern client architecture."""
    providers_list = config.get("providers", [])
    active_mid = config.get("active_model_id", "")
    active_pid = _resolve_active_provider_id(config)
    active_effort = config.get("active_reasoning_effort", "high")

    res: Dict[str, Any] = {
        "version": config.get("version", "3.2"),
        "active_model_id": active_mid,
        "active_reasoning_effort": active_effort,
        "thinking_timeout": config.get("thinking_timeout", 120.0),
        "request_attempts": config.get("request_attempts", DEFAULT_REQUEST_ATTEMPTS),
        "fallback_model_ids": config.get("fallback_model_ids", []),
        "max_request_attempts": MAX_REQUEST_ATTEMPTS,
        "max_fallback_models": MAX_FALLBACK_MODELS,
        "standard_reasoning_efforts": STANDARD_REASONING_EFFORTS,
        "supported_api_formats": SUPPORTED_API_FORMATS,
        "providers": [],
        "models": [],
        "active_provider_id": active_pid or (config.get("active_provider_id") or ""),
    }

    normalize_providers_into_result(
        _detect_capabilities=_detect_capabilities,
        _detect_reasoning_type=_detect_reasoning_type,
        active_mid=active_mid,
        active_pid=active_pid,
        mask_keys=mask_keys,
        mask_secret=mask_secret,
        providers_list=providers_list,
        res=res,
    )

    flatten_models_into_result(
        _detect_capabilities=_detect_capabilities,
        active_mid=active_mid,
        config=config,
        mask_keys=mask_keys,
        mask_secret=mask_secret,
        providers_list=providers_list,
        res=res,
    )

    return res


def get_active_llm_runtime(config: Dict[str, Any]) -> Dict[str, Any]:
    """Retrieve active LLM credentials and configuration for runtime execution."""
    from ..config import load_llm_env, settings

    active_mid = config.get("active_model_id", "")
    active_effort = config.get("active_reasoning_effort", "high")

    target_model = next((m for m in config.get("models", []) if m["id"] == active_mid), None)

    base_url = target_model.get("base_url") if target_model else getattr(settings, "llm_base_url", "")
    api_key = target_model.get("api_key") if target_model else getattr(settings, "llm_api_key", "")
    provider_id = target_model.get("provider_id", "") if target_model else ""
    provider_name = target_model.get("provider_name", "") if target_model else "默认"
    prov_api_path = str((target_model or {}).get("api_path", "") or "")

    if target_model:
        t_base = target_model.get("base_url", "").rstrip("/")
        prov = next(
            (
                p for p in config.get("providers", [])
                if p.get("id") == provider_id or (t_base and p.get("base_url", "").rstrip("/") == t_base)
            ),
            None,
        )
        if prov:
            if not api_key:
                api_key = prov.get("api_key", "")
            if not base_url:
                base_url = prov.get("base_url", "")
            if not provider_name or provider_name == "自定义":
                provider_name = prov.get("name", provider_name)
            if not provider_id:
                provider_id = prov.get("id", "openai")
            if not prov_api_path:
                prov_api_path = str(prov.get("api_path", "") or "")

    llm_env = load_llm_env()
    base_url = (base_url or str(llm_env["raw_base_url"])).rstrip("/")
    if not base_url:
        raise RuntimeError(
            "LLM 出口未配置：请在 .env 设置 LLM_BASE_URL，或在后台「LLM Providers」中选择/新建供应商。"
            "出于数据流向透明要求，系统不再内置任何默认第三方中继网关。"
        )
    api_key = api_key or str(llm_env["raw_api_key"])

    model_name = active_mid or getattr(settings, "llm_model", "") or str(llm_env["raw_model"])
    api_format = target_model.get("api_format") if target_model else _detect_api_format(base_url, model_name)
    reasoning_type = target_model.get("reasoning_type", "auto") if target_model else _detect_reasoning_type(model_name)
    thinking_timeout = float(
        target_model.get("thinking_timeout")
        if target_model and target_model.get("thinking_timeout")
        else config.get("thinking_timeout")
        or llm_env["raw_thinking_timeout"]
        or getattr(settings, "llm_thinking_timeout", 120.0)
    )

    return {
        "model": model_name,
        "name": target_model.get("name", model_name) if target_model else model_name,
        "provider_name": provider_name or "默认",
        "provider_id": provider_id or "openai",
        "base_url": base_url,
        "api_key": api_key,
        "api_format": api_format,
        "api_path": prov_api_path,
        "reasoning_effort": active_effort,
        "reasoning_type": reasoning_type,
        "thinking_timeout": thinking_timeout,
        "request_attempts": config.get("request_attempts", DEFAULT_REQUEST_ATTEMPTS),
        "fallback_model_ids": config.get("fallback_model_ids", []),
    }


def resolve_model_runtime(config: Dict[str, Any], model_id: str) -> Optional[Dict[str, Any]]:
    """Resolve a configured model (e.g. a fallback) into a callable runtime spec."""
    target = next((m for m in config.get("models", []) if m.get("id") == model_id), None)
    if not target:
        return None
    base_url = (target.get("base_url") or "").rstrip("/")
    api_key = target.get("api_key") or ""
    if not api_key or not base_url:
        prov = next((p for p in config.get("providers", []) if p.get("id") == target.get("provider_id")), None)
        if prov:
            base_url = base_url or (prov.get("base_url") or "").rstrip("/")
            api_key = api_key or prov.get("api_key", "")
    if not base_url:
        return None
    mid = target.get("id", model_id)
    api_format = target.get("api_format") or _detect_api_format(base_url, mid)
    reasoning_type = target.get("reasoning_type") or _detect_reasoning_type(mid)
    effort = target.get("reasoning_effort") or target.get("default_effort") or "high"
    try:
        thinking_timeout = float(target.get("thinking_timeout") or config.get("thinking_timeout") or 120.0)
    except (TypeError, ValueError):
        thinking_timeout = float(config.get("thinking_timeout") or 120.0)
    return {
        "model": mid,
        "name": target.get("name", mid),
        "provider_id": target.get("provider_id", ""),
        "provider_name": target.get("provider_name", "自定义"),
        "base_url": base_url,
        "api_key": api_key,
        "api_format": api_format,
        "api_path": str(target.get("api_path", "") or ""),
        "reasoning_effort": effort if effort in STANDARD_REASONING_EFFORTS else "high",
        "reasoning_type": reasoning_type,
        "thinking_timeout": thinking_timeout,
    }
