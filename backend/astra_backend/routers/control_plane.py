"""Direct control-plane aggregation, atomic toggles, risk preview, and async jobs."""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from astra_backend import risk_config
from astra_backend.audit import record as audit_record
from astra_backend.brain.shared_signal import (
    build_shared_signal_status,
    save_shared_signal_control,
)
from astra_backend.config import env_bool, env_float, env_int, refresh_settings, resolve_order_mode, settings
from astra_backend.council.roster import seat_model_health
from astra_backend.council_manager import get_preset_suites, load_council_config, save_council_config
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.evolution_config import load_evolution_config, save_evolution_config
from astra_backend.job_runner import (
    JobAlreadyRunningError,
    UnknownJobError,
    job_catalog,
    list_job_runs,
    trigger_job_async,
)
from astra_backend.policy_snapshot import archive_current_policy
from astra_backend.i18n import http_error, request_locale
from astra_backend.settings_store import update_env
from astra_backend.time_utils import get_business_timezone_name
from astra_backend.trading_session_store import load_trading_session, save_trading_session
from scripts.ai_brain_trader import SYSTEM_PROMPT
from scripts.instrument_pool import sync_pool_leverage_caps
from scripts.prompt_library import active_profile, all_profiles, get_profile, load_library, pipeline_view, update_profile
from scripts.prompt_templates import demote_edited_base_modules
from scripts.trader.session import coverage_estimate, normalize_session, resolve_session

router = APIRouter(tags=["control_plane"])
logger = logging.getLogger(__name__)
_BJ = timezone(timedelta(hours=8))

_VALID_TOGGLE_TARGETS = {
    "trading_paused",
    "scale_out_enabled",
    "trading_session_enabled",
    "council_enabled",
    "council_role_enabled",
    "prompt_module_enabled",
    "evolution_enabled",
    "memory_lesson_enabled",
}


class QuickToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=64)
    enabled: bool
    item_id: str | None = Field(default=None, max_length=120)
    auto_snapshot: bool = True


class ControlPlaneRiskPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suite_id: str = ""
    values: dict[str, Any] = Field(default_factory=dict)


class ControlPlaneRiskSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suite_id: str = ""
    values: dict[str, Any] = Field(default_factory=dict)
    confirmation: str = ""
    auto_snapshot: bool = True
    note: str = Field(default="", max_length=160)


class CouncilRolePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    weight: float | None = Field(default=None, ge=0.05, le=1.0)
    model_id: str | None = Field(default=None, max_length=120)
    reasoning_effort: str | None = Field(default=None, max_length=32)
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    prompt: str | None = Field(default=None, max_length=20000)
    name: str | None = Field(default=None, max_length=80)
    auto_snapshot: bool = True


class ControlPlaneOrderModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_mode: str = Field(min_length=1, max_length=24)
    auto_snapshot: bool = True


class SharedSignalControlPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool | None = None
    fallback_override: Literal["", "skip", "local"] | None = None


def _safe_auto_snapshot(title: str, description: str, actor: str) -> str:
    try:
        from astra_backend.time_utils import get_business_timezone
        stamp = datetime.now(get_business_timezone()).strftime("%m%d-%H%M%S")
        entry = archive_current_policy(
            name=f"{title}-{stamp}",
            description=description[:180],
            author=actor,
        )
        return str(entry.get("package_hash") or entry.get("policy_hash") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Auto policy snapshot skipped before %s: %s", title, exc)
        return ""


def _active_suite_id(values: dict[str, Any]) -> str:
    for suite in risk_config.SUITES:
        vals = suite.get("values") or {}
        if all(abs(float(values.get(k, -999999)) - float(v)) < 1e-9 for k, v in vals.items()):
            return str(suite["id"])
    return "custom"


def _control_plane_workbench_summary() -> dict[str, Any]:
    try:
        from astra_backend.shadow_runner import get_shadow_report
        from astra_backend.strategy_workbench import account_key, list_versions

        account = account_key()
        listing = list_versions(account)
        active_id = listing.get("active_version")
        active_meta = next((v for v in listing.get("versions") or [] if v.get("id") == active_id), None)
        shadow = get_shadow_report(account)
        return {
            "account_scope": account,
            "active_version": active_id,
            "active_strategy": active_meta,
            "previous_version": listing.get("previous_version"),
            "version_count": len(listing.get("versions") or []),
            "account_risk_overrides": listing.get("account_risk_overrides") or {},
            "shadow_status": (shadow or {}).get("status") if isinstance(shadow, dict) else None,
            "shadow_candidate_version_id": (shadow or {}).get("candidate_version_id") if isinstance(shadow, dict) else None,
        }
    except Exception:
        return {}


def _execution_guardrails_summary() -> dict[str, Any]:
    ws_enabled = env_bool("ASTRA_WS_SIDECAR_ENABLED", False)
    ws_age_s: float | None = None
    ws_ok: bool | None = None
    try:
        from pathlib import Path
        import time as _time
        from astra_backend.dependencies import DATA_DIR as _DATA_DIR
        from astra_backend.metrics_collectors import collect_market_stream_health

        ms = collect_market_stream_health(Path(_DATA_DIR) / "market_stream_health.json")
        if isinstance(ms, dict) and ms.get("written_at_ms"):
            ws_age_s = round(max(0.0, _time.time() - float(ms["written_at_ms"]) / 1000.0), 1)
            ws_ok = ws_age_s <= 120.0
    except Exception as exc:
        logger.debug("WS sidecar health read skipped in control_plane: %s", exc)
    return {
        "smart_amend": {
            "enabled": env_bool("ASTRA_SMART_AMEND_ENABLED", False),
            "max_reprices": env_int("ASTRA_SMART_AMEND_MAX_REPRICES", 2),
        },
        "l2_liquidity_gate": {
            "enabled": env_bool("ASTRA_L2_LIQUIDITY_GATE_ENABLED", False),
            "max_spread_bps": env_float("ASTRA_L2_MAX_SPREAD_BPS", 12.0),
            "min_depth_coverage_ratio": env_float("ASTRA_L2_MIN_DEPTH_COVERAGE_RATIO", 2.0),
        },
        "ws_sidecar": {
            "enabled": ws_enabled,
            "proximity_pct": env_float("ASTRA_WS_WATCHDOG_PROXIMITY_PCT", 0.005),
            "age_seconds": ws_age_s,
            "healthy": ws_ok,
        },
    }


@router.get("/api/v1/admin/control-plane/shared-signal")
def get_control_plane_shared_signal(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return build_shared_signal_status(include_topology=True)


@router.patch("/api/v1/admin/control-plane/shared-signal")
def patch_control_plane_shared_signal(
    payload: SharedSignalControlPatchRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")
    if payload.paused is None and payload.fallback_override is None:
        raise HTTPException(status_code=400, detail="No shared signal control fields supplied")
    save_shared_signal_control(
        paused=payload.paused,
        fallback_override=payload.fallback_override,
        actor=actor_name,
    )
    status = build_shared_signal_status(include_topology=True)
    audit_record(
        "control_plane.shared_signal.patch",
        "success",
        {
            "actor": actor_name,
            "paused": payload.paused,
            "fallback_override": payload.fallback_override,
        },
    )
    return {"ok": True, "shared_signal": status}


@router.get("/api/v1/admin/control-plane/state")
def get_control_plane_state(
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)

    from scripts.trader.confidence_sizing import confidence_tier_plan

    r_values = risk_config.current_values()
    raw_sess = load_trading_session()
    norm_sess, sess_errs = normalize_session(raw_sess)
    sess_state = resolve_session(norm_sess)
    sess_state["errors"] = [*sess_errs, *sess_state.get("errors", [])]

    council_cfg = load_council_config()
    council_cfg["model_health"] = seat_model_health(council_cfg.get("roles"))
    council_cfg["available_suites"] = get_preset_suites()

    lib = load_library()
    prof = active_profile()
    ts_modules = [
        {
            "id": m.get("id"),
            "title": m.get("title"),
            "enabled": bool(m.get("enabled", True)),
            "locked": bool(m.get("locked", False)),
            "source": m.get("source"),
            "char_count": len(str(m.get("content") or "")),
            "preview": str(m.get("content") or "")[:200],
        }
        for m in pipeline_view(SYSTEM_PROMPT, prof, "trading_system")
        if isinstance(m, dict)
    ]

    evo_cfg = load_evolution_config()
    active_trades_count = 0
    try:
        from scripts.self_improvement_engine import load_closed_trades
        active_trades_count = len(load_closed_trades(evo_cfg.get("start_time", "2026-09-01 00:00:00")))
    except Exception:
        active_trades_count = 0

    lessons_total = 0
    lessons_enabled = 0
    try:
        from scripts import evolution_shield
        mem_view = evolution_shield.admin_memory_view()
        lessons = mem_view.get("structured_lessons") or []
        lessons_total = len(lessons)
        lessons_enabled = sum(1 for item in lessons if isinstance(item, dict) and item.get("enabled", True))
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to read memory view for control_plane: %s", exc)

    return {
        "trading_paused": bool(getattr(settings, "trading_paused", False)),
        "environment": "demo" if settings.okx_simulated else "live",
        "timezone": get_business_timezone_name(),
        "risk": {
            "active_suite_id": _active_suite_id(r_values),
            "order_mode": resolve_order_mode("limit"),
            "values": r_values,
            "process_values": risk_config.process_values(),
            "file_vs_process": risk_config.file_vs_process_diff(),
            "risk_audit": risk_config.audit_risk_consistency(r_values, order_mode=settings.order_mode),
            "confidence_tier_plan": confidence_tier_plan(r_values),
            "macro_counter_entry_confidence": (
                risk_config.macro_counter_min_confidence(r_values) if r_values["ASTRA_MACRO_COUNTER_FILTER"] else None
            ),
            "suites": risk_config.SUITES,
            "schema": risk_config.schema(),
        },
        "trading_session": {
            **norm_sess,
            "state": sess_state,
            "coverage": coverage_estimate(norm_sess),
        },
        "council": council_cfg,
        "prompt": {
            "active_profile_id": str(lib.get("active_profile_id") or prof.get("id") or ""),
            "active_profile_name": str(prof.get("name") or ""),
            "profiles_summary": [
                {
                    "id": p.get("id"),
                    "name": p.get("name"),
                    "description": p.get("description"),
                    "enabled": bool(p.get("enabled", True)),
                    "updated_at": p.get("updated_at"),
                }
                for p in all_profiles()
            ],
            "trading_system_modules": ts_modules,
        },
        "evolution": {
            **evo_cfg,
            "active_trades_count": active_trades_count,
            "lessons_enabled": lessons_enabled,
            "lessons_total": lessons_total,
        },
        "jobs": {
            "catalog": job_catalog(),
            "recent_runs": list_job_runs(15),
        },
        "strategy_workbench": _control_plane_workbench_summary(),
        "shared_signal": build_shared_signal_status(include_topology=True),
        "execution_guardrails": _execution_guardrails_summary(),
    }


@router.post("/api/v1/admin/control-plane/quick-toggle")
def control_plane_quick_toggle(
    payload: QuickToggleRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    loc = request_locale(accept_language=accept_language)
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")
    target = payload.target.strip()
    if target not in _VALID_TOGGLE_TARGETS:
        raise http_error(400, "control.unsupported_target", locale=loc, target=target)

    snapshot_hash = ""
    extra: dict[str, Any] = {}

    if target == "trading_paused":
        update_env({"ASTRA_TRADING_PAUSED": "1" if payload.enabled else "0"})
        refresh_settings()
        extra["trading_paused"] = bool(settings.trading_paused)

    elif target == "scale_out_enabled":
        if payload.auto_snapshot:
            snapshot_hash = _safe_auto_snapshot("快捷开关前", "切换分批止盈开关", actor_name)
        update_env({"ASTRA_SCALE_OUT_ENABLED": "1" if payload.enabled else "0"})
        refresh_settings()
        risk_config.reload_risk_constants()
        extra["scale_out_enabled"] = bool(payload.enabled)

    elif target == "trading_session_enabled":
        raw_sess = load_trading_session()
        norm_sess, errs = normalize_session({**raw_sess, "enabled": bool(payload.enabled)})
        if errs:
            raise HTTPException(status_code=400, detail="；".join(errs))
        save_trading_session(norm_sess)
        extra["trading_session"] = {**norm_sess, "state": resolve_session(norm_sess), "coverage": coverage_estimate(norm_sess)}

    elif target == "council_enabled":
        cfg = load_council_config()
        if payload.auto_snapshot:
            snapshot_hash = _safe_auto_snapshot("投委会开关前", f"切换投委会={payload.enabled}", actor_name)
        cfg["enabled"] = bool(payload.enabled)
        try:
            saved = save_council_config(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        extra["council_enabled"] = bool(saved.get("enabled", False))

    elif target == "council_role_enabled":
        role_id = str(payload.item_id or "").strip()
        if not role_id:
            raise http_error(400, "control.missing_seat", locale=loc)
        cfg = load_council_config()
        roles = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
        if role_id not in roles or not isinstance(roles[role_id], dict):
            raise http_error(404, "control.seat_not_found", locale=loc, role_id=role_id)
        if payload.auto_snapshot:
            snapshot_hash = _safe_auto_snapshot("席位开关前", f"{role_id}.enabled={payload.enabled}", actor_name)
        roles[role_id]["enabled"] = bool(payload.enabled)
        try:
            saved = save_council_config(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        extra["role_id"] = role_id
        extra["role_enabled"] = bool((saved.get("roles") or {}).get(role_id, {}).get("enabled", True))

    elif target == "prompt_module_enabled":
        mod_id = str(payload.item_id or "").strip()
        if not mod_id:
            raise http_error(400, "control.missing_prompt_module", locale=loc)
        lib = load_library()
        pid = str(lib.get("active_profile_id") or "")
        prof = get_profile(pid)
        mods = copy.deepcopy(pipeline_view(SYSTEM_PROMPT, prof, "trading_system"))
        idx = next((i for i, m in enumerate(mods) if isinstance(m, dict) and m.get("id") == mod_id), None)
        if idx is None:
            raise http_error(404, "control.prompt_module_not_found", locale=loc, mod_id=mod_id)
        if mods[idx].get("locked"):
            raise http_error(400, "control.locked_module", locale=loc)
        if payload.auto_snapshot:
            snapshot_hash = _safe_auto_snapshot("提示词开关前", f"模块 {mod_id}={payload.enabled}", actor_name)
        mods[idx]["enabled"] = bool(payload.enabled)
        try:
            demoted = demote_edited_base_modules(mods, SYSTEM_PROMPT, "trading_system")
            update_profile(pid, {"pipelines": {"trading_system": demoted}}, note=f"快捷切换模块 {mod_id}={payload.enabled}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        extra["profile_id"] = pid
        extra["module_id"] = mod_id

    elif target == "evolution_enabled":
        if payload.auto_snapshot:
            snapshot_hash = _safe_auto_snapshot("自进化开关前", f"evolution.enabled={payload.enabled}", actor_name)
        saved_evo = save_evolution_config({"enabled": bool(payload.enabled)})
        extra["evolution"] = saved_evo

    elif target == "memory_lesson_enabled":
        lesson_id = str(payload.item_id or "").strip()
        if not lesson_id:
            raise http_error(400, "control.missing_lesson", locale=loc)
        from scripts import evolution_shield
        view = evolution_shield.admin_memory_view()
        target_lesson = next(
            (item for item in (view.get("structured_lessons") or []) if isinstance(item, dict) and item.get("id") == lesson_id),
            None,
        )
        if not target_lesson:
            raise http_error(404, "control.lesson_not_found", locale=loc, lesson_id=lesson_id)
        if bool(target_lesson.get("enabled", True)) != bool(payload.enabled):
            if payload.auto_snapshot:
                snapshot_hash = _safe_auto_snapshot("心法开关前", f"{lesson_id}={payload.enabled}", actor_name)
            toggled = evolution_shield.toggle_lesson(lesson_id, expected_version=view.get("version"))
            extra["target"] = toggled
        else:
            extra["target"] = target_lesson

    audit_record(
        "control_plane.quick_toggle",
        "success",
        {
            "actor": actor_name,
            "target": target,
            "item_id": payload.item_id,
            "enabled": payload.enabled,
            "snapshot_hash": snapshot_hash,
        },
    )
    return {
        "ok": True,
        "target": target,
        "item_id": payload.item_id,
        "enabled": bool(payload.enabled),
        "snapshot_hash": snapshot_hash,
        **extra,
    }


@router.put("/api/v1/admin/control-plane/order-mode")
def control_plane_set_order_mode(
    payload: ControlPlaneOrderModeRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")
    loc = request_locale(accept_language=accept_language)
    mode = payload.order_mode.strip().lower()
    if mode not in {"limit", "market", "smart"}:
        raise http_error(400, "control.unsupported_order_mode", locale=loc, mode=mode)
    snapshot_hash = _safe_auto_snapshot("订单模式调整前", f"order_mode -> {mode}", actor_name) if payload.auto_snapshot else ""
    update_env({"ASTRA_ORDER_MODE": mode})
    refresh_settings()
    audit_record("control_plane.order_mode.update", "success", {"actor": actor_name, "order_mode": mode, "snapshot_hash": snapshot_hash})
    return {"ok": True, "order_mode": mode, "snapshot_hash": snapshot_hash}


@router.post("/api/v1/admin/control-plane/risk/preview")
def control_plane_risk_preview(
    payload: ControlPlaneRiskPreviewRequest,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)

    from scripts.trader.confidence_sizing import confidence_tier_plan

    before = risk_config.current_values()
    patch: dict[str, Any] = {}
    if payload.suite_id:
        try:
            patch.update(risk_config.suite_values(payload.suite_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    patch.update(payload.values)

    valid = True
    error = ""
    normalized: dict[str, float | int] = dict(before)
    try:
        norm_strs = risk_config.normalize(patch)
        for k, raw_val in norm_strs.items():
            normalized[k] = int(raw_val) if isinstance(before[k], int) else float(raw_val)
    except ValueError as exc:
        valid = False
        error = str(exc)

    high_risk = risk_config.high_risk_changes(patch)
    order_mode = risk_config.suite_order_mode(payload.suite_id) or settings.order_mode
    audit = risk_config.audit_risk_consistency(normalized, order_mode=order_mode)
    changed = [
        {"key": k, "before": before.get(k), "after": normalized.get(k)}
        for k in sorted(patch)
        if k in before and before[k] != normalized[k]
    ]
    return {
        "valid": valid,
        "error": error,
        "risk_audit": audit,
        "high_risk": high_risk,
        "high_risk_phrase": risk_config.HIGH_RISK_PHRASE if high_risk else "",
        "changed": changed,
        "preview_values": normalized,
        "confidence_tier_plan": confidence_tier_plan(normalized) if valid else [],
        "order_mode": order_mode,
        "macro_counter_entry_confidence": (
            risk_config.macro_counter_min_confidence(normalized) if normalized["ASTRA_MACRO_COUNTER_FILTER"] else None
        ),
    }


@router.post("/api/v1/admin/control-plane/risk/save")
def control_plane_risk_save(
    payload: ControlPlaneRiskSaveRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")

    merged: dict[str, Any] = {}
    if payload.suite_id:
        try:
            merged.update(risk_config.suite_values(payload.suite_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    merged.update(payload.values)
    loc = request_locale(accept_language=accept_language)
    if not merged:
        raise http_error(400, "control.no_changes", locale=loc)

    high_risk = risk_config.high_risk_changes(merged)
    if high_risk and str(payload.confirmation or "").strip().upper() != risk_config.HIGH_RISK_PHRASE:
        sep = "; " if loc == "en-US" else "；"
        detail = sep.join(
            f"{i['label']} = {i['value'] * 100 if 'RATIO' in i['key'] else i['value']:g}"
            f"{' (threshold ' if loc == 'en-US' else '（阈值 '}{i['threshold'] * 100 if 'RATIO' in i['key'] else i['threshold']:g}{')' if loc == 'en-US' else '）'}"
            for i in high_risk
        )
        raise http_error(
            400,
            "control.high_risk_confirm",
            locale=loc,
            phrase=risk_config.HIGH_RISK_PHRASE,
            detail=detail,
        )

    before = risk_config.current_values()
    try:
        env_updates = risk_config.normalize(merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    snapshot_hash = (
        _safe_auto_snapshot("风控变更前", payload.note or f"修改 {len(env_updates)} 项风控参数", actor_name)
        if payload.auto_snapshot
        else ""
    )

    suite_mode = risk_config.suite_order_mode(payload.suite_id)
    update_env({**env_updates, **({"ASTRA_ORDER_MODE": suite_mode} if suite_mode else {})})
    refresh_settings()
    risk_config.reload_risk_constants()
    try:
        cur_v = risk_config.current_values()
        sync_pool_leverage_caps(
            min_leverage=float(env_updates.get("ASTRA_MIN_LEVERAGE", cur_v.get("ASTRA_MIN_LEVERAGE", 2.0))),
            max_leverage=float(env_updates.get("ASTRA_MAX_LEVERAGE", cur_v.get("ASTRA_MAX_LEVERAGE", 5.0))),
        )
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to sync pool leverage caps: %s", exc)

    after = risk_config.current_values()
    audit_record(
        "control_plane.risk.save",
        "success",
        {
            "actor": actor_name,
            "suite": payload.suite_id or None,
            "snapshot_hash": snapshot_hash,
            "changed": {k: {"before": before.get(k), "after": float(v)} for k, v in env_updates.items()},
            "order_mode": suite_mode,
        },
    )
    return {
        "ok": True,
        "updated": sorted(env_updates.keys()),
        "values": after,
        "risk_audit": risk_config.audit_risk_consistency(after),
        "snapshot_hash": snapshot_hash,
    }


@router.patch("/api/v1/admin/control-plane/council/role/{role_id}")
def control_plane_patch_council_role(
    role_id: str,
    payload: CouncilRolePatchRequest,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
    accept_language: str | None = Header(default=None),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")
    loc = request_locale(accept_language=accept_language)

    cfg = load_council_config()
    roles = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    if role_id not in roles or not isinstance(roles[role_id], dict):
        raise http_error(404, "control.seat_not_found", locale=loc, role_id=role_id)

    snapshot_hash = (
        _safe_auto_snapshot("投委会席位调整前", f"修改席位 {role_id}", actor_name)
        if payload.auto_snapshot
        else ""
    )

    patch_fields = payload.model_dump(exclude={"auto_snapshot"}, exclude_unset=True)
    role_obj = dict(roles[role_id])
    for key, val in patch_fields.items():
        if val is not None:
            role_obj[key] = val.strip() if key in {"model_id", "name"} and isinstance(val, str) else val
    roles[role_id] = role_obj
    cfg["roles"] = roles

    try:
        saved = save_council_config(cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    audit_record(
        "control_plane.council.role.patch",
        "success",
        {"actor": actor_name, "role_id": role_id, "fields": sorted(patch_fields.keys()), "snapshot_hash": snapshot_hash},
    )
    return {
        "ok": True,
        "role_id": role_id,
        "config": saved,
        "model_health": seat_model_health(saved.get("roles")),
        "snapshot_hash": snapshot_hash,
    }


@router.post("/api/v1/admin/control-plane/jobs/{job_id}/trigger")
def control_plane_trigger_job(
    job_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    actor = require_superadmin(x_astra_session)
    actor_name = str(actor.get("username") or "admin")
    try:
        run = trigger_job_async(job_id, actor=actor_name)
    except UnknownJobError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except JobAlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "run": run}


@router.get("/api/v1/admin/control-plane/jobs/runs")
def control_plane_job_runs(
    limit: int = 20,
    x_astra_admin_token: str | None = Header(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict[str, Any]:
    refresh_settings()
    require_admin_header(x_astra_admin_token, x_astra_session)
    return {
        "jobs": job_catalog(),
        "runs": list_job_runs(limit=limit),
    }
