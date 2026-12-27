"""Authenticated operational evidence. Scope always comes from the trading runtime."""

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool

from astra_backend.audit import record
from astra_backend.dependencies import get_auth_store, require_admin_header, require_superadmin
from astra_backend.insights import checks, evaluation, monitoring, recovery, repair_policy, repairs, reports
from astra_backend.insights.repository import Records
from astra_backend.routers.gateway._shared import _get_root
from astra_backend.strategy_workbench import account_key
from astra_backend.trace_store import get_trace_store

router = APIRouter(prefix="/api/v1/admin/insights", tags=["strategy"])
Session = Annotated[str | None, Header(alias="X-Astra-Session")]
Key = Annotated[str, Field(min_length=1, max_length=160)]
Rate = Annotated[str, Field(pattern=r"^\d{1,5}(\.\d{1,8})?$")]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cycle: Key


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[Key] = Field(min_length=1, max_length=5)
    models: tuple[Key, Key]
    repeats: int = Field(default=1, ge=1, le=3)
    rate: Rate
    budget: Rate
    prompt_test: StrictBool = False


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0, le=30)
    confirm: StrictBool = False
    stop: StrictBool = False


class Setting(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class Ack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Key
    at: int


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: Key | None = None


class Drill(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Key


def checked(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        reason = str(exc)
        raise HTTPException(
            409,
            detail=reason
            if reason.isidentifier() and len(reason) < 48
            else "invalid_evidence",
        ) from exc


@router.get("/report")
def report(
    session: Session = None,
    hours: int = Query(24, ge=1, le=744),
    activation: int | None = None,
    issues_only: bool = False,
    offset: int = Query(0, ge=0, le=10000),
):
    require_admin_header(x_astra_session=session)
    return checked(
        reports.report, account_key(), hours, activation, issues_only, offset
    )


@router.get("/check")
def replay_check(
    cycle: str = Query(min_length=1, max_length=160),
    symbol: str = Query(min_length=1, max_length=64),
    session: Session = None,
):
    require_admin_header(x_astra_session=session)
    return checked(checks.check_cycle, get_trace_store(), account_key(), cycle, symbol)


@router.get("/lab")
def lab(session: Session = None):
    require_admin_header(x_astra_session=session)
    with Records(account_key()).transaction() as db:
        jobs = db.listing("run", 50)
        for job in jobs:
            if job["state"] == "running" and job["started"] < reports.now_ms() - 120000:
                job["state"] = "interrupted"

        return dict(
            cases=db.listing("case"),
            runs=jobs,
            available_models=evaluation.available_models(),
        )


@router.post("/cases")
def save_case(payload: Case, session: Session = None):
    actor = require_superadmin(session)
    result = checked(
        evaluation.capture, Records(account_key()), get_trace_store(), payload.cycle
    )
    record(
        "evaluation.capture",
        "success",
        {"actor": actor["username"], "digest": result["digest"]},
    )
    return result


@router.delete("/cases/{cycle_id}")
def remove_case(cycle_id: str, session: Session = None):
    actor = require_superadmin(session)
    if not cycle_id or len(cycle_id) > 160:
        raise HTTPException(400, "invalid_evidence")
    result = checked(evaluation.delete_case, Records(account_key()), cycle_id)
    record(
        "evaluation.delete_case",
        "success",
        {"actor": actor["username"], "cycle_id": cycle_id},
    )
    return result


@router.get("/orders/{client_order_id}/fills")
def order_fills(client_order_id: str, session: Session = None):
    require_admin_header(x_astra_session=session)
    if not client_order_id or len(client_order_id) > 160:
        raise HTTPException(400, "invalid_evidence")
    return checked(
        reports.reconcile_exchange_fills,
        account_key(),
        client_order_id,
    )


@router.get("/recovery")
def recovery_center(
    session: Session = None, resolved: bool = False, offset: int = Query(0, ge=0, le=100000),
):
    require_admin_header(x_astra_session=session)
    return recovery.overview(Records(account_key()), resolved, offset)


@router.put("/recovery")
def configure_recovery(payload: Setting, session: Session = None):
    actor = require_superadmin(session)
    result = recovery.configure(Records(account_key()), payload.enabled)
    record("recovery.configure", "success", {"actor": actor["username"], "enabled": payload.enabled})
    return result


@router.post("/recovery/run")
def run_recovery(payload: Review, session: Session = None):
    actor = require_superadmin(session)
    result = checked(recovery.run, Records(account_key()), payload.order)
    record("recovery.run", "success", {"actor": actor["username"], "status": result["status"]})
    return result


@router.post("/recovery/ack")
def acknowledge_recovery(payload: Ack, session: Session = None):
    actor = require_superadmin(session)
    result = checked(recovery.acknowledge, Records(account_key()), payload.key, payload.at)
    record("recovery.ack", "success", {"actor": actor["username"], "at": payload.at})
    return result


@router.get("/compare")
def compare(
    a: str = Query(max_length=160),
    b: str = Query(max_length=160),
    session: Session = None,
):
    require_admin_header(x_astra_session=session)
    with Records(account_key()).transaction() as db:
        left, right = db.get("case", a), db.get("case", b)
    if not left or not right:
        raise HTTPException(404, "case_missing")
    return evaluation.compare(left, right)


@router.post("/prepare")
def prepare(payload: Experiment, session: Session = None):
    actor = require_superadmin(session)
    result = checked(
        evaluation.prepare,
        Records(account_key()),
        payload.cases,
        payload.models,
        payload.repeats,
        payload.rate,
        payload.budget,
        payload.prompt_test,
    )
    record(
        "evaluation.prepare",
        "success",
        {"actor": actor["username"], "id": result["id"]},
    )
    return result


@router.post("/runs/{job_id}")
def advance(job_id: str, payload: Step, session: Session = None):
    actor = require_superadmin(session)
    if not payload.stop and not payload.confirm:
        raise HTTPException(400, "confirmation_required")
    result = checked(
        evaluation.step, Records(account_key()), job_id, payload.index, payload.stop
    )
    record(
        "evaluation.step",
        result["state"],
        {"actor": actor["username"], "id": result["id"], "index": payload.index},
    )
    return result


@router.get("/daily")
def daily(session: Session = None):
    require_admin_header(x_astra_session=session)
    return checked(monitoring.scan, account_key(), _get_root())


@router.put("/monitor")
def monitor(payload: Setting, session: Session = None):
    actor = require_superadmin(session)
    with Records(account_key()).transaction() as db:
        now = reports.now_ms()
        if payload.enabled and not db.get("settings", "enabled"):
            for event in db.listing("incident", 500):
                if event["level"]:
                    monitoring.enqueue(
                        db,
                        f"{event['key']}:{event['at']}:{event['level']}",
                        now,
                        event["key"] + " · 仍未恢复",
                    )
        db.put("settings", "enabled", now, payload.enabled)
    record(
        "operations.monitor",
        "success",
        {"actor": actor["username"], "enabled": payload.enabled},
    )
    return {"enabled": payload.enabled}


@router.post("/ack")
def acknowledge(payload: Ack, session: Session = None):
    actor = require_superadmin(session)
    with Records(account_key()).transaction() as db:
        event = db.get("incident", payload.key)
        if not event or event["at"] != payload.at:
            raise HTTPException(409, "event_changed")
        event["ack"] = True
        db.put("incident", event["key"], event["at"], event)
    record(
        "operations.ack", "success", {"actor": actor["username"], "key": payload.key}
    )
    return event


@router.post("/drill")
def drill(payload: Drill, session: Session = None):
    actor = require_superadmin(session)
    result = checked(checks.drill, _get_root(), payload.name)
    record(
        "backup.drill",
        result["status"],
        {"actor": actor["username"], "files": result["files"]},
    )
    return result


class RepairDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: StrictBool
    admin_password: SecretStr | None = Field(default=None, max_length=256)


@router.get("/repairs")
def repair_history(session: Session = None, offset: int = Query(0, ge=0, le=100000)):
    require_admin_header(x_astra_session=session)
    return repairs.history(Records(account_key()), get_trace_store(), offset)


@router.post("/repairs")
def propose_repair(payload: Ack, session: Session = None):
    actor = require_superadmin(session)
    return checked(repairs.propose, Records(account_key()), get_trace_store(), payload.key, payload.at, actor["id"])


@router.post("/repairs/{proposal_id}")
def decide_repair(proposal_id: str, payload: RepairDecision, session: Session = None):
    actor = require_superadmin(session)
    if payload.approve and (not payload.admin_password or not get_auth_store().verify_password(
        int(actor["id"]), payload.admin_password.get_secret_value()
    )):
        record("recovery.repair", "denied", {"actor": actor["id"]})
        raise HTTPException(403, "repair_password")
    return checked(repairs.decide, Records(account_key()), get_trace_store(), proposal_id, actor["id"], payload.approve)


class RiskLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    quantity_pct: int = Field(ge=1, le=25)
    price_bps: int = Field(ge=1, le=500)
    fee_cents: int = Field(ge=1, le=1000)
    daily_count: int = Field(ge=1, le=20)
    daily_fee: int = Field(ge=1, le=25)
    failures: int = Field(ge=1, le=3)


class RiskChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=1)
    limits: RiskLimits | None
    admin_password: SecretStr = Field(min_length=1, max_length=256)


@router.get("/repair-risk")
def risk_dashboard(session: Session = None):
    require_admin_header(x_astra_session=session)
    return repairs.dashboard(Records(account_key()), get_trace_store())


@router.put("/repair-risk")
def change_risk(payload: RiskChange, session: Session = None):
    actor = require_superadmin(session)
    if not get_auth_store().verify_password(int(actor["id"]), payload.admin_password.get_secret_value()):
        raise HTTPException(403, "repair_password")
    limits = payload.limits.model_dump() if payload.limits else None
    return checked(repair_policy.update, Records(account_key()), payload.revision, limits, actor["id"], reports.now_ms())
