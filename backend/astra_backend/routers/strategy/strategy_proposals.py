"""Strategy draft proposals, causal analysis and opportunity reports."""
from __future__ import annotations

import logging
from typing import Literal
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from astra_backend.strategy_workbench import OnlineStrategyDraft

router = APIRouter()


def _wb():
    from astra_backend.routers.strategy import workbench
    return workbench


class WhatIfApplyDraftPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: Literal["managed_4tier", "chandelier_4h", "tp1_be_runner", "fixed_rr_2r"]
    atr_4h_mult: float = Field(default=3.5, ge=1.0, le=8.0)


class ProposalActionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["draft", "shadow", "dismiss"]
    version: int | None = Field(default=None, ge=1)


def _create_draft_from_active(
    account: str,
    *,
    name: str,
    hypothesis: str,
    exit_policy: str | None = None,
    risk_overrides: dict | None = None,
) -> dict:
    wb = _wb()
    listing = wb.list_versions(account)
    active_id = listing.get("active_version")
    base_detail = wb.get_version_detail(active_id) if active_id else {}
    draft_mode = str(base_detail.get("mode") or "llm_portfolio_v2")
    draft_exit = exit_policy or str(base_detail.get("exit_policy") or "managed")
    if draft_exit not in ("chandelier", "managed"):
        draft_exit = "managed"
    merged_overrides = dict(base_detail.get("risk_overrides") or {})
    if isinstance(risk_overrides, dict):
        merged_overrides.update(risk_overrides)
    draft = OnlineStrategyDraft(
        name=name[:80],
        mode=draft_mode,
        cadence_minutes=int(base_detail.get("cadence_minutes") or base_detail.get("schedule_minutes") or 15),
        exit_policy=draft_exit,
        parent_version_id=str(active_id) if active_id else None,
        hypothesis=hypothesis[:400],
        risk_overrides=merged_overrides,
    )
    return wb.save_version(wb.freeze_draft(draft))


@router.get("/what-if-exits")
def what_if_exits_report(
    limit: int = Query(default=100, ge=1, le=500),
    cost_bps: float = Query(default=12.0, ge=0.0, le=100.0),
    atr_4h_mult: float = Query(default=3.5, ge=1.0, le=8.0),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    wb = _wb()
    wb.require_admin_header(x_astra_session=x_astra_session)
    from pathlib import Path
    from astra_backend import trading_settings
    from astra_backend.evolution.what_if_exit import run_what_if_exit_lab
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse

    account = wb.account_key()
    wh_path = trading_settings.config_path(Path(__file__).resolve().parents[3]).with_name("candle_warehouse.db")
    report = run_what_if_exit_lab(
        trace_store=wb.get_trace_store(),
        warehouse=MarketReplayWarehouse(db_path=wh_path),
        account_key=account,
        limit=limit,
        round_trip_cost_bps=cost_bps,
        atr_4h_mult=atr_4h_mult,
    )
    return {"account_scope": account, **report}


@router.post("/what-if-exits/apply-draft", status_code=201)
def what_if_apply_draft(
    payload: WhatIfApplyDraftPayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    wb = _wb()
    actor = wb.require_superadmin(x_astra_session)
    account = wb.account_key()
    exit_policy = "chandelier" if payload.policy == "chandelier_4h" else "managed"
    try:
        version = _create_draft_from_active(
            account,
            name=f"What-If {payload.policy}",
            hypothesis=f"Created from What-If Exit Lab ({payload.policy}, atr_4h_mult={payload.atr_4h_mult}). Never auto-activated.",
            exit_policy=exit_policy,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    wb.audit_record("strategy.what_if.apply_draft", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "policy": payload.policy,
        "draft_version_id": version["id"],
    })
    return {"ok": True, "version": wb.public_version(version)}


@router.post("/proposals/{proposal_key}/action")
def proposal_queue_action(
    proposal_key: str,
    payload: ProposalActionPayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    wb = _wb()
    actor = wb.require_superadmin(x_astra_session)
    account = wb.account_key()
    from astra_backend.evolution.proposal_gate import load_proposal_queue, update_proposal_status

    queue = load_proposal_queue()
    target = next(
        (
            item
            for item in reversed(queue.get("proposals") or [])
            if str(item.get("proposal_key") or "") == proposal_key
            and (payload.version is None or int(item.get("version") or 0) == payload.version)
        ),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_key}")

    if payload.action == "dismiss":
        updated = update_proposal_status(
            proposal_key,
            version=payload.version or int(target.get("version") or 0) or None,
            status="dismissed",
            actor=actor["username"],
        )
        wb.audit_record("strategy.proposal.dismiss", "success", {
            "actor": actor["username"],
            "proposal_key": proposal_key,
            "version": target.get("version"),
        })
        return {"ok": True, "proposal": updated}

    draft_spec = target.get("draft_spec") if isinstance(target.get("draft_spec"), dict) else {}
    draft_ver_id = str(target.get("draft_version_id") or "").strip()
    created_version = None
    if not draft_ver_id:
        try:
            created_version = _create_draft_from_active(
                account,
                name=str(draft_spec.get("name") or f"Proposal {proposal_key} v{target.get('version', 1)}"),
                hypothesis=str(
                    draft_spec.get("hypothesis")
                    or target.get("summary")
                    or f"Draft created from evolution proposal {proposal_key} v{target.get('version', 1)}"
                ),
                exit_policy=draft_spec.get("exit_policy"),
                risk_overrides=draft_spec.get("risk_overrides"),
            )
            draft_ver_id = str(created_version["id"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    shadow_arm = None
    next_status = "draft_created"
    if payload.action == "shadow":
        try:
            shadow_arm = wb.start_shadow_arm(account, draft_ver_id)
            next_status = "shadow_started"
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    updated = update_proposal_status(
        proposal_key,
        version=payload.version or int(target.get("version") or 0) or None,
        status=next_status,
        draft_version_id=draft_ver_id,
        shadow_arm_id=str(shadow_arm.get("arm_id")) if isinstance(shadow_arm, dict) and shadow_arm.get("arm_id") else None,
        actor=actor["username"],
    )
    wb.audit_record(f"strategy.proposal.{payload.action}", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "proposal_key": proposal_key,
        "version": target.get("version"),
        "draft_version_id": draft_ver_id,
        "shadow_arm_id": (shadow_arm or {}).get("arm_id") if isinstance(shadow_arm, dict) else None,
    })
    return {
        "ok": True,
        "proposal": updated,
        "version": wb.public_version(created_version) if created_version else None,
        "arm": shadow_arm,
    }


@router.get("/causal-lessons")
def causal_lessons_report(
    min_samples: int = Query(default=5, ge=1, le=50),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    wb = _wb()
    wb.require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.evolution.causal_lessons import evaluate_all_causal_lessons
    from astra_backend.evolution.proposal_gate import load_proposal_queue

    account = wb.account_key()
    lessons = evaluate_all_causal_lessons(
        trace_store=wb.get_trace_store(),
        account_key=account,
        min_samples_per_arm=min_samples,
    )
    queue = load_proposal_queue()
    return {
        "account_scope": account,
        "lessons": lessons,
        "proposal_queue": queue.get("proposals") or [],
    }


@router.get("/opportunity-funnel")
def latest_opportunity_funnel(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    _wb().require_admin_header(x_astra_session=x_astra_session)
    import json
    from pathlib import Path
    from astra_backend import trading_settings

    funnel_path = trading_settings.config_path(Path(__file__).resolve().parents[3]).with_name("opportunity_funnel_latest.json")
    if not funnel_path.is_file():
        return {"has_report": False, "funnel": [], "reevals": [], "metrics": {}}
    try:
        data = json.loads(funnel_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {"has_report": True, **data}
    except Exception as exc:
        logging.getLogger(__name__).warning("Failed to read opportunity_funnel_latest.json: %s", exc)
    return {"has_report": False, "funnel": [], "reevals": [], "metrics": {}}
