"""Admin memory (lessons) management routes."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException

from astra_backend.audit import record as audit_record
from astra_backend.config import refresh_settings
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.schemas import MemoryItemRequest, MemoryUpdateAllRequest

router = APIRouter(tags=["memory"])
logger = logging.getLogger(__name__)


def _memory_service_call(name: str, *args: Any, **kwargs: Any) -> Any:
    from scripts import evolution_shield as service

    try:
        return getattr(service, name)(*args, **kwargs)
    except service.MemoryVersionRequiredError as exc:
        raise HTTPException(status_code=428, detail=str(exc)) from exc
    except service.MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.MemoryCorruptError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/v1/admin/memory")
def get_admin_memory(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    payload = _memory_service_call("admin_memory_view")
    try:
        from scripts import evolution_shield as _shield

        payload["injection"] = _shield.injection_report(payload.get("structured_lessons") or [])
    except Exception as exc:
        logger.warning("Failed to compute memory injection report: %s", exc)
        payload["injection"] = {"error": str(exc)[:160]}
    return payload


@router.post("/api/v1/admin/memory/toggle/{lesson_id}")
def toggle_admin_memory_lesson(
    lesson_id: str,
    expected_version: str | None = None,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        target = _memory_service_call("toggle_lesson", lesson_id, expected_version=expected_version)
        if not target:
            raise HTTPException(status_code=404, detail="未找到指定心法条目")
        audit_record(
            "memory.lesson.toggle",
            "success",
            {"actor": actor.get("username", "admin"), "id": lesson_id, "enabled": target.get("enabled")},
        )
        return {"ok": True, "target": target, "structured_lessons": _memory_service_call("load_structured_memory")}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to toggle memory lesson %s", lesson_id)
        raise HTTPException(status_code=500, detail="心法切换失败") from exc


@router.post("/api/v1/admin/memory/reset")
def reset_admin_memory_lessons(
    expected_version: str | None = None,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    """清空心法库。"""
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    try:
        res = _memory_service_call("reset_all_lessons", expected_version=expected_version)
        audit_record("memory.reset_all", "success", {"actor": actor.get("username", "admin"), "count": len(res)})
        return {"ok": True, "message": "已清空心法库（系统不再预设任何心法）", "structured_lessons": res}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to reset memory lessons")
        raise HTTPException(status_code=500, detail="清空心法库失败") from exc


@router.post("/api/v1/admin/memory")
def add_admin_memory_item(
    payload: MemoryItemRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call(
        "admin_mutate",
        "add",
        texts=[payload.text],
        expected_version=payload.expected_version,
    )
    audit_record("memory.item.add", "success", {"actor": actor.get("username", "admin")})
    return result


@router.delete("/api/v1/admin/memory/{index}")
def delete_admin_memory_item(
    index: int,
    lesson_id: str | None = None,
    expected_version: str | None = None,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call(
        "admin_mutate",
        "delete",
        index=index,
        lesson_id=lesson_id,
        expected_version=expected_version,
    )
    audit_record("memory.item.delete", "success", {"actor": actor.get("username", "admin")})
    return result


@router.put("/api/v1/admin/memory")
def update_admin_memory_all(
    payload: MemoryUpdateAllRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    result = _memory_service_call(
        "admin_mutate",
        "replace",
        texts=payload.items,
        expected_version=payload.expected_version,
    )
    audit_record("memory.update_all", "success", {"actor": actor.get("username", "admin"), "count": len(result["items"])})
    return result
