"""Strategy Hub endpoints: `.astra` v1.0 inspect/import/export and local factor library."""
from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from astra_backend.audit import record as audit_record
from astra_backend.config import refresh_settings
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.editions import ALLOWED_EDITIONS, edition_public_payload
from astra_backend.strategy_hub import (
    ImportOptions,
    client_capabilities_payload,
    delete_factor_item,
    export_council_package,
    export_factor_item_package,
    export_prompt_package,
    export_strategy_version,
    fetch_remote_catalog,
    fetch_remote_package_json,
    get_builtin_features,
    import_package,
    inspect_package,
    list_factor_items,
    remote_hub_enabled,
    upsert_factor_item,
)
from astra_backend.strategy_hub.schema import RiskTierName, StyleName, TimeframeName

router = APIRouter(prefix="/api/v1/admin/strategy-hub", tags=["strategy-hub"])

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")


class PackageInspectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any]
    options: ImportOptions | None = None


class PackageImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any]
    options: ImportOptions | None = None
    origin: Literal["file", "paste", "community"] = "file"


class PackageExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["strategy", "prompt", "factor", "factor_set", "council"]
    target_id: str = Field(default="", max_length=80)
    include_prompt: bool = True
    include_council: bool = False
    include_advisory_risk: bool = False
    replay_job_id: str | None = Field(default=None, max_length=80)
    venues: list[str] | None = None
    version: str = Field(default="1.0.0", max_length=32)
    metadata: dict[str, Any] | None = None

    @field_validator("venues")
    @classmethod
    def _validate_venues(cls, items: list[str] | None) -> list[str] | None:
        if items is None:
            return None
        cleaned: list[str] = []
        for raw in items:
            v = str(raw or "").strip().lower()
            if v not in ALLOWED_EDITIONS:
                raise ValueError(f"Unsupported venue {raw!r}; expected one of {ALLOWED_EDITIONS}")
            if v not in cleaned:
                cleaned.append(v)
        return cleaned or list(ALLOWED_EDITIONS)


class FactorItemUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["factor", "factor_set"]
    item_id: str | None = Field(default=None, max_length=64)
    payload: dict[str, Any]


class RemotePackageUrlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=8, max_length=512)
    options: ImportOptions | None = None


class StarterInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=0)
    package_ids: list[str] | None = Field(default=None, max_length=12)
    apply_advisory_risk: bool = False
    enable_shadow: bool = False
    account_scope: str | None = None


@router.get("/capabilities")
def strategy_hub_capabilities(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    ed = edition_public_payload()
    return {
        **client_capabilities_payload(),
        "community_url": ed.get("community_url") or "",
        "forum_url": ed.get("forum_url") or "",
        "strict_promo_mode": bool(ed.get("strict_promo_mode")),
        "remote_enabled": remote_hub_enabled(),
    }


@router.get("/catalog")
def strategy_hub_remote_catalog(
    kind: Literal["strategy", "prompt", "factor", "factor_set", "council"] | None = Query(default=None),
    q: str | None = Query(default=None, max_length=100),
    style: StyleName | None = Query(default=None),
    timeframe: TimeframeName | None = Query(default=None),
    risk_tier: RiskTierName | None = Query(default=None),
    requires_llm: bool | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    sort: Literal["popular", "newest", "downloads", "stars"] = Query(default="popular"),
    limit: int = Query(default=24, ge=1, le=50),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return fetch_remote_catalog(
        kind=kind, q=q, sort=sort, limit=limit, offset=offset, style=style,
        timeframe=timeframe, risk_tier=risk_tier, requires_llm=requires_llm,
    )


@router.post("/inspect-url")
def strategy_hub_inspect_url(
    payload: RemotePackageUrlRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    try:
        raw_pkg = fetch_remote_package_json(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "package": raw_pkg,
        "inspection": inspect_package(raw_pkg, payload.options),
    }


@router.post("/import-url", status_code=201)
def strategy_hub_import_url(
    payload: RemotePackageUrlRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin") if isinstance(actor, dict) else "admin"
    try:
        raw_pkg = fetch_remote_package_json(payload.url)
        result = import_package(raw_pkg, payload.options, actor=actor_name, origin="community")
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(
        "strategy_hub.package.import_url",
        "success",
        {
            "actor": actor_name,
            "kind": result.get("kind"),
            "imported_id": result.get("imported_id"),
            "package_id": (result.get("source_meta") or {}).get("package_id"),
            "signature_status": (result.get("source_meta") or {}).get("signature_status"),
        },
    )
    return result


@router.post("/inspect")
def strategy_hub_inspect(
    payload: PackageInspectRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return inspect_package(payload.package, payload.options)


@router.post("/starters/install", status_code=201)
def strategy_hub_install_starters(
    payload: StarterInstallRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin") if isinstance(actor, dict) else "admin"
    from astra_backend.strategy_workbench import account_key
    account = account_key()
    if payload.enable_shadow and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="Account changed. Refresh before installing.")
    caps = client_capabilities_payload()
    starters = [p for p in (caps.get("starter_packages") or []) if isinstance(p, dict) and p.get("kind") == "strategy"]
    wanted = set(payload.package_ids or [])
    if wanted:
        starters.extend(caps.get("experimental_starters") or [])
    chosen = [p for p in starters if not wanted or str(p.get("package_id") or "") in wanted]
    if not chosen:
        raise HTTPException(status_code=404, detail="No matching starter strategy packages found")

    opts = ImportOptions(
        apply_advisory_risk=bool(payload.apply_advisory_risk),
        localize_symbols=True,
        import_embedded_prompt=True,
        import_embedded_council=False,
        reuse_existing=True,
    )
    installed: list[dict[str, Any]] = []
    for pkg in chosen:
        try:
            res = import_package(pkg, opts, actor=actor_name, origin="file")
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        installed.append({
            "package_id": pkg.get("package_id"),
            "version_id": res.get("imported_id"),
            "reused_existing": bool(res.get("reused_existing")),
            "name": (res.get("version") or {}).get("name") or (pkg.get("metadata") or {}).get("name"),
        })

    shadow_view = None
    if payload.enable_shadow and installed:
        from astra_backend.shadow_portfolio import enable_installed_shadows
        from astra_backend.strategy_workbench import StrategyChanged

        if account != account_key():
            raise HTTPException(status_code=409, detail="Account changed during import.")
        try:
            shadow_view = enable_installed_shadows(
                account, [row["version_id"] for row in installed], actor=actor_name,
                expected_revision=payload.expected_revision,
            )
        except StrategyChanged as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    audit_record(
        "strategy_hub.starters.install",
        "success",
        {
            "actor": actor_name,
            "installed_ids": [r["version_id"] for r in installed],
            "enable_shadow": bool(payload.enable_shadow),
        },
    )
    return {
        "ok": True,
        "installed": installed,
        "shadow_portfolio": shadow_view,
    }


@router.post("/import", status_code=201)
def strategy_hub_import(
    payload: PackageImportRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin") if isinstance(actor, dict) else "admin"
    try:
        result = import_package(
            payload.package,
            payload.options,
            actor=actor_name,
            origin=payload.origin,
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(
        "strategy_hub.package.import",
        "success",
        {
            "actor": actor_name,
            "kind": result.get("kind"),
            "imported_id": result.get("imported_id"),
            "package_id": (result.get("source_meta") or {}).get("package_id"),
            "origin": payload.origin,
            "signature_status": (result.get("source_meta") or {}).get("signature_status"),
        },
    )
    return result


@router.post("/export")
def strategy_hub_export(
    payload: PackageExportRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    try:
        if payload.kind == "strategy":
            if not payload.target_id.strip():
                raise ValueError("target_id (strategy version_id) is required")
            pkg = export_strategy_version(
                payload.target_id.strip(),
                include_prompt=payload.include_prompt,
                include_council=payload.include_council,
                include_advisory_risk=payload.include_advisory_risk,
                replay_job_id=payload.replay_job_id,
                metadata_overrides=payload.metadata,
                venues=payload.venues,
                version_str=payload.version,
            )
        elif payload.kind == "prompt":
            if not payload.target_id.strip():
                raise ValueError("target_id (prompt profile_id) is required")
            pkg = export_prompt_package(
                payload.target_id.strip(),
                metadata_overrides=payload.metadata,
                venues=payload.venues,
                version_str=payload.version,
            )
        elif payload.kind in {"factor", "factor_set"}:
            if not payload.target_id.strip():
                raise ValueError("target_id (factor item_id) is required")
            pkg = export_factor_item_package(
                payload.target_id.strip(),
                metadata_overrides=payload.metadata,
                venues=payload.venues,
                version_str=payload.version,
            )
        else:
            pkg = export_council_package(
                metadata_overrides=payload.metadata,
                venues=payload.venues,
                version_str=payload.version,
            )
    except ValueError as exc:
        msg = str(exc)
        status_code = 404 if "not found" in msg.lower() or "不存在" in msg else 400
        raise HTTPException(status_code=status_code, detail=msg) from exc
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(pkg.get("package_id") or "package")).strip("-")
    filename = f"{safe_slug}-v{pkg.get('version', '1.0.0')}.astra"
    return {"ok": True, "filename": filename, "package": pkg}


@router.get("/factors")
def strategy_hub_list_factors(
    kind: Literal["factor", "factor_set"] | None = Query(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    x_astra_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return {
        "builtin_features": get_builtin_features(),
        "items": list_factor_items(kind=kind),
    }


@router.post("/factors", status_code=201)
def strategy_hub_upsert_factor(
    payload: FactorItemUpsertRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin") if isinstance(actor, dict) else "admin"
    if payload.item_id is not None and not _SAFE_ID_RE.match(payload.item_id):
        raise HTTPException(status_code=400, detail="Invalid factor item_id format")
    try:
        item = upsert_factor_item(
            payload.kind,
            payload.payload,
            item_id=payload.item_id,
            actor=actor_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(
        "strategy_hub.factor.upsert",
        "success",
        {"actor": actor_name, "id": item["id"], "kind": item["kind"]},
    )
    return {"ok": True, "item": item}


@router.delete("/factors/{item_id}")
def strategy_hub_delete_factor(
    item_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin") if isinstance(actor, dict) else "admin"
    if not _SAFE_ID_RE.match(item_id):
        raise HTTPException(status_code=400, detail="Invalid factor item_id format")
    try:
        result = delete_factor_item(item_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_record(
        "strategy_hub.factor.delete",
        "success",
        {"actor": actor_name, "id": item_id, "kind": result.get("kind")},
    )
    return {"ok": True, **result}
