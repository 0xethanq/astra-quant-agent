"""Authenticated strategy versions, activation and backtest jobs."""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict

from astra_backend.audit import record as audit_record
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.strategy_replay import ReplayRequest
from astra_backend.strategy_replay_jobs import ReplayBusy, get_replay_job, list_replay_jobs, start_replay_job
from astra_backend.strategy_workbench import (
    StrategyChanged, StrategyDraft, account_key, activate, freeze_draft, get_version, list_versions, public_version,
    resolve_strategy_model, save_version,
)

router = APIRouter(prefix="/api/v1/admin/strategy-workbench", tags=["strategy"])


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: str | None
    version_id: str | None
    account_scope: str


@router.get("")
def workbench(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {**list_versions(account), "account_scope": account, "account_mode": account.split(":", 2)[1],
            "replays": list_replay_jobs()}


@router.post("/versions", status_code=201)
def create_version(payload: StrategyDraft,
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        version = save_version(freeze_draft(payload))
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.create", "success", {"actor": actor["username"], "version_id": version["id"]})
    return public_version(version)


@router.post("/activation")
def activate_version(payload: Activation,
                     x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account != payload.account_scope:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before publishing.")
    try:
        if payload.version_id is not None:
            version = get_version(payload.version_id)
            if version["mode"] != "quant":
                resolve_strategy_model(version)
        activate(account, payload.version_id, expected=payload.expected_version)
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.activate", "success", {"actor": actor["username"],
                 "before": payload.expected_version, "after": payload.version_id})
    return list_versions(account)


@router.post("/replays", status_code=202)
def create_replay(payload: ReplayRequest,
                  x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        job = start_replay_job(payload)
    except ReplayBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.replay.start", "success", {"actor": actor["username"], "job_id": job["id"],
                 "version_ids": payload.version_ids})
    return job


@router.get("/replays/{job_id}")
def replay_detail(job_id: str,
                  x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_replay_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
