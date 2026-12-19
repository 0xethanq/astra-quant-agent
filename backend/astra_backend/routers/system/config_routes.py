"""Admin overview, runtime introspection, config updates, about, and setup wizard routes."""
from __future__ import annotations

import logging
import os
import platform
import time
from typing import Any

from fastapi import APIRouter, Header, Request

from astra_backend.account_baseline import load_account_baseline, update_initial_capital
from astra_backend.admin_auth import SESSION_SECONDS
from astra_backend.audit import recent as _default_recent_audit, record as _default_audit_record
from astra_backend.config import load_llm_env, load_trading_env, refresh_settings, set_env, settings
from astra_backend.dependencies import (
    DATA_DIR,
    ROOT,
    STARTED_AT,
    admin_auth as _default_admin_auth,
    app_attr as _default_app_attr,
    read_json as _default_read_json,
    require_admin_header as _default_require_admin_header,
    require_superadmin as _default_require_superadmin,
    resolve_backend_log_name,
    verify_bootstrap_access as _default_verify_bootstrap_access,
)
from astra_backend.editions import active_repo_url, get_edition, strict_promo_mode
from astra_backend.i18n import http_error, request_locale, resolve_locale, tr
from astra_backend.llm_manager import get_active_llm_runtime, init_llm_providers, save_llm_config
from astra_backend.notifications import _env as _default_notification_env
from astra_backend.routers.system._shared import sys_attr
from astra_backend.routers.system.health import (
    decision_summary as _default_decision_summary,
    file_health as _default_file_health,
    log_tail as _default_log_tail,
)
from astra_backend.routers.system.updates import _deployment_details, update_status as _default_update_status
from astra_backend.schemas import AdminConfigUpdate, SystemSetupRequest
from astra_backend.settings_store import update_env as _default_update_env
from astra_backend.version import APP_NAME, APP_REPO, __version__
from astra_gateway import __version__ as GATEWAY_VERSION
from astra_gateway.pidfile import process_running, read_pid
from astra_gateway.publisher import DB_PATH as GATEWAY_DB_PATH
from astra_gateway.scheduler import scheduler_snapshot
from astra_gateway.secrets import save_secrets as _default_save_secrets
from astra_gateway.store import GatewayStore

router = APIRouter(tags=["system"])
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
                active_p["base_url"] = data["llm_base_url"].rstrip("/")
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


def get_admin_configuration(locale: str | None = None) -> dict[str, str]:
    loc = resolve_locale(explicit=locale)
    baseline = sys_attr("load_account_baseline", load_account_baseline)()
    active_settings = sys_attr("settings", settings)
    try:
        llm_rt = sys_attr("get_active_llm_runtime", get_active_llm_runtime)()
        model_name = llm_rt.get("model") or active_settings.llm_model or tr("system.default_brain", locale=loc)
        effort = (llm_rt.get("reasoning_effort") or active_settings.llm_reasoning_effort or "HIGH").upper()
    except Exception as exc:
        _logger.debug("Active LLM runtime unavailable in admin config summary: %s", exc)
        model_name = active_settings.llm_model or tr("system.default_brain", locale=loc)
        effort = (active_settings.llm_reasoning_effort or "HIGH").upper()

    nenv = sys_attr("notification_env", _default_notification_env)() or {}
    has_notify = any(
        isinstance(val, str) and bool(val.strip())
        for val in (
            active_settings.notification_webhook,
            getattr(active_settings, "qq_bot_app_id", None),
            getattr(active_settings, "tg_bot_token", None),
            getattr(active_settings, "wechat_webhook", None),
            nenv.get("ASTRA_NOTIFICATION_WEBHOOK"),
            nenv.get("ASTRA_DISCORD_WEBHOOK"),
            nenv.get("ASTRA_SLACK_WEBHOOK"),
            nenv.get("ASTRA_WECHAT_WEBHOOK"),
            nenv.get("ASTRA_FEISHU_WEBHOOK"),
            nenv.get("ASTRA_DINGTALK_WEBHOOK"),
        )
    ) or (
        isinstance(nenv.get("ASTRA_TELEGRAM_BOT_TOKEN"), str)
        and bool(nenv.get("ASTRA_TELEGRAM_BOT_TOKEN", "").strip())
        and isinstance(nenv.get("ASTRA_TELEGRAM_CHAT_ID"), str)
        and bool(nenv.get("ASTRA_TELEGRAM_CHAT_ID", "").strip())
    ) or (
        isinstance(nenv.get("ASTRA_QQ_APP_ID"), str)
        and bool(nenv.get("ASTRA_QQ_APP_ID", "").strip())
        and isinstance(nenv.get("ASTRA_QQ_OPENID"), str)
        and bool(nenv.get("ASTRA_QQ_OPENID", "").strip())
    )

    pref_venue = "auto"
    try:
        from astra_backend.exchanges import routing_policy
        pref_venue = routing_policy.load_preferred_venue()
    except Exception as exc:
        _logger.debug("Preferred venue lookup skipped in system summary: %s", exc)

    edition = sys_attr("get_edition", get_edition)()
    venue_label = edition.display_name
    live_ok = bool(active_settings.okx_live_configured)
    demo_ok = bool(active_settings.okx_demo_configured)
    sim = bool(active_settings.okx_simulated)
    auth_ok = sys_attr("admin_auth", _default_admin_auth).has_users()
    if loc == "zh-CN":
        return {
            "交易场所与路由": f"{'模拟盘 DEMO' if sim else '实盘 LIVE'} · 选所模式: {pref_venue.upper()}",
            f"{venue_label} 当前环境": "模拟盘 DEMO" if sim else "实盘 LIVE",
            f"{venue_label} 实盘凭证": "已完整配置" if live_ok else "未配置",
            f"{venue_label} 模拟盘凭证": "已配置" if demo_ok else "未配置",
            "LLM 决策主脑": model_name,
            "LLM 思考强度": effort,
            "模型委员会": "加权共识机制 (ACTIVE)",
            "物理拦截管线": "5大物理拦截器 (FAIL-CLOSED)",
            "云端 OCO 覆盖": "100% 交易所云端挂载",
            "初始本金基准": f"{baseline.get('initial_capital', 4061.04):,.2f} USDT",
            "管理员系统": "账号密码 + 服务端会话" if auth_ok else "尚未初始化",
            "通知告警通道": "已配置多通道" if has_notify else "未配置",
            "应急平仓机制": "一次性 Token 复核已就绪" if active_settings.manual_close_enabled else "已禁用",
        }
    return {
        "Venue & Routing": f"{'DEMO (Simulated)' if sim else 'LIVE'} · Routing: {pref_venue.upper()}",
        f"{venue_label} Environment": "DEMO (Simulated)" if sim else "LIVE",
        f"{venue_label} Live Credentials": "Configured" if live_ok else "Not Configured",
        f"{venue_label} Demo Credentials": "Configured" if demo_ok else "Not Configured",
        "LLM Decision Brain": model_name,
        "LLM Reasoning Effort": effort,
        "Model Council": "Weighted Consensus (ACTIVE)",
        "Risk Pipeline": "5-Gate Fail-Closed Pipeline (ACTIVE)",
        "Cloud OCO Coverage": "100% Exchange Cloud OCO",
        "Baseline Capital": f"{baseline.get('initial_capital', 4061.04):,.2f} USDT",
        "Admin Auth": "Password + Server Session" if auth_ok else "Not Initialized",
        "Alert Notifications": "Configured" if has_notify else "Not Configured",
        "Emergency Close": "One-Time Token Ready" if active_settings.manual_close_enabled else "Disabled",
    }


def runtime_overview(locale: str | None = None) -> dict[str, Any]:
    fn_file_health = sys_attr("file_health", _default_file_health)
    fn_log_tail = sys_attr("log_tail", _default_log_tail)
    health_files = [
        fn_file_health("ai_brain_decisions.json", 15 * 60),
        fn_file_health("factor_library_snapshot.json", 60),
        fn_file_health("news_sentiment.json", 10 * 60),
        fn_file_health("trading_ledger.json", 15 * 60),
    ]
    all_fresh = all(h.get("fresh", False) for h in health_files)
    positions_payload = sys_attr("read_json", _default_read_json)("position_trackers.json", {})
    edition = sys_attr("get_edition", get_edition)()
    active_settings = sys_attr("settings", settings)
    venue_ready = (
        bool(active_settings.okx_api_key and active_settings.okx_secret_key and active_settings.okx_passphrase)
        if edition.requires_passphrase
        else bool(active_settings.okx_api_key and active_settings.okx_secret_key)
    )
    fn_cfg = sys_attr("get_admin_configuration", get_admin_configuration)
    config_payload = fn_cfg(locale) if locale is not None else fn_cfg()
    root_dir = sys_attr("ROOT", ROOT)
    return {
        "service": {"version": __version__, "pid": os.getpid(), "uptime_seconds": int(time.time() - STARTED_AT)},
        "credentials": {edition.venue: venue_ready, "llm": bool(active_settings.llm_api_key)},
        "configuration": config_payload,
        "data_health": {"overall": "LIVE" if all_fresh else "STALE", "files": health_files},
        "decisions": sys_attr("decision_summary", _default_decision_summary)(),
        "trackers": len(positions_payload) if isinstance(positions_payload, dict) else 0,
        "logs": {
            "trader": fn_log_tail("ai_factor_trader.log", 18, locale=locale),
            "backend": fn_log_tail(sys_attr("resolve_backend_log_name", resolve_backend_log_name)(root_dir / "logs"), 18, locale=locale),
            "scheduler": fn_log_tail("astra_scheduler.log", 18, locale=locale),
        },
        "audit": sys_attr("recent_audit", _default_recent_audit)(20),
    }


@router.get("/api/v1/admin/overview")
def admin_overview(
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    return sys_attr("runtime_overview", runtime_overview)(locale=loc)


@router.get("/api/v1/admin/runtime")
def admin_runtime(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    payload = sys_attr("runtime_overview", runtime_overview)(locale=loc)
    raw_decisions = sys_attr("read_json", _default_read_json)("ai_brain_decisions.json", {})
    if isinstance(raw_decisions, dict):
        full_list = []
        for k, v in raw_decisions.items():
            if isinstance(v, dict):
                full_list.append({
                    "instId": v.get("instId", k),
                    "action": v.get("decision", {}).get("action", v.get("action", "WAIT")),
                    "confidence": (v.get("decision", {}).get("confidence", v.get("confidence", 0.0)) or 0.0) / (100.0 if (v.get("decision", {}).get("confidence", 0) or 0) > 1 else 1.0),
                    "timestamp": v.get("time_str", str(v.get("timestamp", ""))),
                    "reason": v.get("decision", {}).get("summary_reason") or v.get("thought_process", {}).get("market_structure") or v.get("reason", ""),
                })
        payload["full_decisions"] = full_list
    elif isinstance(raw_decisions, list):
        payload["full_decisions"] = raw_decisions
    else:
        payload["full_decisions"] = []
    try:
        _rt = sys_attr("get_active_llm_runtime", get_active_llm_runtime)()
        payload["llm_runtime"] = {
            "model": _rt.get("model", ""),
            "provider_name": _rt.get("provider_name") or tr("system.default_provider", locale=loc),
            "reasoning_effort": _rt.get("reasoning_effort", "high"),
            "api_format": _rt.get("api_format", "openai_chat"),
        }
    except Exception as exc:
        _logger.debug("LLM runtime unavailable during /admin/runtime: %s", exc)
        payload["llm_runtime"] = {
            "model": "",
            "provider_name": tr("system.default_provider", locale=loc),
            "reasoning_effort": "high",
            "api_format": "openai_chat",
        }
    return payload


@router.get("/api/v1/admin/config")
def admin_config(
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token)
    baseline_fn = sys_attr("app_attr", _default_app_attr)(
        "load_account_baseline",
        sys_attr("load_account_baseline", load_account_baseline),
    )
    baseline = baseline_fn()
    edition = sys_attr("get_edition", get_edition)()
    t_env = load_trading_env()
    active_settings = sys_attr("settings", settings)
    return {
        "authentication_mode": "account-password",
        "edition": edition.venue,
        "configuration": sys_attr("get_admin_configuration", get_admin_configuration)(loc),
        "editable": {
            "edition": edition.venue,
            "venue_environment": active_settings.okx_environment,
            "venue_live_configured": active_settings.okx_live_configured,
            "venue_demo_configured": active_settings.okx_demo_configured,
            "venue_simulated": active_settings.okx_simulated,
            "okx_environment": active_settings.okx_environment,
            "okx_live_configured": active_settings.okx_live_configured,
            "okx_demo_configured": active_settings.okx_demo_configured,
            "okx_simulated": active_settings.okx_simulated,
            "llm_base_url": active_settings.llm_base_url,
            "llm_model": active_settings.llm_model,
            "llm_reasoning_effort": active_settings.llm_reasoning_effort,
            "notification_webhook": active_settings.notification_webhook,
            "manual_close_enabled": active_settings.manual_close_enabled,
            "order_mode": active_settings.order_mode,
            "scale_out_enabled": bool(t_env["scale_out_enabled"]),
            "scale_out_ratio": float(t_env["scale_out_ratio"]),
            "scale_out_trigger_atr": float(t_env["scale_out_trigger_atr"]),
            "initial_capital": baseline.get("initial_capital", 4061.04),
            "initial_capital_reset_time": baseline.get("reset_time", ""),
        },
    }


@router.put("/api/v1/admin/config")
def update_admin_config(
    payload: AdminConfigUpdate,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    data = payload.model_dump(exclude_none=True)
    edition = sys_attr("get_edition", get_edition)()
    sensitive = any(
        key.startswith("okx_") or key.startswith("venue_") or key in ("manual_close_enabled",)
        for key in data
    )
    if sensitive:
        sys_attr("require_superadmin", _default_require_superadmin)(x_astra_session)
    else:
        sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    if "llm_base_url" in data and data["llm_base_url"] and not data["llm_base_url"].startswith(("https://", "http://")):
        raise http_error(400, "system.invalid_llm_url", locale=loc)
    if "notification_webhook" in data and data["notification_webhook"] and not data["notification_webhook"].startswith(("https://", "http://")):
        raise http_error(400, "system.invalid_webhook_url", locale=loc)
    active_settings = sys_attr("settings", settings)
    selected_mode = (
        data.get("venue_environment")
        or data.get("okx_environment")
        or ("demo" if data.get("okx_simulated") else "live" if "okx_simulated" in data else None)
    )
    if selected_mode and selected_mode != active_settings.okx_environment:
        from astra_backend.file_locks import NonBlockingFileLock
        lock_guard = NonBlockingFileLock(sys_attr("DATA_DIR", DATA_DIR) / ".ai_factor_trader.lock")
        if not lock_guard.try_acquire():
            raise http_error(409, "system.trading_cycle_busy", locale=loc, venue=edition.display_name)
        lock_guard.release()
    vprefix = edition.venue.upper()
    secret_values: dict[str, Any] = {
        f"{vprefix}_LIVE_API_KEY": data.get("venue_live_api_key") or data.get("okx_live_api_key"),
        f"{vprefix}_LIVE_SECRET_KEY": data.get("venue_live_secret_key") or data.get("okx_live_secret_key"),
        f"{vprefix}_DEMO_API_KEY": data.get("venue_demo_api_key") or data.get("okx_demo_api_key"),
        f"{vprefix}_DEMO_SECRET_KEY": data.get("venue_demo_secret_key") or data.get("okx_demo_secret_key"),
        f"{vprefix}_API_KEY": data.get("okx_api_key"),
        f"{vprefix}_SECRET_KEY": data.get("okx_secret_key"),
        "LLM_API_KEY": data.get("llm_api_key"),
    }
    if edition.requires_passphrase:
        secret_values[f"{vprefix}_LIVE_PASSPHRASE"] = data.get("venue_live_passphrase") or data.get("okx_live_passphrase")
        secret_values[f"{vprefix}_DEMO_PASSPHRASE"] = data.get("venue_demo_passphrase") or data.get("okx_demo_passphrase")
        secret_values[f"{vprefix}_PASSPHRASE"] = data.get("okx_passphrase")
    sys_attr("save_secrets", _default_save_secrets)({key: value for key, value in secret_values.items() if value})
    env_values: dict[str, Any] = {
        edition.env_var_name: selected_mode,
        "LLM_BASE_URL": data.get("llm_base_url"),
        "LLM_MODEL": data.get("llm_model"),
        "LLM_REASONING_EFFORT": data.get("llm_reasoning_effort"),
        "ASTRA_NOTIFICATION_WEBHOOK": data.get("notification_webhook"),
        "ASTRA_MANUAL_CLOSE_ENABLED": "1" if data.get("manual_close_enabled") else "0" if "manual_close_enabled" in data else None,
        "ASTRA_ORDER_MODE": data.get("order_mode"),
        "ASTRA_SCALE_OUT_ENABLED": "1" if data.get("scale_out_enabled") else "0" if "scale_out_enabled" in data else None,
        "ASTRA_SCALE_OUT_RATIO": str(data["scale_out_ratio"]) if data.get("scale_out_ratio") is not None else None,
        "ASTRA_SCALE_OUT_TRIGGER_ATR": str(data["scale_out_trigger_atr"]) if data.get("scale_out_trigger_atr") is not None else None,
    }
    if edition.venue == "okx":
        env_values["OKX_IS_SIMULATED"] = "1" if selected_mode == "demo" else "0" if selected_mode else None
    sys_attr("update_env", _default_update_env)(env_values)
    if data.get("order_mode"):
        set_env("ASTRA_ORDER_MODE", data["order_mode"])
        active_settings.order_mode = data["order_mode"]
    sys_attr("refresh_settings", refresh_settings)()
    if any(k.startswith("llm_") for k in data):
        _sync_llm_store_after_config_update(data)
    return admin_config(x_astra_admin_token, accept_language=accept_language)


@router.get("/api/v1/admin/about")
def admin_about(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    sys_attr("refresh_settings", refresh_settings)()
    pid = sys_attr("read_pid", read_pid)()
    gw_running = sys_attr("process_running", process_running)(pid)
    store = sys_attr("GatewayStore", GatewayStore)(sys_attr("GATEWAY_DB_PATH", GATEWAY_DB_PATH))
    gw_status = {
        "version": GATEWAY_VERSION,
        "running": gw_running,
        "pid": pid or None,
        "stats": store.stats(),
        "event_health": store.event_health(),
        "scheduler": sys_attr("scheduler_snapshot", scheduler_snapshot)(store),
    }
    fn_status = sys_attr("app_attr", _default_app_attr)(
        "update_status",
        sys_attr("update_status", _default_update_status),
    )
    update = sys_attr("_deployment_details", _deployment_details)(fn_status())
    current_v = update.get("current_version", __version__)
    edition = sys_attr("get_edition", get_edition)()
    active_settings = sys_attr("settings", settings)
    channel_attr = f"{edition.venue}_invite_url"
    channels_map = (
        {}
        if sys_attr("strict_promo_mode", strict_promo_mode)()
        else {edition.venue: {"name": edition.display_name, "invite_url": getattr(active_settings, channel_attr, "")}}
    )
    return {
        "product": {"name": APP_NAME, "version": current_v, "control_plane": "ASTRA Gateway Runtime", "gateway_version": GATEWAY_VERSION, "edition": edition.venue},
        "runtime": {"python": platform.python_version(), "platform": platform.platform(), "backend_pid": os.getpid(), "gateway": gw_status},
        "components": [
            {"name": "FastAPI Control Plane", "version": current_v},
            {"name": "Gateway Event Runtime", "version": GATEWAY_VERSION},
            {"name": "SQLite", "version": __import__("sqlite3").sqlite_version},
        ],
        "repository": {"url": APP_REPO if edition.venue == "okx" else active_repo_url(), "branch": update.get("branch", ""), "commit": update.get("local", "")},
        "update": update,
        "channels": channels_map,
        "security": {"authentication": "PBKDF2-SHA256 + server-side sessions", "session_hours": SESSION_SECONDS // 3600, "plugin_policy": "builtin-only", "prompt_transport": "python-direct"},
    }


@router.post("/api/v1/system/setup/apply")
def system_setup_apply(
    payload: SystemSetupRequest,
    request: Request = None,  # type: ignore[assignment]
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_setup_token: str | None = Header(default=None, alias="X-Astra-Setup-Token"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    """极速部署开箱向导配置应用：已有管理员时要求超级管理员鉴权；首次启动仅限本机回环或有效 ASTRA_SETUP_TOKEN。"""
    auth_store = sys_attr("admin_auth", _default_admin_auth)
    if auth_store.has_users():
        sys_attr("require_superadmin", _default_require_superadmin)(x_astra_session)
    else:
        sys_attr("verify_bootstrap_access", _default_verify_bootstrap_access)(request, x_astra_setup_token)

    edition = sys_attr("get_edition", get_edition)()
    env_updates: dict[str, str] = {}
    raw_env = (payload.venue_env or payload.okx_env or "demo").strip().lower()
    env_mode = raw_env if raw_env in edition.env_modes else "demo"
    env_updates[edition.env_var_name] = env_mode

    tier = "LIVE" if env_mode == "live" else ("TESTNET" if env_mode == "testnet" else "DEMO")
    prefix = f"{edition.venue.upper()}_{tier}_"
    ak = (payload.venue_api_key if payload.venue_api_key is not None else payload.okx_api_key).strip()
    sk = (payload.venue_secret_key if payload.venue_secret_key is not None else payload.okx_secret_key).strip()
    pp = (payload.venue_passphrase if payload.venue_passphrase is not None else payload.okx_passphrase).strip()
    secret_updates: dict[str, str] = {}
    if ak:
        secret_updates[f"{prefix}API_KEY"] = ak
    if sk:
        secret_updates[f"{prefix}SECRET_KEY"] = sk
    if pp and edition.requires_passphrase:
        secret_updates[f"{prefix}PASSPHRASE"] = pp

    l_env = load_llm_env()
    if payload.llm_base_url:
        env_updates["LLM_BASE_URL"] = payload.llm_base_url.strip()
    elif l_env.get("base_url") and "LLM_BASE_URL" not in env_updates:
        pass
    if payload.llm_model:
        env_updates["LLM_MODEL"] = payload.llm_model.strip()
    if payload.llm_api_key:
        secret_updates["LLM_API_KEY"] = payload.llm_api_key.strip()
    if payload.llm_reasoning_effort:
        env_updates["LLM_REASONING_EFFORT"] = payload.llm_reasoning_effort.strip()

    if secret_updates:
        sys_attr("app_attr", _default_app_attr)("save_secrets", sys_attr("save_secrets", _default_save_secrets))(secret_updates)

    _apply_setup_risk_preset(payload.risk_profile, env_updates)

    if payload.initial_capital is not None:
        sys_attr("update_initial_capital", update_initial_capital)(float(payload.initial_capital))

    if payload.admin_password and len(payload.admin_password) >= 12 and not auth_store.has_users():
        try:
            auth_store.create_user("admin", payload.admin_password.strip(), role="superadmin")
        except Exception as exc:
            _logger.warning("Bootstrap admin creation skipped in setup wizard: %s", exc)

    sys_attr("update_env", _default_update_env)(env_updates)
    if payload.llm_model:
        _sync_setup_wizard_llm(payload)

    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("audit_record", _default_audit_record)("system.setup_wizard", "success", {
        "edition": edition.venue,
        "env": env_updates.get(edition.env_var_name),
        "risk": payload.risk_profile,
        "initial_capital": payload.initial_capital,
    })
    return {"ok": True, "message": tr("system.setup_saved", locale=request_locale(accept_language=accept_language))}
