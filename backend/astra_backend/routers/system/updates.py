"""Source/Docker revision tracking and admin stable update endpoints."""
from __future__ import annotations

import subprocess
from typing import Any

from fastapi import APIRouter, Header

from astra_backend.config import refresh_settings
from astra_backend.dependencies import (
    REPO_ROOT,
    ROOT,
    app_attr as _default_app_attr,
    require_admin_header as _default_require_admin_header,
    require_superadmin as _default_require_superadmin,
)
from astra_backend.deployment_updates import official_repository, stable_update_status, valid_commit
from astra_backend.editions import get_edition
from astra_backend.i18n import http_error, request_locale
from astra_backend.routers.system._shared import sys_attr
from astra_backend.schemas import UpdateRequest
from astra_backend.version import __version__

router = APIRouter(tags=["system"])


def _scrubbed_git_env() -> dict[str, str]:
    from astra_backend.config import env_snapshot

    secret_tokens = ("API_KEY", "SECRET", "PASSPHRASE", "PASSWORD", "TOKEN", "WEBHOOK", "PRIVATE_KEY")
    return {
        k: v for k, v in env_snapshot().items()
        if not any(tok in k.upper() for tok in secret_tokens)
    }


def git(command: list[str]) -> str:
    try:
        result = sys_attr("subprocess", subprocess).run(
            ["git", *command],
            cwd=sys_attr("ROOT", ROOT),
            text=True,
            capture_output=True,
            timeout=30,
            env=_scrubbed_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git command timed out after {exc.timeout}s") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "git command failed")
    return result.stdout.strip()


_DOCKER_REVISION_FILE = REPO_ROOT / ".astra-revision"


def running_revision() -> tuple[str, str]:
    rev_file = sys_attr("_DOCKER_REVISION_FILE", _DOCKER_REVISION_FILE)
    if rev_file.is_file():
        try:
            revision = rev_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            revision = ""
        return "docker", revision if valid_commit(revision) else ""
    try:
        revision = sys_attr("git", git)(["rev-parse", "HEAD"])
    except (OSError, RuntimeError):
        revision = ""
    return "source", revision if valid_commit(revision) else ""


_RUNNING_DEPLOYMENT, _RUNNING_COMMIT = running_revision()


def update_status(*, force: bool = False) -> dict[str, Any]:
    return stable_update_status(sys_attr("get_edition", get_edition)().venue, __version__, force=force)


def _deployment_details(status: dict[str, Any]) -> dict[str, Any]:
    repo = official_repository(sys_attr("get_edition", get_edition)().venue)
    deployment = sys_attr("_RUNNING_DEPLOYMENT", _RUNNING_DEPLOYMENT)
    commit = sys_attr("_RUNNING_COMMIT", _RUNNING_COMMIT)
    status = {
        **status,
        "deployment": deployment,
        "local": commit,
        "guide_url": f"https://github.com/{repo}/blob/main/backend/docs/STABLE_RELEASES.md",
    }
    if deployment != "source":
        return status
    if not commit:
        return {**status, "checkout_unknown": True}
    fn_git = sys_attr("app_attr", _default_app_attr)("git", sys_attr("git", git))
    try:
        status["branch"] = fn_git(["branch", "--show-current"])
        status["dirty"] = bool(fn_git(["status", "--porcelain"]))
        status["checkout_changed"] = fn_git(["rev-parse", "HEAD"]) != commit
    except (OSError, RuntimeError):
        status["checkout_unknown"] = True
    return status


@router.get("/api/v1/system/update-status")
def system_update_status() -> dict[str, Any]:
    """Public stable release summary, shared with admin checks."""
    fn_status = sys_attr("app_attr", _default_app_attr)("update_status", sys_attr("update_status", update_status))
    checked = fn_status()
    fields = ("edition", "current_version", "latest_version", "update_available", "check_ok", "checked_at", "last_success_at")
    return {"version": checked.get("current_version"), **{field: checked.get(field) for field in fields}}


@router.get("/api/v1/admin/update-status")
@router.post("/api/v1/admin/update/check")
@router.get("/api/v1/admin/update/check")
def admin_update_status(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_admin_header", _default_require_admin_header)(x_astra_admin_token, x_astra_session)
    fn_status = sys_attr("app_attr", _default_app_attr)("update_status", sys_attr("update_status", update_status))
    return _deployment_details(fn_status(force=True))


@router.post("/api/v1/admin/update")
def update_application(
    payload: UpdateRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    sys_attr("refresh_settings", refresh_settings)()
    sys_attr("require_superadmin", _default_require_superadmin)(x_astra_session)
    if payload.confirmation.strip().upper() != "UPDATE ASTRA":
        raise http_error(400, "system.update_confirm_phrase", locale=loc)
    if not payload.version or not payload.commit:
        raise http_error(409, "system.update_recheck", locale=loc)
    fn_status = sys_attr("app_attr", _default_app_attr)("update_status", sys_attr("update_status", update_status))
    status = _deployment_details(fn_status(force=True))
    if not status["check_ok"]:
        raise http_error(503, "system.update_unavailable", locale=loc)
    if not status["update_available"] or (payload.version, payload.commit) != (status["latest_version"], status["commit"]):
        raise http_error(409, "system.update_changed", locale=loc)
    if status.get("dirty") or status.get("checkout_changed") or status.get("checkout_unknown"):
        raise http_error(409, "system.update_dirty_workspace", locale=loc)
    edition = status["edition"]
    return {
        "updated": False,
        "deployment": status["deployment"],
        "edition": edition,
        "version": status["latest_version"],
        "tag": status["tag"],
        "commit": status["commit"],
        "local": status["local"],
        "guide_url": f"https://github.com/{official_repository(edition)}/blob/{status['tag']}/backend/docs/STABLE_RELEASES.md",
    }
