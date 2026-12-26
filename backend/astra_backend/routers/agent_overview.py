"""Agent configuration and read-only diagnostics."""
from __future__ import annotations

from typing import Any
from fastapi import APIRouter, Header, HTTPException
from astra_backend.agent.config import load_agent_config, save_agent_config
from astra_backend.agent.tools_read import build_inspector_payload, build_proactive_insights, build_state_summary
from astra_backend.audit import record as audit_record
from astra_backend.config import refresh_settings
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.schemas import AgentConfigUpdateRequest

router = APIRouter()


@router.get("/api/v1/admin/agent/config")
def get_agent_config(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return load_agent_config()


@router.put("/api/v1/admin/agent/config")
def update_agent_config(
    payload: AgentConfigUpdateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        updated = save_agent_config(payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(
        "agent.config.update",
        "success",
        {
            "actor": actor.get("username", "admin"),
            "model_id": updated.get("model_id"),
            "fallback_model_id": updated.get("fallback_model_id"),
            "reasoning_effort": updated.get("reasoning_effort"),
        },
    )
    return updated

@router.get("/api/v1/admin/agent/state-summary")
def get_agent_state_summary(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return build_state_summary()


@router.get("/api/v1/admin/agent/insights")
def get_agent_insights(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return build_proactive_insights()


@router.get("/api/v1/admin/agent/inspector")
def get_agent_inspector(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return build_inspector_payload()
