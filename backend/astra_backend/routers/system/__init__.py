"""系统域路由包聚合与兼容重导出。

| 模块 | 职责 |
|---|---|
| `health.py` | 专版元信息、健康探针 (`/health`, `/healthz`, `/readyz`)、公开 `/status`、`/admin/metrics`、`/admin/health-center`、`/admin/agents`、`/admin/plugins` 与文件健康摘要 |
| `incidents.py` | 管理员风控事件与复盘时间线 (`/admin/risk-incidents`) |
| `trades.py` | 管理员交易全生命周期档案与执行质量分析 (`/admin/trade-archive`) |
| `drills.py` | 隔离离线故障注入与灾备恢复演练 (`/admin/system/fault-drills`) |
| `logs_audit.py` | 管理员审计记录 (`/admin/audit`) 与受控日志查看 (`/admin/logs`) |
| `config_routes.py` | 管理员总览 (`/admin/overview`)、运行时检查 (`/admin/runtime`)、配置读写 (`/admin/config`)、关于页 (`/admin/about`) 与开箱向导 (`/system/setup/apply`) |
| `updates.py` | Git/Docker 运行修订检查与稳定版更新端点 (`/system/update-status`, `/admin/update*`) |
| `channels.py` | 公开只读注册与返佣通道端点 (`/referral-channels`) |
| `setup_sync.py` | Synchronize provider and risk configuration after setup |
"""
from __future__ import annotations

import subprocess
from urllib.parse import urlparse

from fastapi import APIRouter

from astra_backend.account_baseline import load_account_baseline, update_initial_capital
from astra_backend.audit import recent as recent_audit, record as audit_record
from astra_backend.config import refresh_settings, settings
from astra_backend.dependencies import (
    DATA_DIR,
    REPO_ROOT,
    ROOT,
    STARTED_AT,
    admin_auth,
    app_attr,
    read_json,
    require_admin_header,
    require_superadmin,
    resolve_backend_log_name,
    script_state,
    verify_bootstrap_access,
)
from astra_backend.editions import active_repo_url, edition_public_payload, get_edition, strict_promo_mode
from astra_backend.llm_manager import get_active_llm_runtime, init_llm_providers, save_llm_config
from astra_backend.notifications import _env as notification_env
from astra_backend.routers.system import channels, config_routes, drills, health, incidents, logs_audit, trades, updates
from astra_backend.routers.system.channels import (
    CHANNEL_SPECS,
    PARTNER_CHANNEL_SPECS,
    _EDITION_CHANNEL_SPEC_MAP,
    _build_channels,
    _channel_payload,
    _invite_code,
    _partner_channel_payload,
    referral_channels,
)
from astra_backend.routers.system.config_routes import (
    admin_about,
    admin_config,
    admin_overview,
    admin_runtime,
    get_admin_configuration,
    runtime_overview,
    system_setup_apply,
    update_admin_config,
)
from astra_backend.routers.system.health import (
    admin_agents,
    admin_metrics,
    admin_plugins,
    decision_summary,
    file_health,
    health as health_check,
    healthz,
    log_tail,
    readyz,
    status,
    system_edition,
)
from astra_backend.routers.system.logs_audit import ADMIN_LOG_SOURCES, admin_audit, admin_logs
from astra_backend.routers.system.updates import (
    _DOCKER_REVISION_FILE,
    _RUNNING_COMMIT,
    _RUNNING_DEPLOYMENT,
    _deployment_details,
    admin_update_status,
    git,
    running_revision,
    system_update_status,
    update_application,
    update_status,
)
from astra_backend.settings_store import update_env
from astra_backend.version import APP_NAME, APP_REPO, __version__, get_version
from astra_gateway.agents import agent_statuses
from astra_gateway.pidfile import process_running, read_pid
from astra_gateway.plugins import plugin_statuses
from astra_gateway.publisher import DB_PATH as GATEWAY_DB_PATH
from astra_gateway.scheduler import scheduler_snapshot
from astra_gateway.secrets import save_secrets, status as secret_store_status
from astra_gateway.store import GatewayStore

router = APIRouter()
for _sub in (health, incidents, trades, drills, logs_audit, config_routes, updates, channels):
    router.include_router(_sub.router)

health = health_check

__all__ = [
    "ADMIN_LOG_SOURCES",
    "APP_NAME",
    "APP_REPO",
    "CHANNEL_SPECS",
    "DATA_DIR",
    "GATEWAY_DB_PATH",
    "GatewayStore",
    "PARTNER_CHANNEL_SPECS",
    "REPO_ROOT",
    "ROOT",
    "STARTED_AT",
    "_DOCKER_REVISION_FILE",
    "_EDITION_CHANNEL_SPEC_MAP",
    "_RUNNING_COMMIT",
    "_RUNNING_DEPLOYMENT",
    "__version__",
    "_build_channels",
    "_channel_payload",
    "_deployment_details",
    "_invite_code",
    "_partner_channel_payload",
    "active_repo_url",
    "admin_about",
    "admin_agents",
    "admin_audit",
    "admin_auth",
    "admin_config",
    "admin_logs",
    "admin_metrics",
    "admin_overview",
    "admin_plugins",
    "admin_runtime",
    "admin_update_status",
    "agent_statuses",
    "app_attr",
    "audit_record",
    "decision_summary",
    "edition_public_payload",
    "file_health",
    "get_active_llm_runtime",
    "get_admin_configuration",
    "get_edition",
    "get_version",
    "git",
    "health",
    "healthz",
    "init_llm_providers",
    "load_account_baseline",
    "log_tail",
    "notification_env",
    "plugin_statuses",
    "process_running",
    "read_json",
    "read_pid",
    "readyz",
    "recent_audit",
    "referral_channels",
    "refresh_settings",
    "require_admin_header",
    "require_superadmin",
    "resolve_backend_log_name",
    "router",
    "running_revision",
    "runtime_overview",
    "save_llm_config",
    "save_secrets",
    "scheduler_snapshot",
    "script_state",
    "secret_store_status",
    "settings",
    "status",
    "strict_promo_mode",
    "subprocess",
    "system_edition",
    "system_setup_apply",
    "system_update_status",
    "update_admin_config",
    "update_application",
    "update_env",
    "update_initial_capital",
    "update_status",
    "urlparse",
    "verify_bootstrap_access",
]
