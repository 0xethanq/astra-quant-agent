"""Authenticated, read-only trade lifecycle archive and execution quality endpoints."""
from __future__ import annotations

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from astra_backend.dependencies import require_admin_header
from astra_backend.routers.system._shared import sys_attr

router = APIRouter(tags=["system"])

_Cursor = Annotated[int, Field(gt=0, le=9_007_199_254_740_991)]
_Symbol = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$")]
_Version = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,80}$")]
_UID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")


class TradeArchiveQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: Literal["24h", "7d", "30d", "all"] = "7d"
    status: Literal["all", "open", "closed"] = "all"
    symbol: _Symbol | None = None
    version: _Version | None = None
    before: _Cursor | None = None
    limit: int = Field(default=12, ge=1, le=50)


@router.get("/api/v1/admin/trade-archive")
def admin_trade_archive(
    query: Annotated[TradeArchiveQuery, Query()],
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    sys_attr("require_admin_header", require_admin_header)(x_astra_admin_token, x_astra_session)
    from astra_backend.trade_archive import ArchiveUnavailable, archive_view

    try:
        result = archive_view(**query.model_dump())
    except ArchiveUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "TRADE_ARCHIVE_UNAVAILABLE", "message": "Trade archive unavailable"},
        ) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/api/v1/admin/trade-archive/{position_uid}")
def admin_trade_dossier(
    position_uid: str,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> JSONResponse:
    sys_attr("require_admin_header", require_admin_header)(x_astra_admin_token, x_astra_session)
    if not _UID_RE.fullmatch(position_uid):
        raise HTTPException(status_code=422, detail="Invalid position_uid")
    from astra_backend.trade_archive import ArchiveUnavailable, dossier_view

    try:
        result = dossier_view(position_uid)
    except ArchiveUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "TRADE_ARCHIVE_UNAVAILABLE", "message": "Trade archive unavailable"},
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "POSITION_NOT_FOUND", "message": "Position not found"},
        ) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
