"""Authenticated strategy versions, activation and backtest jobs."""
from __future__ import annotations



from typing import Annotated, Literal
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from astra_backend import risk_config
from astra_backend.agent.tools_trace import build_replay_attribution, list_recent_trace_cycles
from astra_backend.attribution import (
    AIAttributionLabRequest,
    LabBusy,
    get_ai_lab_job,
    list_ai_lab_jobs,
    run_ai_attribution_lab,
    start_ai_lab_job,
)
from astra_backend.attribution.jobs import confirm_ai_lab, preflight_ai_lab
from astra_backend.audit import record as audit_record
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.shadow_portfolio import get_shadow_portfolio_view, start_selected_arm, stop_selected_arm
from astra_backend.shadow_runner import get_shadow_report
from astra_backend.strategy_clone import CloneCandidateRequest, build_effective_settings_view, clone_strategy_version
from astra_backend.strategy_replay import ReplayRequest
from astra_backend.strategy_replay_jobs import (
    ReplayBusy,
    get_replay_job,
    list_replay_jobs,
    preflight_replay_request,
    start_replay_job,
)
from astra_backend.strategy_review import Activation, activate_reviewed, strategy_review
from astra_backend.strategy_workbench import (
    OnlineStrategyDraft, StrategyChanged, account_key, diff_versions, effective_risk_for_account,
    freeze_draft, get_account_risk_overrides, get_version_detail, list_versions, public_version,
    rollback_to_version, save_version, set_account_risk_overrides,
)
from astra_backend.trace.entry_funnel import entry_funnel
from astra_backend.trace.market_context import cycle_market_context, gate_review
from astra_backend.trace.post_publish_chain import build_runtime_diagnostics
from astra_backend.trace_store import get_trace_store

router = APIRouter(prefix="/api/v1/admin/strategy-workbench", tags=["strategy"])


class RollbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str
    target_version_id: str | None = None
    steps: int = Field(default=1, ge=1, le=50)
    to_default: bool = False
    expected_version: str | None = None
    reason: str = Field(default="", max_length=300)


class RiskOverridesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str | None = None
    overrides: dict[str, object]
    replace: bool = False


class ShadowStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str
    candidate_version_id: str
    initial_equity: float = Field(default=10_000.0, gt=0)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.2)
    replace: bool = True


@router.get("")
def workbench(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {
        **list_versions(account),
        "account_scope": account,
        "account_mode": account.split(":", 2)[1],
        "replays": list_replay_jobs(),
        "shadow": get_shadow_report(account),
        "shadow_portfolio": get_shadow_portfolio_view(account),
    }


@router.get("/diff")
def diff_strategy_versions(
    base: str = Query(..., min_length=1),
    target: str = Query(..., min_length=1),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return diff_versions(base, target)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/review")
def review_strategy(
    candidate: str = Query(min_length=1, max_length=128),
    job_id: str | None = Query(default=None, pattern="^[a-f0-9]{32}$"),
    lab_job_id: str | None = Query(default=None, pattern="^[a-f0-9]{32}$"),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return strategy_review(account_key(), candidate, job_id, lab_job_id=lab_job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Review evidence unavailable") from exc


@router.get("/versions/{version_id}")
def version_detail(version_id: str,
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_version_detail(version_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/versions/{version_id}/effective-settings")
def version_effective_settings(
    version_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return build_effective_settings_view(account_key(), version_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/versions/clone", status_code=201)
def clone_version(
    payload: CloneCandidateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        cloned = clone_strategy_version(payload)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.clone", "success", {
        "actor": actor["username"],
        "parent_version_id": payload.parent_version_id,
        "version_id": cloned["id"],
    })
    return cloned


@router.post("/versions", status_code=201)
def create_version(payload: OnlineStrategyDraft,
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
        result = activate_reviewed(
            account, payload.version_id, expected=payload.expected_version,
            actor=actor["username"], reason=payload.reason, job_id=payload.job_id,
            review_id=payload.review_id, idempotency_key=payload.idempotency_key,
            lab_job_id=payload.lab_job_id, move_previous_to_shadow=payload.move_previous_to_shadow,
        )
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    shadow_portfolio = get_shadow_portfolio_view(account)
    audit_record("strategy.version.activate", "success", {"actor": actor["username"],
                 "before": result.get("from_version"), "after": payload.version_id,
                 "review_id": payload.review_id, "move_previous_to_shadow": bool(payload.move_previous_to_shadow)})
    return {**list_versions(account), "account_scope": account, "shadow_portfolio": shadow_portfolio}


@router.post("/rollback")
def rollback_version(payload: RollbackPayload,
                     x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account != payload.account_scope:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before rolling back.")
    try:
        result = rollback_to_version(
            account,
            target_version_id=payload.target_version_id,
            steps=payload.steps,
            to_default=payload.to_default,
            expected=payload.expected_version,
            actor=actor["username"],
            reason=payload.reason,
        )
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    shadow_portfolio = get_shadow_portfolio_view(account)
    audit_record("strategy.version.rollback", "success", {
        "actor": actor["username"],
        "before": result.get("from_version"),
        "after": result.get("to_version"),
        "steps": payload.steps,
        "to_default": payload.to_default,
    })
    return {**list_versions(account), "account_scope": account, "rollback": result, "shadow_portfolio": shadow_portfolio}


@router.get("/risk-overrides")
def get_risk_overrides(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {
        "account_scope": account,
        "overrides": get_account_risk_overrides(account),
        "effective": effective_risk_for_account(account),
        "global_baseline": risk_config.current_values(),
    }


@router.put("/risk-overrides")
def put_risk_overrides(payload: RiskOverridesPayload,
                       x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope is not None and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before updating risk overrides.")
    try:
        updated = set_account_risk_overrides(account, payload.overrides, replace=payload.replace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.risk_overrides.update", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "keys": sorted(payload.overrides.keys()),
    })
    return {
        "account_scope": account,
        "overrides": updated,
        "effective": effective_risk_for_account(account),
    }


@router.post("/replay/preflight")
def replay_preflight(
    payload: ReplayRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return preflight_replay_request(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ConfirmedLabRequest(AIAttributionLabRequest):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    budget_confirmation: str = Field(pattern="^[a-f0-9]{64}$")

    def lab_request(self) -> AIAttributionLabRequest:
        return AIAttributionLabRequest.model_validate(self.model_dump(exclude={"budget_confirmation"}))


@router.post("/ai-attribution/preflight")
def ai_attribution_preflight(
    payload: AIAttributionLabRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_superadmin(x_astra_session)
    try:
        return preflight_ai_lab(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ai-attribution/jobs", status_code=202)
def create_ai_attribution_job(
    payload: ConfirmedLabRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        request = payload.lab_request()
        account = confirm_ai_lab(request, payload.budget_confirmation)
        job = start_ai_lab_job(request, actor=actor["username"], expected_account=account)
    except LabBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.ai_attribution.start", "success", {
        "actor": actor["username"],
        "job_id": job["id"],
        "version_id": payload.version_id,
        "modes": list(payload.modes),
    })
    return job


@router.get("/ai-attribution/jobs")
def list_ai_attribution_jobs_route(
    limit: int = Query(default=20, ge=1, le=20),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    return {"account_scope": account_key(), "jobs": list_ai_lab_jobs(limit=limit)}


@router.get("/ai-attribution/jobs/{job_id}")
def get_ai_attribution_job_route(
    job_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_ai_lab_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/ai-attribution/run")
def run_ai_attribution(
    payload: ConfirmedLabRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    from astra_backend.editions import get_edition
    from astra_backend.strategy_replay_jobs import _risk_snapshot

    venue = get_edition().venue
    if not account or account.partition(":")[0] != venue:
        raise HTTPException(status_code=400, detail="Replay account unavailable for this edition")
    try:
        request = payload.lab_request()
        if account != confirm_ai_lab(request, payload.budget_confirmation):
            raise ValueError("Active account changed. Run preflight again.")
        result = run_ai_attribution_lab(
            request,
            venue=venue,
            risk=_risk_snapshot(),
            account_scope=account,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.ai_attribution.run", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "version_id": payload.version_id,
        "modes": list(payload.modes),
    })
    return result


@router.post("/replays", status_code=202)
def create_replay(payload: ReplayRequest,
                  x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        job = start_replay_job(payload, actor=actor["username"])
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


@router.get("/replays/{job_id}/attribution")
def replay_attribution(job_id: str,
                       x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return build_replay_attribution(get_replay_job(job_id))
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/shadow")
def shadow_status(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {"account_scope": account, "shadow": get_shadow_report(account)}


@router.get("/shadow/ai-attribution")
def shadow_ai_attribution(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    report = get_shadow_report(account)
    return {
        "account_scope": account,
        "session_id": (report or {}).get("session_id"),
        "candidate_version_id": (report or {}).get("candidate_version_id"),
        "forward_ai_attribution": (report or {}).get("forward_ai_attribution"),
        "arms": [
            {
                "arm_id": arm.get("arm_id"),
                "candidate_version_id": arm.get("candidate_version_id"),
                "forward_ai_attribution": arm.get("forward_ai_attribution"),
            }
            for arm in ((report or {}).get("arms") or [])
            if isinstance(arm, dict)
        ],
    }


@router.post("/shadow/start")
def shadow_start(payload: ShadowStartPayload,
                 x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope is not None and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before starting shadow run.")
    try:
        report = start_selected_arm(
            account,
            payload.candidate_version_id,
            actor=actor["username"],
            initial_equity=payload.initial_equity,
            risk_ratio=payload.risk_ratio,
            replace=payload.replace, legacy_single=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow.start", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "candidate_version_id": payload.candidate_version_id,
        "session_id": report.get("session_id"),
    })
    return {"account_scope": account, "shadow": report}


@router.post("/shadow/stop")
def shadow_stop(account_scope: str, x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before stopping shadow.")
    report = stop_selected_arm(account, actor=actor["username"])
    audit_record("strategy.shadow.stop", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "session_id": (report or {}).get("session_id"),
    })
    return {"account_scope": account, "shadow": report}


@router.get("/runtime-diagnostics")
def runtime_diagnostics(
    limit: int = Query(default=8, ge=1, le=20),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return build_runtime_diagnostics(
        account,
        trace_store=get_trace_store(),
        limit=limit,
    )


class EvolutionScorecardQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: Literal["24h", "7d", "30d", "all"] = "7d"
    version: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,80}$")


@router.get("/evolution-scorecard")
def evolution_scorecard(
    query: Annotated[EvolutionScorecardQuery, Query()],
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.evolution_eval import build_evolution_scorecard

    result = build_evolution_scorecard(
        account_key(),
        window=query.window,
        version=query.version,
        trace_store=get_trace_store(),
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/trace/cycles")
def trace_cycles(
    limit: int = Query(default=30, ge=1, le=200),
    strategy_version_id: str | None = Query(default=None),
    account_scope: str | None = Query(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    current = account_key()
    if not current or (account_scope is not None and account_scope != current):
        raise HTTPException(status_code=403, detail="Account scope mismatch")
    return {
        "entry_funnel": entry_funnel(get_trace_store(), current, strategy_version_id),
        "gate_review": gate_review(get_trace_store(), current, strategy_version_id),
        "cycles": list_recent_trace_cycles(
            limit=limit,
            strategy_version_id=strategy_version_id,
            account_scope=current,
        ),
    }


@router.get("/trace/cycles/{cycle_id}")
def trace_cycle_detail(
    cycle_id: str,
    include_snapshot: bool = Query(default=False),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    res = get_trace_store().trace_by_cycle(cycle_id, account=account_key(), include_snapshot=include_snapshot, include_news=True)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Trace cycle not found: {cycle_id}")
    return res


@router.get("/trace/cycles/{cycle_id}/market")
def trace_market(
    cycle_id: str,
    symbol: str = Query(min_length=1, max_length=80),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    result = cycle_market_context(get_trace_store(), account_key(), cycle_id, symbol)
    if result is None:
        raise HTTPException(status_code=404, detail="Market context unavailable")
    return result


@router.get("/trace/positions/{position_uid}")
def trace_position_detail(
    position_uid: str,
    include_snapshot: bool = Query(default=False),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    res = get_trace_store().trace_by_position(position_uid, account=account_key(), include_snapshot=include_snapshot)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Trace position not found: {position_uid}")
    return res


@router.get("/feature-graduation")
def feature_graduation_report(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.feature_graduation import evaluate_feature_graduation

    return {"graduation": evaluate_feature_graduation(run_golden=False)}


class ShadowArmStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str
    candidate_version_id: str = Field(min_length=1)
    arm_id: str | None = Field(default=None, max_length=64)
    initial_equity: float = Field(default=10_000.0, gt=0)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.2)


@router.post("/shadow/arms")
def shadow_arm_start(
    payload: ShadowArmStartPayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before starting shadow arm.")
    try:
        arm_report = start_selected_arm(
            account,
            payload.candidate_version_id,
            arm_id=payload.arm_id,
            actor=actor["username"],
            initial_equity=payload.initial_equity,
            risk_ratio=payload.risk_ratio,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow_arm.start", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "candidate_version_id": payload.candidate_version_id,
        "arm_id": arm_report.get("arm_id"),
    })
    return {"account_scope": account, "arm": arm_report, "shadow": get_shadow_report(account)}


@router.post("/shadow/arms/{arm_id}/stop")
def shadow_arm_stop(
    arm_id: str,
    account_scope: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before stopping shadow.")
    arm_report = stop_selected_arm(account, arm_id, actor=actor["username"])
    if arm_report is None:
        raise HTTPException(status_code=404, detail=f"Shadow arm not found: {arm_id}")
    audit_record("strategy.shadow_arm.stop", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "arm_id": arm_id,
    })
    return {"account_scope": account, "arm": arm_report, "shadow": get_shadow_report(account)}


from astra_backend.routers.strategy.strategy_proposals import (
    WhatIfApplyDraftPayload as WhatIfApplyDraftPayload,
    ProposalActionPayload as ProposalActionPayload,
    _create_draft_from_active as _create_draft_from_active,
    what_if_exits_report as what_if_exits_report,
    what_if_apply_draft as what_if_apply_draft,
    proposal_queue_action as proposal_queue_action,
    causal_lessons_report as causal_lessons_report,
)
from astra_backend.routers.strategy.strategy_proposals import router as _strategy_proposals_router

router.include_router(_strategy_proposals_router)
