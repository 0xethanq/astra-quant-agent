"""Authenticated, read-only risk incident history and review."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from astra_backend.dependencies import require_admin_header
from astra_backend.routers.system._shared import sys_attr

router = APIRouter(tags=["system"])

_Cursor = Annotated[int, Field(gt=0, le=9_007_199_254_740_991)]


class RiskHistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["all", "open", "recovered"] = "all"
    peak: Literal["mild", "moderate", "severe", "emergency"] | None = None
    limit: int = Field(default=12, ge=1, le=50)
    before: _Cursor | None = None
    incident_id: _Cursor | None = None
    before_event: _Cursor | None = None


@router.get("/api/v1/admin/risk-incidents")
def admin_risk_incidents(
    query: Annotated[RiskHistoryQuery, Query()],
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    sys_attr("require_admin_header", require_admin_header)(x_astra_admin_token, x_astra_session)
    if query.before_event and not query.incident_id:
        raise HTTPException(status_code=422, detail="Missing incident_id")
    from astra_backend.risk_incidents import HistoryUnavailable, review

    try:
        result = review(**query.model_dump())
    except HistoryUnavailable as exc:
        raise HTTPException(status_code=503, detail={"code": "RISK_HISTORY_UNAVAILABLE",
                                                  "message": "Risk history unavailable"}) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail={"code": "INCIDENT_NOT_FOUND",
                                                  "message": "Incident not found"}) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
