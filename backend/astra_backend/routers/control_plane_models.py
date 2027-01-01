"""Control plane request contracts and state projections."""
from __future__ import annotations

import logging
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field
from astra_backend import risk_config
from astra_backend.config import env_bool, env_float, env_int

logger = logging.getLogger(__name__)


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
    expected_revision: str | None = Field(default=None, max_length=64)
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

def _active_suite_id(values: dict[str, Any]) -> str:
    for suite in risk_config.SUITES:
        vals = suite.get("values") or {}
        if all(abs(float(values.get(k, -999999)) - float(v)) < 1e-9 for k, v in vals.items()):
            return str(suite["id"])
    return "custom"


def _control_plane_workbench_summary() -> dict[str, Any]:
    try:
        from astra_backend.shadow_portfolio import get_shadow_portfolio_config
        from astra_backend.shadow_runner import get_shadow_report
        from astra_backend.strategy_workbench import account_key, list_versions

        account = account_key()
        listing = list_versions(account)
        active_id = listing.get("active_version")
        active_meta = next((v for v in listing.get("versions") or [] if v.get("id") == active_id), None)
        shadow = get_shadow_report(account)
        portfolio = get_shadow_portfolio_config(account)
        selected_ids = list(portfolio.get("selected_version_ids") or [])
        return {
            "account_scope": account,
            "active_version": active_id,
            "active_strategy": active_meta,
            "previous_version": listing.get("previous_version"),
            "version_count": len(listing.get("versions") or []),
            "account_risk_overrides": listing.get("account_risk_overrides") or {},
            "shadow_status": (shadow or {}).get("status") if isinstance(shadow, dict) else None,
            "shadow_candidate_version_id": (shadow or {}).get("candidate_version_id") if isinstance(shadow, dict) else None,
            "parallel_shadow_enabled": bool(portfolio.get("enabled")),
            "shadow_selected_ids": selected_ids,
            "active_shadow_count": len(selected_ids) if portfolio.get("enabled") else 0,
            "shadow_daily_cost_usd": float(portfolio.get("daily_cost_spent_usd") or 0.0),
            "shadow_daily_budget_usd": float(portfolio.get("max_daily_cost_usd") or 5.0),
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
