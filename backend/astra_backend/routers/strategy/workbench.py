"""Authenticated strategy versions, activation and backtest jobs."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from astra_backend import risk_config
from astra_backend.agent.tools_trace import build_replay_attribution, list_recent_trace_cycles
from astra_backend.audit import record as audit_record
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.parity_audit import default_parity_audit_path, load_latest_parity_audit, run_parity_audit
from astra_backend.sandbox import list_golden_scenarios, run_golden_scenario_comparison
from astra_backend.shadow_runner import (
    get_shadow_report,
    start_shadow_arm,
    start_shadow_session,
    stop_shadow_arm,
    stop_shadow_session,
)
from astra_backend.strategy_replay import ReplayRequest
from astra_backend.strategy_replay_jobs import ReplayBusy, get_replay_job, list_replay_jobs, start_replay_job
from astra_backend.strategy_workbench import (
    OnlineStrategyDraft, StrategyChanged, account_key, activate, diff_versions, effective_risk_for_account,
    freeze_draft, get_account_risk_overrides, get_version_detail, list_versions, public_version,
    rollback_to_version, save_version, set_account_risk_overrides,
)
from astra_backend.trace_store import get_trace_store

router = APIRouter(prefix="/api/v1/admin/strategy-workbench", tags=["strategy"])


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: str | None
    version_id: str = Field(min_length=1)
    account_scope: str
    reason: str = Field(default="", max_length=300)


class RollbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str
    target_version_id: str | None = None
    steps: int = Field(default=1, ge=1, le=50)
    to_default: bool = False
    expected_version: str | None = None
    reason: str = Field(default="", max_length=300)


class RiskOverridesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str | None = None
    overrides: dict[str, object]
    replace: bool = False


class ShadowStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str | None = None
    candidate_version_id: str
    initial_equity: float = Field(default=10_000.0, gt=0)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.2)
    replace: bool = True


def _compact_golden_arm(arm: dict) -> dict:
    metrics = arm.get("metrics") if isinstance(arm.get("metrics"), dict) else {}
    return {
        **arm,
        "metrics": {k: v for k, v in metrics.items() if k not in {"trades", "equity_curve"}},
    }


@router.get("")
def workbench(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {
        **list_versions(account),
        "account_scope": account,
        "account_mode": account.split(":", 2)[1],
        "replays": list_replay_jobs(),
        "shadow": get_shadow_report(account),
        "golden_scenarios": list_golden_scenarios(),
    }


@router.get("/diff")
def diff_strategy_versions(
    base: str = Query(..., min_length=1),
    target: str = Query(..., min_length=1),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return diff_versions(base, target)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/versions/{version_id}")
def version_detail(version_id: str,
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_version_detail(version_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/versions", status_code=201)
def create_version(payload: OnlineStrategyDraft,
                   x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        version = save_version(freeze_draft(payload))
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.create", "success", {"actor": actor["username"], "version_id": version["id"]})
    return public_version(version)


@router.post("/activation")
def activate_version(payload: Activation,
                     x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account != payload.account_scope:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before publishing.")
    try:
        activate(account, payload.version_id, expected=payload.expected_version,
                 actor=actor["username"], reason=payload.reason)
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.activate", "success", {"actor": actor["username"],
                 "before": payload.expected_version, "after": payload.version_id})
    return list_versions(account)


@router.post("/rollback")
def rollback_version(payload: RollbackPayload,
                     x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account != payload.account_scope:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before rolling back.")
    try:
        result = rollback_to_version(
            account,
            target_version_id=payload.target_version_id,
            steps=payload.steps,
            to_default=payload.to_default,
            expected=payload.expected_version,
            actor=actor["username"],
            reason=payload.reason,
        )
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.version.rollback", "success", {
        "actor": actor["username"],
        "before": result.get("from_version"),
        "after": result.get("to_version"),
        "steps": payload.steps,
        "to_default": payload.to_default,
    })
    return {**list_versions(account), "account_scope": account, "rollback": result}


@router.get("/risk-overrides")
def get_risk_overrides(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {
        "account_scope": account,
        "overrides": get_account_risk_overrides(account),
        "effective": effective_risk_for_account(account),
        "global_baseline": risk_config.current_values(),
    }


@router.put("/risk-overrides")
def put_risk_overrides(payload: RiskOverridesPayload,
                       x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope is not None and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before updating risk overrides.")
    try:
        updated = set_account_risk_overrides(account, payload.overrides, replace=payload.replace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.risk_overrides.update", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "keys": sorted(payload.overrides.keys()),
    })
    return {
        "account_scope": account,
        "overrides": updated,
        "effective": effective_risk_for_account(account),
    }


@router.post("/replays", status_code=202)
def create_replay(payload: ReplayRequest,
                  x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    try:
        job = start_replay_job(payload)
    except ReplayBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.replay.start", "success", {"actor": actor["username"], "job_id": job["id"],
                 "version_ids": payload.version_ids})
    return job


@router.get("/replays/{job_id}")
def replay_detail(job_id: str,
                  x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_replay_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/replays/{job_id}/attribution")
def replay_attribution(job_id: str,
                       x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return build_replay_attribution(get_replay_job(job_id))
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/golden-scenarios")
def golden_scenarios(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    return {"scenarios": list_golden_scenarios()}


@router.post("/golden-scenarios/{scenario_id}/compare")
def compare_golden_scenario(scenario_id: str,
                            x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        raw = run_golden_scenario_comparison(scenario_id)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "scenario": raw["scenario"],
        "comparison": raw["comparison"],
        "legacy": _compact_golden_arm(raw["legacy"]),
        "v2": _compact_golden_arm(raw["v2"]),
        "attribution": build_replay_attribution({
            "id": f"golden:{scenario_id}",
            "status": "completed",
            "request": {"symbols": raw["scenario"].get("symbols") or []},
            "report": {"arms": [raw["legacy"], raw["v2"]], "comparison": raw["comparison"]},
        }),
    }


@router.get("/shadow")
def shadow_status(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    account = account_key()
    return {"account_scope": account, "shadow": get_shadow_report(account)}


@router.post("/shadow/start")
def shadow_start(payload: ShadowStartPayload,
                 x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope is not None and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before starting shadow run.")
    try:
        report = start_shadow_session(
            account,
            payload.candidate_version_id,
            initial_equity=payload.initial_equity,
            risk_ratio=payload.risk_ratio,
            replace=payload.replace,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow.start", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "candidate_version_id": payload.candidate_version_id,
        "session_id": report.get("session_id"),
    })
    return {"account_scope": account, "shadow": report}


@router.post("/shadow/stop")
def shadow_stop(x_astra_session: str | None = Header(default=None, alias="X-Astra-Session")) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    report = stop_shadow_session(account)
    audit_record("strategy.shadow.stop", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "session_id": (report or {}).get("session_id"),
    })
    return {"account_scope": account, "shadow": report}


@router.get("/trace/cycles")
def trace_cycles(
    limit: int = Query(default=30, ge=1, le=200),
    strategy_version_id: str | None = Query(default=None),
    account_scope: str | None = Query(default=None),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    return {
        "cycles": list_recent_trace_cycles(
            limit=limit,
            strategy_version_id=strategy_version_id,
            account_scope=account_scope,
        ),
    }


@router.get("/trace/cycles/{cycle_id}")
def trace_cycle_detail(
    cycle_id: str,
    include_snapshot: bool = Query(default=False),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    res = get_trace_store().trace_by_cycle(cycle_id, include_snapshot=include_snapshot, include_news=True)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Trace cycle not found: {cycle_id}")
    return res


@router.get("/trace/positions/{position_uid}")
def trace_position_detail(
    position_uid: str,
    include_snapshot: bool = Query(default=False),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    res = get_trace_store().trace_by_position(position_uid, include_snapshot=include_snapshot)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Trace position not found: {position_uid}")
    return res


@router.get("/parity-audit")
def parity_audit_latest(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    return {"audit": load_latest_parity_audit()}


@router.post("/parity-audit/run")
def parity_audit_run(
    hours: float = Query(default=24.0, ge=1.0, le=168.0),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    report = run_parity_audit(lookback_hours=hours, output_path=default_parity_audit_path())
    audit_record("strategy.parity_audit.run", "success", {
        "actor": actor["username"],
        "checked_cycles": report.get("checked_cycles"),
        "intent_match_rate_pct": report.get("intent_match_rate_pct"),
        "drift_alerts_count": report.get("drift_alerts_count"),
    })
    return {"audit": report}


@router.get("/feature-graduation")
def feature_graduation_report(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.feature_graduation import evaluate_feature_graduation

    return {"graduation": evaluate_feature_graduation(run_golden=False)}


@router.post("/feature-graduation/golden-check")
def feature_graduation_golden_check(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    from astra_backend.feature_graduation import evaluate_feature_graduation

    report = evaluate_feature_graduation(run_golden=True)
    audit_record("strategy.feature_graduation.golden_check", "success", {
        "actor": actor["username"],
        "ready_count": (report.get("summary") or {}).get("ready_count", 0),
        "golden_passed": bool((report.get("golden_stress") or {}).get("passed")),
    })
    return {"graduation": report}


class PlaybookPromotePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_state: str
    weight: float | None = None
    note: str = ""
    force: bool = False


@router.get("/playbooks")
def list_playbooks_scorecard(
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.playbook_registry import compute_playbook_scorecards

    acct = account_key()
    return {"account_scope": acct, **compute_playbook_scorecards(account_key=acct)}


@router.post("/playbooks/{playbook}/promote")
def promote_or_update_playbook(
    playbook: str,
    payload: PlaybookPromotePayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    from astra_backend.playbook_registry import (
        compute_playbook_scorecards,
        evaluate_playbook_promotion_gate,
        save_playbook_override,
    )

    acct = account_key()
    try:
        gate = evaluate_playbook_promotion_gate(playbook, payload.target_state, account_key=acct)
        if not gate["allowed"] and not payload.force:
            raise HTTPException(
                status_code=400,
                detail="; ".join(gate.get("blockers") or ["Promotion empirical gate not satisfied"]),
            )
        updated = save_playbook_override(
            playbook,
            state=payload.target_state,
            weight=payload.weight,
            note=payload.note,
            actor=actor["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.playbook.update", "success", {
        "actor": actor["username"],
        "playbook": playbook,
        "target_state": payload.target_state,
        "weight": payload.weight,
        "forced": bool(payload.force and not gate["allowed"]),
    })
    return {
        "account_scope": acct,
        "updated": updated,
        **compute_playbook_scorecards(account_key=acct),
    }


class ShadowArmStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str | None = None
    candidate_version_id: str = Field(min_length=1)
    arm_id: str | None = Field(default=None, max_length=64)
    initial_equity: float = Field(default=10_000.0, gt=0)
    risk_ratio: float = Field(default=0.015, gt=0, le=0.2)


@router.post("/shadow/arms")
def shadow_arm_start(
    payload: ShadowArmStartPayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope is not None and payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before starting shadow arm.")
    try:
        arm_report = start_shadow_arm(
            account,
            payload.candidate_version_id,
            arm_id=payload.arm_id,
            initial_equity=payload.initial_equity,
            risk_ratio=payload.risk_ratio,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow_arm.start", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "candidate_version_id": payload.candidate_version_id,
        "arm_id": arm_report.get("arm_id"),
    })
    return {"account_scope": account, "arm": arm_report, "shadow": get_shadow_report(account)}


@router.post("/shadow/arms/{arm_id}/stop")
def shadow_arm_stop(
    arm_id: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    arm_report = stop_shadow_arm(account, arm_id)
    if arm_report is None:
        raise HTTPException(status_code=404, detail=f"Shadow arm not found: {arm_id}")
    audit_record("strategy.shadow_arm.stop", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "arm_id": arm_id,
    })
    return {"account_scope": account, "arm": arm_report, "shadow": get_shadow_report(account)}


@router.get("/what-if-exits")
def what_if_exits_report(
    limit: int = Query(default=100, ge=1, le=500),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    from pathlib import Path
    from astra_backend import trading_settings
    from astra_backend.evolution.what_if_exit import run_what_if_exit_lab
    from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse

    account = account_key()
    wh_path = trading_settings.config_path(Path(__file__).resolve().parents[3]).with_name("candle_warehouse.db")
    report = run_what_if_exit_lab(
        trace_store=get_trace_store(),
        warehouse=MarketReplayWarehouse(db_path=wh_path),
        account_key=account,
        limit=limit,
    )
    return {"account_scope": account, **report}


@router.get("/causal-lessons")
def causal_lessons_report(
    min_samples: int = Query(default=5, ge=1, le=50),
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    from astra_backend.evolution.causal_lessons import evaluate_all_causal_lessons
    from astra_backend.evolution.proposal_gate import load_proposal_queue

    account = account_key()
    lessons = evaluate_all_causal_lessons(
        trace_store=get_trace_store(),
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
    require_admin_header(x_astra_session=x_astra_session)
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
