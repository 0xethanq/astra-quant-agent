"""Unified error envelope and FastAPI exception handlers for ASTRA backend."""
from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from astra_backend.logging_setup import REQUEST_ID_VAR, redact_sensitive_text
from astra_backend.settings_store import EnvValueError

logger = logging.getLogger(__name__)


class DomainError(Exception):
    """Explicit business/domain error with stable machine code and HTTP status."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        detail: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail if detail is not None else message
        self.headers = headers


def _current_request_id(request: Request | None) -> str:
    req_id = REQUEST_ID_VAR.get()
    if req_id:
        return req_id
    if request is not None:
        header_id = (request.headers.get("X-Request-Id") or "").strip()
        if header_id:
            return header_id[:64]
    return f"req_{uuid.uuid4().hex[:12]}"


def _error_payload(
    *,
    code: str,
    message: str,
    detail: Any,
    request_id: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "detail": detail,
        "request_id": request_id,
    }


async def env_value_error_handler(request: Request | None, exc: EnvValueError) -> JSONResponse:
    """Map invalid .env write attempts to HTTP 400 with unified error envelope."""
    req_id = _current_request_id(request)
    msg = str(exc)
    return JSONResponse(
        status_code=400,
        content=_error_payload(code="INVALID_ENV_VALUE", message=msg, detail=msg, request_id=req_id),
    )


async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    req_id = _current_request_id(request)
    return JSONResponse(
        status_code=exc.status_code,
        headers=exc.headers,
        content=_error_payload(
            code=exc.code,
            message=exc.message,
            detail=jsonable_encoder(exc.detail),
            request_id=req_id,
        ),
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    req_id = _current_request_id(request)
    raw_detail = exc.detail
    if isinstance(raw_detail, dict):
        code = str(raw_detail.get("code") or f"HTTP_{exc.status_code}")
        message = str(raw_detail.get("message") or raw_detail.get("detail") or code)
    else:
        code = f"HTTP_{exc.status_code}"
        message = str(raw_detail) if raw_detail is not None else code
    return JSONResponse(
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
        content=_error_payload(
            code=code,
            message=message,
            detail=jsonable_encoder(raw_detail),
            request_id=req_id,
        ),
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    req_id = _current_request_id(request)
    errors = exc.errors()
    # Missing fields may cause Pydantic to echo the entire unparsed approval body.
    if isinstance(exc.body, dict) and "admin_password" in exc.body:
        errors = [{key: item[key] for key in ("loc", "msg", "type") if key in item} for item in errors]
    encoded = jsonable_encoder(errors)
    return JSONResponse(
        status_code=422,
        content=_error_payload(
            code="VALIDATION_ERROR",
            message="请求参数校验失败",
            detail=encoded,
            request_id=req_id,
        ),
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    req_id = _current_request_id(request)
    logger.exception(
        "Unhandled exception on %s %s (request_id=%s): %s",
        request.method,
        request.url.path,
        req_id,
        redact_sensitive_text(str(exc)),
    )
    return JSONResponse(
        status_code=500,
        content=_error_payload(
            code="INTERNAL_ERROR",
            message="服务内部错误",
            detail=f"服务内部错误 (request_id={req_id})",
            request_id=req_id,
        ),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register unified exception handlers on the FastAPI app."""
    app.add_exception_handler(EnvValueError, env_value_error_handler)
    app.add_exception_handler(DomainError, domain_error_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
