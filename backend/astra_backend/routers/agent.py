"""AI 策略运维指挥台（Agent）HTTP 与 SSE 流式路由。"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncIterator

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse

from astra_backend.agent.config import load_agent_config, save_agent_config
from astra_backend.agent.engine import run_agent_chat
from astra_backend.agent.proposals import apply_proposal, reject_proposal, rollback_proposal
from astra_backend.agent.store import AgentStore
from astra_backend.agent.tools_read import build_inspector_payload, build_proactive_insights, build_state_summary
from astra_backend.audit import record as audit_record
from astra_backend.config import refresh_settings
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.schemas import (
    AgentChatRequest,
    AgentConfigUpdateRequest,
    AgentProposalApplyRequest,
    AgentProposalRejectRequest,
    AgentSessionCreateRequest,
    AgentSessionUpdateRequest,
)

router = APIRouter(tags=["agent"])
_STORE = AgentStore()
_SESSION_ID_RE = re.compile(r"^sess_[a-zA-Z0-9_-]{4,48}$")
_PROPOSAL_ID_RE = re.compile(r"^prop_[a-zA-Z0-9_-]{4,48}$")


def _validate_session_id(session_id: str, locale: str | None = None) -> None:
    if not _SESSION_ID_RE.fullmatch(session_id or ""):
        raise http_error(400, "agent.invalid_session_id", locale=locale, session_id=session_id)


def _validate_proposal_id(proposal_id: str, locale: str | None = None) -> None:
    if not _PROPOSAL_ID_RE.fullmatch(proposal_id or ""):
        raise http_error(400, "agent.invalid_proposal_id", locale=locale, proposal_id=proposal_id)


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
        {"actor": actor.get("username", "admin"), "model_id": updated.get("model_id"), "reasoning_effort": updated.get("reasoning_effort")},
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


@router.get("/api/v1/admin/agent/sessions")
def list_agent_sessions(
    limit: int = 50,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return {"sessions": _STORE.list_sessions(limit=limit)}


@router.post("/api/v1/admin/agent/sessions")
def create_agent_session(
    payload: AgentSessionCreateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    loc = request_locale(accept_language=accept_language)
    session = _STORE.create_session(
        actor=str(actor.get("username") or "admin"),
        title=str(payload.title or "").strip() or tr("agent.default_session_title", locale=loc),
        model_id=payload.model_id or "auto",
    )
    return {"session": session}


def _assert_session_access(session: dict[str, Any], actor: dict[str, Any]) -> None:
    if str(actor.get("role") or "") == "superadmin":
        return
    owner = str(session.get("actor") or "").strip()
    caller = str(actor.get("username") or "").strip()
    if owner and caller != owner:
        raise HTTPException(status_code=403, detail="无权访问或修改其他管理员的会话")


@router.get("/api/v1/admin/agent/sessions/{session_id}")
def get_agent_session_detail(
    session_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    _validate_session_id(session_id, locale=loc)
    session = _STORE.get_session(session_id)
    if not session:
        raise http_error(404, "agent.session_not_found", locale=loc)
    _assert_session_access(session, actor)
    return {
        "session": session,
        "messages": _STORE.list_messages(session_id),
        "proposals": _STORE.list_proposals(session_id),
    }


@router.patch("/api/v1/admin/agent/sessions/{session_id}")
def update_agent_session_meta(
    session_id: str,
    payload: AgentSessionUpdateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    _validate_session_id(session_id, locale=loc)
    existing = _STORE.get_session(session_id)
    if not existing:
        raise http_error(404, "agent.session_not_found", locale=loc)
    _assert_session_access(existing, actor)
    updated = _STORE.rename_session(session_id, title=payload.title, model_id=payload.model_id)
    if not updated:
        raise http_error(404, "agent.session_not_found", locale=loc)
    return {"session": updated}


@router.delete("/api/v1/admin/agent/sessions/{session_id}")
def delete_agent_session(
    session_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    _validate_session_id(session_id, locale=loc)
    existing = _STORE.get_session(session_id)
    if not existing:
        raise http_error(404, "agent.session_not_found", locale=loc)
    _assert_session_access(existing, actor)
    if not _STORE.delete_session(session_id):
        raise http_error(404, "agent.session_not_found", locale=loc)
    return {"deleted": True, "session_id": session_id}


@router.post("/api/v1/admin/agent/sessions/{session_id}/chat")
async def stream_agent_chat(
    session_id: str,
    payload: AgentChatRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> StreamingResponse:
    loc = request_locale(accept_language=accept_language)

    def _prepare_chat():
        refresh_settings()
        _actor = require_admin_header(x_astra_admin_token, x_astra_session)
        _validate_session_id(session_id, locale=loc)
        _session = _STORE.get_session(session_id)
        if not _session:
            raise http_error(404, "agent.session_not_found", locale=loc)
        _assert_session_access(_session, _actor)
        return _actor, _session

    actor, session = await asyncio.to_thread(_prepare_chat)

    is_superadmin = str(actor.get("role") or "") == "superadmin"
    username = str(actor.get("username") or "admin")

    async def _sse_generator() -> AsyncIterator[str]:
        async for ev in run_agent_chat(
            store=_STORE,
            session_id=session_id,
            user_message=payload.message,
            locale=loc,
            actor=username,
            is_superadmin=is_superadmin,
            model_override=payload.model_id,
        ):
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(
        _sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/v1/admin/agent/proposals/{proposal_id}/apply")
def apply_agent_proposal(
    proposal_id: str,
    payload: AgentProposalApplyRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_proposal_id(proposal_id, locale=loc)
    try:
        return apply_proposal(
            store=_STORE,
            proposal_id=proposal_id,
            actor=str(actor.get("username") or "admin"),
            selected_item_ids=payload.selected_item_ids,
            confirmations=payload.confirmations,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(500, "agent.apply_failed", locale=loc, error=exc) from exc


@router.post("/api/v1/admin/agent/proposals/{proposal_id}/reject")
def reject_agent_proposal(
    proposal_id: str,
    payload: AgentProposalRejectRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_proposal_id(proposal_id, locale=loc)
    try:
        return reject_proposal(
            store=_STORE,
            proposal_id=proposal_id,
            actor=str(actor.get("username") or "admin"),
            reason=payload.reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/v1/admin/agent/proposals/{proposal_id}/rollback")
def rollback_agent_proposal(
    proposal_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_proposal_id(proposal_id, locale=loc)
    try:
        return rollback_proposal(
            store=_STORE,
            proposal_id=proposal_id,
            actor=str(actor.get("username") or "admin"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(500, "agent.rollback_failed", locale=loc, error=exc) from exc


@router.get("/api/v1/admin/agent/patrol/latest")
def get_agent_patrol_latest(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    from scripts.copilot_patrol import load_latest_patrol

    return {"patrol": load_latest_patrol()}


@router.post("/api/v1/admin/agent/patrol/run")
def run_agent_patrol_now(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    from astra_backend.audit import record as audit_record
    from scripts.copilot_patrol import run_copilot_patrol

    report = run_copilot_patrol(notify=False)
    audit_record("agent.patrol.run", "success", {
        "actor": str(actor.get("username") or "admin"),
        "status": report.get("status"),
        "health_score": report.get("health_score"),
        "findings_count": report.get("findings_count", 0),
    })
    return {"patrol": report}
