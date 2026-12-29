"""Server-side full candidate cloning and effective settings inspection (Task 04)."""
from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from astra_backend import risk_config
from astra_backend.playbook_registry import effective_playbook_policy
from astra_backend.strategy_models import Rules, SuitePolicy
from astra_backend.strategy_suite import freeze_suite
from astra_backend.strategy_workbench import get_version, public_version, save_version
from astra_backend.strategy_workbench_risk import (
    _LOWER_BOUND_RISK_KEYS,
    _UPPER_BOUND_RISK_KEYS,
    _ZERO_UNLIMITED,
    _coerce_risk_overrides,
    effective_risk_for_account,
    get_account_risk_overrides,
)


class CloneCandidateRequest(BaseModel):
    """Clone an existing strategy version server-side, applying only explicitly declared overrides."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    parent_version_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80)
    hypothesis: str | None = Field(default=None, max_length=500)
    cadence_minutes: int | None = Field(default=None, ge=15, le=240)
    exit_policy: Literal["chandelier", "managed"] | None = None
    entry_policy: Literal["original", "trend_guard_v1", "dual_enhanced_v1"] | None = None
    position_handoff: Literal["isolate_legacy", "adopt_existing"] | None = None
    counter_4h_policy: Literal["llm_decides", "strict_4h"] | None = None
    veto_mode: Literal["llm_veto", "council_veto", "deterministic"] | None = None
    council_enabled: bool | None = None
    prompt_instruction: str | None = Field(default=None, max_length=8000)
    include_range_repricing: bool | None = None
    allow_experimental_playbooks: bool | None = None
    dynamic_weight_enabled: bool | None = None
    risk_overrides: dict[str, float | int] | None = None
    playbook_overrides: dict[str, Literal["ACTIVE", "CANARY", "SHADOW_ONLY", "DISABLED"]] | None = None
    rules: Rules | None = None
    suite: SuitePolicy | None = None


def clone_strategy_version(payload: CloneCandidateRequest) -> dict[str, Any]:
    """Clone a parent strategy version on the server without dropping hidden/suite fields."""
    parent = get_version(payload.parent_version_id)
    spec = copy.deepcopy(parent)
    for volatile_key in ("id", "created_at", "source_meta", "read_only_benchmark"):
        spec.pop(volatile_key, None)

    spec["name"] = payload.name.strip()
    spec["parent_version_id"] = parent["id"]
    if payload.hypothesis is not None:
        cleaned_h = payload.hypothesis.strip()
        if cleaned_h:
            spec["hypothesis"] = cleaned_h
        else:
            spec.pop("hypothesis", None)

    provided = payload.model_fields_set
    direct_fields = (
        "cadence_minutes",
        "exit_policy",
        "entry_policy",
        "position_handoff",
        "counter_4h_policy",
        "veto_mode",
        "council_enabled",
        "include_range_repricing",
        "allow_experimental_playbooks",
        "dynamic_weight_enabled",
    )
    for field_name in direct_fields:
        if field_name in provided:
            val = getattr(payload, field_name)
            if val is not None:
                spec[field_name] = val

    if "prompt_instruction" in provided:
        txt = (payload.prompt_instruction or "").strip()
        if txt:
            spec["prompt_override"] = txt
        else:
            spec.pop("prompt_override", None)

    if "playbook_overrides" in provided:
        if payload.playbook_overrides:
            spec["playbook_overrides"] = dict(payload.playbook_overrides)
        else:
            spec.pop("playbook_overrides", None)

    if "rules" in provided:
        if payload.rules is not None:
            spec["rules"] = payload.rules.model_dump()
        else:
            spec.pop("rules", None)

    if "suite" in provided and payload.suite is not None:
        payload.suite.validate_mode(str(spec.get("mode") or ""))
        spec["suite"] = payload.suite.model_dump(exclude_none=True)

    if "risk_overrides" in provided:
        if payload.risk_overrides:
            coerced = _coerce_risk_overrides(payload.risk_overrides)
            spec["risk_overrides"] = coerced
            spec["risk_snapshot"] = {**(spec.get("risk_snapshot") or risk_config.current_values()), **coerced}
        else:
            spec.pop("risk_overrides", None)

    if spec.get("mode") == "quant_pure":
        spec["veto_mode"] = "deterministic"
        spec.pop("council_enabled", None)

    if spec.get("suite"):
        spec = freeze_suite(spec)

    saved = save_version(spec)
    return public_version(saved)


def build_effective_settings_view(account: str, version_id: str) -> dict[str, Any]:
    """Return server-resolved effective risk and strategy settings for a version on an account."""
    version = get_version(version_id)
    local_baseline = dict(risk_config.current_values())
    acct_overrides = get_account_risk_overrides(account)
    effective = effective_risk_for_account(account, version)
    proposed = {**(version.get("risk_snapshot") or {}), **(version.get("risk_overrides") or {})}
    is_suite = bool(version.get("suite"))

    risk_rows: list[dict[str, Any]] = []
    for key in sorted(local_baseline.keys()):
        local_val = local_baseline[key]
        acct_val = acct_overrides.get(key)
        prop_val = proposed.get(key)
        eff_val = effective.get(key, local_val)

        if key in _ZERO_UNLIMITED and eff_val == 0:
            zero_sem = "unlimited"
        elif eff_val == 0 and key.endswith("_ENABLED"):
            zero_sem = "disabled"
        else:
            zero_sem = "value"

        if is_suite:
            if acct_val is not None and eff_val == acct_val and prop_val != acct_val:
                source = "account_override"
            elif prop_val is not None and eff_val == local_val and prop_val != local_val and (
                key in _UPPER_BOUND_RISK_KEYS or key in _LOWER_BOUND_RISK_KEYS
            ):
                source = "local_cap_clamped"
            elif prop_val is not None and eff_val == prop_val:
                source = "suite_proposed"
            else:
                source = "local_default"
        else:
            if acct_val is not None and eff_val == acct_val:
                source = "account_override"
            elif key in (version.get("risk_overrides") or {}) and eff_val == version["risk_overrides"][key]:
                source = "version_override"
            else:
                source = "local_default"

        risk_rows.append({
            "key": key,
            "local_cap": local_val,
            "account_override": acct_val,
            "suite_proposed": prop_val,
            "effective_value": eff_val,
            "source": source,
            "zero_semantics": zero_sem,
        })

    pb_policy = effective_playbook_policy(version, allow_dynamic_scorecards=False)
    return {
        "account_scope": account,
        "version_id": version["id"],
        "name": version.get("name"),
        "mode": version.get("mode"),
        "is_suite": is_suite,
        "read_only_benchmark": bool(version.get("read_only_benchmark")),
        "execution_profile": {
            "cadence_minutes": version.get("cadence_minutes"),
            "entry_policy": version.get("entry_policy") or "original",
            "exit_policy": version.get("exit_policy") or "managed",
            "veto_mode": version.get("veto_mode") or ("deterministic" if version.get("mode") == "quant_pure" else "llm_veto"),
            "position_handoff": version.get("position_handoff") or "isolate_legacy",
            "model_mode": version.get("model_mode"),
            "prompt_mode": version.get("prompt_mode"),
            "council_enabled": bool(version.get("council_enabled")),
            "routing": (version.get("suite") or {}).get("routing") if isinstance(version.get("suite"), dict) else "auto",
            "max_spread_bps": (version.get("suite") or {}).get("max_spread_bps") if isinstance(version.get("suite"), dict) else None,
        },
        "playbooks": pb_policy,
        "risk_rows": risk_rows,
    }
