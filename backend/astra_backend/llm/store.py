"""LLM 配置库统一门面（具体实现已按域拆分到 `credential_sync.py` / `config_loader.py` / `model_registry.py` / `provider_repo.py`）。"""
from __future__ import annotations

from astra_backend.llm.config_loader import (
    get_active_llm_runtime,
    init_llm_config,
    load_llm_config,
    resolve_model_runtime,
)
from astra_backend.llm.credential_sync import (
    _hydrate_llm_secrets,
    _llm_vault_paths,
    _safe_secret_slug,
    save_llm_config_encrypted,
)
from astra_backend.llm.model_registry import (
    activate_provider_model,
    delete_model,
    update_llm_settings,
    upsert_model,
)
from astra_backend.llm.provider_repo import (
    clear_provider_models,
    delete_provider,
    toggle_provider,
    upsert_provider,
)

__all__ = [
    "_hydrate_llm_secrets",
    "_llm_vault_paths",
    "_safe_secret_slug",
    "activate_provider_model",
    "clear_provider_models",
    "delete_model",
    "delete_provider",
    "get_active_llm_runtime",
    "init_llm_config",
    "load_llm_config",
    "resolve_model_runtime",
    "save_llm_config_encrypted",
    "toggle_provider",
    "update_llm_settings",
    "upsert_model",
    "upsert_provider",
]
