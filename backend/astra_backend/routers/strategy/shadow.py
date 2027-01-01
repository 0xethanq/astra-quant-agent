"""Authenticated endpoints for multi-strategy parallel shadow portfolio controls."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from astra_backend.audit import record as audit_record
from astra_backend.dependencies import require_admin_header, require_superadmin
from astra_backend.shadow_portfolio import (
    delete_shadow_arm,
    get_shadow_portfolio_view,
    reset_shadow_arm,
    toggle_shadow_portfolio,
    update_shadow_portfolio,
)
from astra_backend.shadow_runner import MAX_CONCURRENT_SHADOW_ARMS
from astra_backend.strategy_workbench import StrategyChanged, account_key

router = APIRouter(prefix="/api/v1/admin/strategy-workbench/shadow", tags=["strategy"])


class ShadowPortfolioUpdatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str = Field(min_length=1, max_length=256)
    enabled: bool | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    selected_version_ids: list[str] | None = Field(default=None, max_length=MAX_CONCURRENT_SHADOW_ARMS)
    initial_equity: float | None = Field(default=None, gt=0, le=100_000_000)
    risk_ratio: float | None = Field(default=None, gt=0, le=0.2)
    max_total_tokens_per_arm: int | None = Field(default=None, ge=10_000, le=50_000_000)
    max_cost_usd_per_arm: float | None = Field(default=None, ge=0.1, le=500.0)
    max_daily_cost_usd: float | None = Field(default=None, ge=0.1, le=500.0)


class ShadowPortfolioTogglePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str = Field(min_length=1, max_length=256)
    enabled: bool


class ShadowArmResetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_scope: str = Field(min_length=1, max_length=256)
    initial_equity: float | None = Field(default=None, gt=0, le=100_000_000)


@router.get("/portfolio")
def shadow_portfolio_get(
    window: Literal["common", "24h", "7d", "30d"] = "common",
    candidate: str | None = None,
    simulated: bool = False,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    require_admin_header(x_astra_session=x_astra_session)
    try:
        return get_shadow_portfolio_view(account_key(), window=window, candidate=candidate, simulated=simulated)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/portfolio")
def shadow_portfolio_put(
    payload: ShadowPortfolioUpdatePayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before updating shadow portfolio.")
    try:
        view = update_shadow_portfolio(
            account,
            enabled=payload.enabled,
            selected_version_ids=payload.selected_version_ids,
            expected_revision=payload.expected_revision,
            initial_equity=payload.initial_equity,
            risk_ratio=payload.risk_ratio,
            max_total_tokens_per_arm=payload.max_total_tokens_per_arm,
            max_cost_usd_per_arm=payload.max_cost_usd_per_arm,
            max_daily_cost_usd=payload.max_daily_cost_usd,
            actor=actor["username"],
        )
    except StrategyChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow_portfolio.update", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "enabled": view["portfolio"]["enabled"],
        "selected_version_ids": view["portfolio"]["selected_version_ids"],
        "max_daily_cost_usd": view["portfolio"]["max_daily_cost_usd"],
    })
    return view


@router.post("/portfolio/toggle")
def shadow_portfolio_toggle(
    payload: ShadowPortfolioTogglePayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before toggling shadow portfolio.")
    try:
        view = toggle_shadow_portfolio(account, payload.enabled, actor=actor["username"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record("strategy.shadow_portfolio.toggle", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "enabled": payload.enabled,
    })
    return view


@router.post("/arms/{arm_id}/reset")
def shadow_arm_reset_route(
    arm_id: str,
    payload: ShadowArmResetPayload,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if payload.account_scope != account:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh before resetting shadow arm.")
    try:
        arm = reset_shadow_arm(
            account,
            arm_id,
            initial_equity=payload.initial_equity,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_record("strategy.shadow_arm.reset", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "arm_id": arm_id,
    })
    return {"account_scope": account, "arm": arm, "shadow_portfolio": get_shadow_portfolio_view(account)}


@router.delete("/arms/{arm_id}")
def shadow_arm_delete_route(
    arm_id: str,
    account_scope: str,
    x_astra_session: str | None = Header(default=None, alias="X-Astra-Session"),
) -> dict:
    actor = require_superadmin(x_astra_session)
    account = account_key()
    if account_scope != account:
        raise HTTPException(status_code=409, detail="Account changed. Refresh before deleting.")
    try:
        view = delete_shadow_arm(account, arm_id, actor=actor["username"])
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit_record("strategy.shadow_arm.delete", "success", {
        "actor": actor["username"],
        "account_scope": account,
        "arm_id": arm_id,
    })
    return view
