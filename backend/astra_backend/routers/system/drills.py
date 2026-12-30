"""Authenticated endpoints for isolated offline fault-injection and recovery drills."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from astra_backend.audit import record as audit_record
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.routers.system._shared import sys_attr

router = APIRouter(tags=["system"])

_ScenarioId = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,64}$")]


class FaultDrillRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenarios: list[_ScenarioId] | None = Field(default=None, min_length=1, max_length=20)


@router.get("/api/v1/admin/system/fault-drills")
def admin_fault_drills_status(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    sys_attr("require_admin_header", require_admin_header)(x_astra_admin_token, x_astra_session)
    from astra_backend.fault_drills import list_scenarios, load_latest_report

    return JSONResponse(
        {"scenarios": list_scenarios(), "latest": load_latest_report()},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/v1/admin/system/fault-drills/run")
def admin_fault_drills_run(
    payload: FaultDrillRunRequest | None = None,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    actor = require_superadmin(x_astra_session)
    from astra_backend.fault_drills import run_fault_drills

    req_ids = payload.scenarios if payload is not None else None
    try:
        report = run_fault_drills(scenario_ids=req_ids, persist=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_DRILL_SCENARIO", "message": "Invalid drill scenario"},
        ) from exc
    except RuntimeError as exc:
        if str(exc) == "drill_busy":
            raise HTTPException(
                status_code=409,
                detail={"code": "DRILL_BUSY", "message": "A fault drill is already running"},
            ) from exc
        raise HTTPException(
            status_code=503,
            detail={"code": "DRILL_UNAVAILABLE", "message": "Fault drill failed"},
        ) from exc

    audit_record(
        "system.fault_drill.run",
        "success" if report["status"] == "passed" else "failed",
        {
            "actor": str(actor.get("username") or "admin"),
            "total": report["total"],
            "passed": report["passed"],
            "failed": report["failed"],
            "status": report["status"],
        },
    )
    return JSONResponse(report, headers={"Cache-Control": "no-store"})
