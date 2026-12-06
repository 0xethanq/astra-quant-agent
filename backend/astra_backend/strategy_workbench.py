"""Versioned trading strategies and account-scoped activation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.trading_settings import config_path

ROOT = Path(__file__).resolve().parents[1]
Feature = Literal[
    "close_4h", "atr_4h_pct", "rsi_4h", "ema21_4h", "ema55_4h", "ret_3d_pct", "ret_14d_pct",
    "donchian_high_60_4h", "donchian_low_60_4h", "btc_ret_14d_pct",
]
ENTRY_STRATEGY_FIELDS = ("strategy_version", "strategy_mode", "strategy_exit_policy")
ENTRY_V2_PLAN_FIELDS = (
    "playbook", "portfolio_rank", "risk_weight_r", "execution_style",
    "schema_version", "cycle_id", "net_rr_after_cost", "edge_cost_multiple",
)


class Condition(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    feature: Feature
    op: Literal[">", ">=", "<", "<="]
    value: Feature | float


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    long: list[Condition] = Field(default_factory=list, max_length=12)
    short: list[Condition] = Field(default_factory=list, max_length=12)
    stop_atr: float = Field(default=2.5, ge=1, le=5)
    trail_atr: float = Field(default=3.0, ge=1, le=6)

    @model_validator(mode="after")
    def require_direction(self):
        if not (self.long or self.short):
            raise ValueError("At least one side needs entry conditions")
        return self


class StrategyDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    mode: Literal["quant", "llm", "hybrid", "llm_portfolio_v2"]
    schema_version: Literal["legacy", "llm_portfolio_v2"] | None = None
    council_enabled: bool = False
    cadence_minutes: Literal[15, 30, 60, 120, 240] | None = None
    exit_policy: Literal["chandelier", "managed"] | None = None
    entry_policy: Literal["original", "trend_guard_v1"] = "original"
    position_handoff: Literal["isolate_legacy", "adopt_existing"] = "isolate_legacy"
    counter_4h_policy: Literal["llm_decides", "strict_4h"] | None = None
    wakeup_policy: dict[str, Any] | None = None
    rules: Rules | None = None
    prompt_profile_id: str | None = Field(default=None, max_length=100)
    prompt_instruction: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def check_mode(self):
        if not self.name.strip():
            raise ValueError("A strategy name is required")
        is_discretionary = self.mode in {"llm", "llm_portfolio_v2"}
        if is_discretionary and self.rules is not None:
            raise ValueError("Rule conditions apply to quant and hybrid strategies")
        if not is_discretionary and (self.prompt_profile_id is not None or self.prompt_instruction is not None):
            raise ValueError("A discretionary prompt profile applies to LLM strategies")
        if self.entry_policy == "trend_guard_v1" and (is_discretionary or self.rules is not None):
            raise ValueError("The trend entry guard applies to the built-in S4/S5 strategy")
        if self.schema_version == "llm_portfolio_v2" and not is_discretionary:
            raise ValueError("PortfolioPlanV2 schema applies to LLM strategies")
        if self.counter_4h_policy is not None and not is_discretionary:
            raise ValueError("Counter-4H policy applies to LLM strategies")
        if self.wakeup_policy is not None and not is_discretionary:
            raise ValueError("Wakeup policy applies to LLM strategies")
        return self


def _path() -> Path:
    return config_path(ROOT).with_name("strategy_versions.json")


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"versions": {}, "active": {}, "previous": {}}


def account_key() -> str:
    from scripts.okx_runtime import current_environment

    return current_environment().identity


def active_strategy(account: str) -> dict | None:
    state = _read(_path())
    version_id = state["active"].get(account)
    if version_id is None:
        return None
    version = state["versions"][version_id]
    StrategyDraft.model_validate({key: version[key] for key in StrategyDraft.model_fields if key in version})
    return version


def get_version(version_id: str) -> dict:
    version = _read(_path())["versions"].get(version_id)
    if version is None:
        raise ValueError("Strategy version not found")
    return version


def public_version(version: dict) -> dict:
    return {key: value for key, value in version.items() if key not in {"prompt_snapshot", "prompt_override"}}


def list_versions(account: str) -> dict:
    state = _read(_path())
    return {
        "active_version": state["active"].get(account),
        "previous_version": state["previous"].get(account),
        "versions": [public_version(version) for version in reversed(tuple(state["versions"].values()))],
    }


def freeze_draft(draft: StrategyDraft) -> dict:
    is_discretionary = draft.mode in {"llm", "llm_portfolio_v2"}
    spec = draft.model_dump()
    if draft.entry_policy == "original":
        spec.pop("entry_policy")
    if draft.position_handoff == "isolate_legacy":
        spec.pop("position_handoff", None)
    if draft.mode == "llm_portfolio_v2" and draft.counter_4h_policy is None:
        spec["counter_4h_policy"] = "llm_decides"
    elif draft.counter_4h_policy is None:
        spec.pop("counter_4h_policy", None)
    if draft.wakeup_policy is None:
        spec.pop("wakeup_policy", None)
    if draft.mode == "llm_portfolio_v2":
        spec["schema_version"] = "llm_portfolio_v2"
    elif draft.schema_version is None:
        spec.pop("schema_version", None)
    if not draft.council_enabled:
        spec.pop("council_enabled", None)
    spec["name"] = draft.name.strip()
    spec["cadence_minutes"] = draft.cadence_minutes or (15 if is_discretionary else 240)
    spec["exit_policy"] = draft.exit_policy or ("managed" if is_discretionary else "chandelier")
    if draft.mode != "quant":
        from astra_backend.llm_manager import get_active_llm_runtime

        try:
            runtime = get_active_llm_runtime()
        except RuntimeError as exc:
            raise ValueError("Configure a trading model before saving an LLM or hybrid version") from exc
        if not (runtime.get("model") and runtime.get("api_key")):
            raise ValueError("Configure a trading model before saving an LLM or hybrid version")
        spec["model_binding"] = {key: runtime.get(key) for key in ("model", "provider_id", "api_format",
                                                                 "reasoning_effort", "thinking_timeout")}
    if is_discretionary:
        from scripts.ai_brain_trader import read_prompt_override
        from scripts.prompt_library import active_profile, get_profile, resolve_profile

        profile = resolve_profile(get_profile(draft.prompt_profile_id)) if draft.prompt_profile_id else active_profile()
        spec["prompt_profile_id"] = profile["id"]
        spec["prompt_snapshot"] = profile
        spec["prompt_override"] = "\n\n".join(filter(None, (read_prompt_override(), draft.prompt_instruction)))
    return spec


def resolve_strategy_model(version: dict) -> dict:
    from astra_backend.llm_manager import get_active_llm_runtime, resolve_model_runtime

    binding = version["model_binding"]
    try:
        runtime = get_active_llm_runtime()
    except RuntimeError:
        runtime = {}
    if (runtime.get("model"), runtime.get("provider_id")) != (binding["model"], binding["provider_id"]):
        runtime = resolve_model_runtime(binding["model"]) or {}
    if runtime.get("provider_id") != binding["provider_id"] or not runtime.get("api_key"):
        raise ValueError("The model bound to this strategy version is unavailable")
    return {**runtime, **binding}


def save_version(spec: dict) -> dict:
    encoded = json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    version_id = hashlib.sha256(encoded.encode()).hexdigest()[:20]
    path = _path()
    version = {**spec, "id": version_id}
    with file_lock(path):
        state = _read(path)
        if version_id not in state["versions"]:
            state["versions"][version_id] = version
            _atomic_write_json(path, state)
    return version


class StrategyChanged(ValueError):
    """Another operator published a strategy after the caller loaded the workbench."""


def activate(account: str, version_id: str | None, *, expected: str | None) -> None:
    path = _path()
    with file_lock(path):
        state = _read(path)
        current = state["active"].get(account)
        if current != expected:
            raise StrategyChanged("The active strategy changed. Refresh before publishing.")
        if version_id is not None and version_id not in state["versions"]:
            raise ValueError("Strategy version not found")
        if current != version_id:
            state["previous"][account] = current
            state["active"][account] = version_id
            _atomic_write_json(path, state)
