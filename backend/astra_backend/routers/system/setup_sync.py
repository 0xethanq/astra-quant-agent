"""Synchronize provider and risk configuration after setup."""
from __future__ import annotations

import logging
from typing import Any
from astra_backend.llm_manager import init_llm_providers, save_llm_config
from astra_backend.routers.system._shared import sys_attr
from astra_backend.schemas import SystemSetupRequest

_logger = logging.getLogger(__name__)


def _sync_llm_store_after_config_update(data: dict[str, Any]) -> None:
    try:
        cfg = sys_attr("init_llm_providers", init_llm_providers)()
        active_mid = cfg.get("active_model_id", "")
        active_model = next((m for m in cfg.get("models", []) if m.get("id") == active_mid), None)
        active_pid = (active_model or {}).get("provider_id")
        active_p = next((p for p in cfg.get("providers", []) if p.get("id") == active_pid), None) if active_pid else None
        dirty = False
        if active_p:
            if "llm_base_url" in data and data["llm_base_url"]:
                new_base = data["llm_base_url"].rstrip("/")
                old_base = str(active_p.get("base_url") or "").rstrip("/")
                active_p["base_url"] = new_base
                # 安全护栏：更改上游 URL 且未同时提交新密钥时，清空旧密钥防止凭据外泄至新主机
                if new_base != old_base and not (data.get("llm_api_key")):
                    active_p["api_key"] = ""
                dirty = True
            if "llm_api_key" in data and data["llm_api_key"]:
                active_p["api_key"] = data["llm_api_key"]
                dirty = True
        if "llm_model" in data and data["llm_model"]:
            cfg["active_model_id"] = data["llm_model"]
            dirty = True
        if "llm_reasoning_effort" in data and data["llm_reasoning_effort"]:
            cfg["active_reasoning_effort"] = data["llm_reasoning_effort"]
            dirty = True
        if dirty:
            if active_p:
                for mm in cfg.get("models", []):
                    if mm.get("provider_id") == active_p.get("id"):
                        mm["base_url"] = active_p.get("base_url", mm.get("base_url", ""))
                        mm["api_key"] = active_p.get("api_key", mm.get("api_key", ""))
            sys_attr("save_llm_config", save_llm_config)(cfg)
    except Exception as exc:
        _logger.warning("Failed to sync LLM config during admin config update: %s", exc)


def _apply_setup_risk_preset(risk_profile: str, env_updates: dict[str, str]) -> None:
    if risk_profile == "conservative":
        env_updates["ASTRA_MIN_LEVERAGE"] = "2.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "3.0"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.015"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "2"
    elif risk_profile == "aggressive":
        env_updates["ASTRA_MIN_LEVERAGE"] = "6.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "9.9"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.045"
        env_updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.40"
        env_updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.48"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "5"
        env_updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        env_updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"
    else:
        env_updates["ASTRA_MIN_LEVERAGE"] = "3.0"
        env_updates["ASTRA_MAX_LEVERAGE"] = "8.0"
        env_updates["ASTRA_RISK_PER_TRADE_RATIO"] = "0.035"
        env_updates["ASTRA_MAX_MARGIN_EQUITY_RATIO"] = "0.35"
        env_updates["ASTRA_SINGLE_ASSET_EQUITY_RATIO"] = "0.45"
        env_updates["ASTRA_MAX_CONCURRENT_POSITIONS"] = "4"
        env_updates["ASTRA_MIN_ENTRY_CONFIDENCE"] = "70.0"
        env_updates["ASTRA_MAX_SCALE_IN_COUNT"] = "2"
        env_updates["ASTRA_MIN_SCALE_IN_CONFIDENCE"] = "68.0"
        env_updates["ASTRA_STOP_COOLDOWN_MINUTES"] = "15"


def _sync_setup_wizard_llm(payload: SystemSetupRequest) -> None:
    try:
        cfg = sys_attr("init_llm_providers", init_llm_providers)()
        new_mid = payload.llm_model.strip()
        new_base = payload.llm_base_url.strip().rstrip("/") if payload.llm_base_url else ""
        new_key = payload.llm_api_key.strip() if payload.llm_api_key else ""
        new_effort = payload.llm_reasoning_effort.strip() if payload.llm_reasoning_effort else "high"

        providers = cfg.setdefault("providers", [])
        p_match = None
        if new_base:
            p_match = next((p for p in providers if (p.get("base_url") or "").rstrip("/") == new_base), None)
        if not p_match:
            p_match = next((p for p in providers if p.get("id") == "custom"), None)
        if not p_match:
            p_match = {
                "id": "custom",
                "name": "自定义",
                "type": "OpenAI 兼容",
                "group": "自定义",
                "enabled": True,
                "base_url": new_base,
                "api_key": new_key,
                "api_format": "openai_chat",
                "api_path": "/chat/completions",
                "models": [],
            }
            providers.append(p_match)
        else:
            p_match["enabled"] = True
            if new_base:
                p_match["base_url"] = new_base
            if new_key:
                p_match["api_key"] = new_key

        prov_id = p_match.get("id", "custom")
        models = cfg.setdefault("models", [])
        m_found = next((m for m in models if m.get("id") == new_mid), None)
        if m_found:
            if new_base:
                m_found["base_url"] = new_base
            if new_key:
                m_found["api_key"] = new_key
            m_found["provider_id"] = prov_id
            m_found["reasoning_effort"] = new_effort
        else:
            models.append({
                "id": new_mid,
                "name": new_mid,
                "provider_id": prov_id,
                "provider_name": p_match.get("name", "自定义"),
                "base_url": new_base or p_match.get("base_url", ""),
                "api_key": new_key or p_match.get("api_key", ""),
                "api_format": p_match.get("api_format", "openai_chat"),
                "reasoning_type": "auto",
                "reasoning_effort": new_effort,
                "capabilities": ["chat"],
                "description": "自定义模型",
            })

        cfg["active_model_id"] = new_mid
        cfg["active_provider_id"] = prov_id
        cfg["active_reasoning_effort"] = new_effort
        sys_attr("save_llm_config", save_llm_config)(cfg)
    except Exception as exc:
        _logger.warning("Failed to save LLM setup wizard settings: %s", exc)
