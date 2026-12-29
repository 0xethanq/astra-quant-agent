"""AI 策略运维指挥台（Agent）HTTP 与 SSE 流式路由。"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncIterator

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from astra_backend.agent.change_control import Conflict
from astra_backend.agent.engine import run_agent_chat
from astra_backend.agent.execution import reconcile
from astra_backend.agent.proposal_edit import precheck_proposal_overrides
from astra_backend.agent.proposals import apply_proposal, reject_proposal, rollback_proposal
from astra_backend.agent.run_manager import get_run_manager
from astra_backend.agent.store import AgentStore, AppliedProposalConflictError
from astra_backend.audit import record as audit_record
from astra_backend.config import refresh_settings
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.i18n import http_error, request_locale, tr
from astra_backend.schemas import (
    AgentChatRequest,
    AgentPreferenceCreateRequest,
    AgentPreferenceUpdateRequest,
    AgentProposalApplyRequest,
    AgentProposalPrecheckRequest,
    AgentProposalRejectRequest,
    AgentProposalReconcileRequest,
    AgentSessionCreateRequest,
    AgentSessionForkRequest,
    AgentSessionUpdateRequest,
)

router = APIRouter(tags=["agent"])
_STORE = AgentStore()
_SESSION_ID_RE = re.compile(r"^sess_[a-zA-Z0-9_-]{4,48}$")
_PROPOSAL_ID_RE = re.compile(r"^prop_[a-zA-Z0-9_-]{4,48}$")
_PREF_ID_RE = re.compile(r"^pref_[a-zA-Z0-9_-]{4,48}$")
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _validate_session_id(session_id: str, locale: str | None = None) -> None:
    if not _SESSION_ID_RE.fullmatch(session_id or ""):
        raise http_error(400, "agent.invalid_session_id", locale=locale, session_id=session_id)


def _validate_proposal_id(proposal_id: str, locale: str | None = None) -> None:
    if not _PROPOSAL_ID_RE.fullmatch(proposal_id or ""):
        raise http_error(400, "agent.invalid_proposal_id", locale=locale, proposal_id=proposal_id)


def _validate_pref_id(pref_id: str) -> None:
    if not _PREF_ID_RE.fullmatch(pref_id or ""):
        raise HTTPException(status_code=400, detail=f"Invalid preference id: {pref_id}")


def _assert_session_access(session: dict[str, Any], actor: dict[str, Any]) -> None:
    if str(actor.get("role") or "") == "superadmin":
        return
    owner = str(session.get("actor") or "").strip()
    caller = str(actor.get("username") or "").strip()
    if owner and caller != owner:
        raise HTTPException(status_code=403, detail="无权访问或修改其他管理员的会话")


from astra_backend.routers.agent_overview import (
    get_agent_config as get_agent_config,
    update_agent_config as update_agent_config,
    get_agent_state_summary as get_agent_state_summary,
    get_agent_insights as get_agent_insights,
    get_agent_inspector as get_agent_inspector,
)
from astra_backend.routers.agent_overview import router as _agent_overview_router

router.include_router(_agent_overview_router)


@router.get("/api/v1/admin/agent/pending-count")
def get_agent_pending_count(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    active_map = get_run_manager().active_session_ids()
    if str(actor.get("role") or "") != "superadmin":
        caller = str(actor.get("username") or "").strip()
        owned_ids = {
            s["id"]
            for s in _STORE.list_sessions(limit=200)
            if not s.get("actor") or str(s.get("actor") or "").strip() == caller
        }
        visible_running = [sid for sid in active_map if sid in owned_ids]
        return {
            "pending_proposals": _STORE.total_pending_proposals(actor=caller),
            "running_sessions": len(visible_running),
            "running_session_ids": visible_running,
        }
    return {
        "pending_proposals": _STORE.total_pending_proposals(),
        "running_sessions": len(active_map),
        "running_session_ids": list(active_map.keys()),
    }


@router.get("/api/v1/admin/agent/sessions")
def list_agent_sessions(
    limit: int = 50,
    search: str = "",
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    active_map = get_run_manager().active_session_ids()
    sessions = _STORE.list_sessions(limit=limit, search=search)
    if str(actor.get("role") or "") != "superadmin":
        caller = str(actor.get("username") or "").strip()
        sessions = [s for s in sessions if not s.get("actor") or str(s.get("actor") or "").strip() == caller]
    for s in sessions:
        sid = s["id"]
        s["is_running"] = sid in active_map
        s["active_run_id"] = active_map.get(sid)
    return {"sessions": sessions}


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
    return {"session": {**session, "is_running": False, "active_run_id": None, "pending_proposals_count": 0}}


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
    active_run = get_run_manager().get_active_run(session_id)
    return {
        "session": session,
        "messages": _STORE.list_messages(session_id),
        "steps": _STORE.recent_steps(session_id),
        "proposals": _STORE.list_proposals(session_id),
        "active_run": active_run.public_meta() if active_run else None,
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
    updated = _STORE.rename_session(session_id, title=payload.title, model_id=payload.model_id, pinned=payload.pinned)
    if not updated:
        raise http_error(404, "agent.session_not_found", locale=loc)
    return {"session": updated}


@router.delete("/api/v1/admin/agent/sessions/{session_id}")
async def delete_agent_session(
    session_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)

    def _prepare():
        refresh_settings()
        actor = require_admin_header(x_astra_admin_token, x_astra_session)
        _validate_session_id(session_id, locale=loc)
        existing = _STORE.get_session(session_id)
        if not existing:
            raise http_error(404, "agent.session_not_found", locale=loc)
        _assert_session_access(existing, actor)

    await asyncio.to_thread(_prepare)
    await get_run_manager().cancel_run(session_id)
    try:
        deleted = await asyncio.to_thread(_STORE.delete_session, session_id)
        if not deleted:
            raise http_error(404, "agent.session_not_found", locale=loc)
    except AppliedProposalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": True, "session_id": session_id}


@router.post("/api/v1/admin/agent/sessions/{session_id}/fork")
def fork_agent_session(
    session_id: str,
    payload: AgentSessionForkRequest,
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
    forked = _STORE.fork_session(
        session_id,
        actor=str(actor.get("username") or "admin"),
        upto_message_id=payload.upto_message_id,
        title=payload.title,
    )
    if not forked:
        raise http_error(404, "agent.session_not_found", locale=loc)
    return {"session": forked, "messages": _STORE.list_messages(forked["id"])}


@router.post("/api/v1/admin/agent/sessions/{session_id}/messages/{message_id}/truncate")
def truncate_agent_session_messages(
    session_id: str,
    message_id: int,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
):
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    _validate_session_id(session_id, locale=loc)
    existing = _STORE.get_session(session_id)
    if not existing:
        raise http_error(404, "agent.session_not_found", locale=loc)
    _assert_session_access(existing, actor)
    if get_run_manager().get_active_run(session_id) is not None:
        raise HTTPException(status_code=409, detail="Session currently has an active run; stop it first.")
    try:
        res = _STORE.truncate_messages_from(session_id, message_id)
    except AppliedProposalConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": "applied_proposal_protected",
                "detail": str(exc),
                "protected_proposal_ids": exc.proposal_ids,
                "suggestion": "fork",
            },
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "ok": True,
        **res,
        "messages": _STORE.list_messages(session_id),
        "steps": _STORE.recent_steps(session_id),
        "proposals": _STORE.list_proposals(session_id),
    }


@router.get("/api/v1/admin/agent/sessions/{session_id}/export")
def export_agent_session(
    session_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> PlainTextResponse:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_admin_header(x_astra_admin_token, x_astra_session)
    _validate_session_id(session_id, locale=loc)
    existing = _STORE.get_session(session_id)
    if not existing:
        raise http_error(404, "agent.session_not_found", locale=loc)
    _assert_session_access(existing, actor)
    md_text = _STORE.export_session_markdown(session_id) or ""
    return PlainTextResponse(
        content=md_text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{session_id}.md"'},
    )


@router.get("/api/v1/admin/agent/sessions/{session_id}/run")
def get_agent_session_run(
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
    run = get_run_manager().get_latest_run(session_id)
    return {"run": run.public_meta() if run else None}


@router.post("/api/v1/admin/agent/sessions/{session_id}/stop")
async def stop_agent_session_run(
    session_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)

    def _prepare():
        refresh_settings()
        actor = require_admin_header(x_astra_admin_token, x_astra_session)
        _validate_session_id(session_id, locale=loc)
        existing = _STORE.get_session(session_id)
        if not existing:
            raise http_error(404, "agent.session_not_found", locale=loc)
        _assert_session_access(existing, actor)

    await asyncio.to_thread(_prepare)
    stopped = await get_run_manager().cancel_run(session_id)
    return {"ok": True, "stopped": bool(stopped), "run": stopped}


@router.get("/api/v1/admin/agent/sessions/{session_id}/run/stream")
async def reconnect_agent_session_run_stream(
    session_id: str,
    after: int = 0,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> StreamingResponse:
    loc = request_locale(accept_language=accept_language)

    def _prepare():
        refresh_settings()
        _actor = require_admin_header(x_astra_admin_token, x_astra_session)
        _validate_session_id(session_id, locale=loc)
        _session = _STORE.get_session(session_id)
        if not _session:
            raise http_error(404, "agent.session_not_found", locale=loc)
        _assert_session_access(_session, _actor)
        return get_run_manager().get_active_run(session_id)

    run = await asyncio.to_thread(_prepare)

    async def _sse_generator() -> AsyncIterator[str]:
        if run is None:
            yield f"data: {json.dumps({'type': 'no_active_run'}, ensure_ascii=False)}\n\n"
            return
        async for ev in get_run_manager().subscribe(run, after_seq=max(0, int(after))):
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(_sse_generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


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

    actor, _session = await asyncio.to_thread(_prepare_chat)

    is_superadmin = str(actor.get("role") or "") == "superadmin"
    username = str(actor.get("username") or "admin")
    if payload.mode == "develop" and (not is_superadmin or _session.get("actor") != username):
        raise HTTPException(status_code=403, detail="Development requires your own superadmin session")
    manager = get_run_manager()

    existing_active = manager.get_active_run(session_id)
    if existing_active is not None:
        raise HTTPException(status_code=409, detail="Session already has a running generation. Wait or stop it first.")

    chat_kwargs: dict[str, Any] = {
        "store": _STORE,
        "session_id": session_id,
        "user_message": payload.message,
        "locale": loc,
        "actor": username,
        "is_superadmin": is_superadmin,
        "model_override": payload.model_id,
    }
    if payload.mode != "manage":
        chat_kwargs["mode"] = payload.mode
    if payload.token_budget != 32000:
        chat_kwargs["token_budget"] = payload.token_budget
    if payload.reasoning_effort is not None:
        chat_kwargs["effort_override"] = payload.reasoning_effort

    run = manager.start_run(
        session_id=session_id,
        actor=username,
        coro_factory=lambda: run_agent_chat(**chat_kwargs),
    )

    async def _sse_generator() -> AsyncIterator[str]:
        async for ev in manager.subscribe(run, after_seq=0):
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(_sse_generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/api/v1/admin/agent/proposals/{proposal_id}/precheck")
def precheck_agent_proposal(
    proposal_id: str,
    payload: AgentProposalPrecheckRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    require_superadmin(x_astra_session)
    _validate_proposal_id(proposal_id, locale=loc)
    proposal = _STORE.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail=f"未找到变更提案：{proposal_id}")
    return precheck_proposal_overrides(proposal, payload.item_overrides)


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
            item_overrides=payload.item_overrides,
        )
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(500, "agent.apply_failed", locale=loc, error=exc) from exc


@router.post("/api/v1/admin/agent/proposals/{proposal_id}/reconcile")
def reconcile_agent_proposal(
    proposal_id: str,
    payload: AgentProposalReconcileRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_proposal_id(proposal_id, locale=loc)
    try:
        return reconcile(
            _STORE, proposal_id, actor=actor["username"],
            close_unknown=payload.resolution == "archive_unknown",
        )
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="未找到变更提案") from exc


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
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(500, "agent.rollback_failed", locale=loc, error=exc) from exc


@router.get("/api/v1/admin/agent/preferences")
def list_agent_preferences(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return {"preferences": _STORE.list_preferences(active_only=False)}


@router.post("/api/v1/admin/agent/preferences")
def create_agent_preference(
    payload: AgentPreferenceCreateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        pref = _STORE.add_preference(payload.content, actor=str(actor.get("username") or "admin"), category=payload.category)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("agent.preference.create", "success", {"actor": actor.get("username", "admin"), "id": pref["id"]})
    return {"preference": pref}


@router.patch("/api/v1/admin/agent/preferences/{pref_id}")
def update_agent_preference(
    pref_id: str,
    payload: AgentPreferenceUpdateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_pref_id(pref_id)
    updated = _STORE.update_preference(
        pref_id,
        actor=str(actor.get("username") or "admin"),
        content=payload.content,
        category=payload.category,
        active=payload.active,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Preference not found: {pref_id}")
    audit_record("agent.preference.update", "success", {"actor": actor.get("username", "admin"), "id": pref_id})
    return {"preference": updated}


@router.delete("/api/v1/admin/agent/preferences/{pref_id}")
def delete_agent_preference(
    pref_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    _validate_pref_id(pref_id)
    if not _STORE.delete_preference(pref_id):
        raise HTTPException(status_code=404, detail=f"Preference not found: {pref_id}")
    audit_record("agent.preference.delete", "success", {"actor": actor.get("username", "admin"), "id": pref_id})
    return {"deleted": True, "id": pref_id}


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
    from scripts.copilot_patrol import run_copilot_patrol

    report = run_copilot_patrol(notify=False)
    audit_record("agent.patrol.run", "success", {
        "actor": str(actor.get("username") or "admin"),
        "status": report.get("status"),
        "health_score": report.get("health_score"),
        "findings_count": report.get("findings_count", 0),
    })
    return {"patrol": report}
