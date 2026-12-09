"""Versioned trading strategies and account-scoped activation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any, Literal, Mapping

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
ONLINE_STRATEGY_MODE = "llm_portfolio_v2"
V3_STRATEGY_MODE = "candidate_portfolio_v3"
QUANT_PURE_STRATEGY_MODE = "quant_pure"
ONLINE_STRATEGY_MODES = frozenset({V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE, ONLINE_STRATEGY_MODE})
ENTRY_V2_PLAN_FIELDS = (
    "playbook", "portfolio_rank", "risk_weight_r", "execution_style",
    "schema_version", "cycle_id", "decision_intent_id", "net_rr_after_cost", "edge_cost_multiple", "breakout_level",
    "confidence_tier", "time_stop_mult", "real_entry_atr", "expected_horizon_hours",
    "candidate_id", "expected_net_edge_bps", "veto_verdict", "invalidation_rule",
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
    mode: Literal["quant", "llm", "hybrid", "llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"]
    schema_version: Literal["legacy", "llm_portfolio_v2", "candidate_portfolio_v3", "quant_pure"] | None = None
    council_enabled: bool = False
    cadence_minutes: Literal[15, 30, 60, 120, 240] | None = None
    exit_policy: Literal["chandelier", "managed"] | None = None
    entry_policy: Literal["original", "trend_guard_v1"] = "original"
    position_handoff: Literal["isolate_legacy", "adopt_existing"] = "isolate_legacy"
    counter_4h_policy: Literal["llm_decides", "strict_4h"] | None = None
    wakeup_policy: dict[str, Any] | None = None
    rules: Rules | None = None
    prompt_profile_id: str | None = Field(default=None, max_length=100)
    prompt_mode: Literal["follow_baseline", "pinned"] | None = None
    prompt_instruction: str | None = Field(default=None, max_length=4000)
    parent_version_id: str | None = Field(default=None, max_length=64)
    hypothesis: str | None = Field(default=None, max_length=500)
    risk_overrides: dict[str, Any] | None = None
    playbook_overrides: dict[str, Literal["active", "canary", "shadow_only", "disabled"]] | None = None
    allow_experimental_playbooks: bool = False
    include_range_repricing: bool = False
    veto_mode: Literal["llm_veto", "council_veto", "deterministic"] = "llm_veto"

    @model_validator(mode="after")
    def check_mode(self):
        if not self.name.strip():
            raise ValueError("A strategy name is required")
        is_discretionary = self.mode in {"llm", "llm_portfolio_v2"}
        is_candidate_v3 = self.mode in {V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE}
        if is_discretionary and self.rules is not None:
            raise ValueError("Rule conditions apply to quant, hybrid, and V3 candidate strategies")
        if self.mode in {"quant", "hybrid", QUANT_PURE_STRATEGY_MODE} and (
            self.prompt_profile_id is not None or self.prompt_instruction is not None
        ):
            raise ValueError("A discretionary prompt profile applies to LLM strategies")
        if self.entry_policy == "trend_guard_v1" and (is_discretionary or self.rules is not None):
            raise ValueError("The trend entry guard applies to the built-in S4/S5 strategy")
        if self.schema_version == "llm_portfolio_v2" and self.mode != ONLINE_STRATEGY_MODE:
            raise ValueError("PortfolioPlanV2 schema applies to llm_portfolio_v2 strategies")
        if self.schema_version in {V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE} and not is_candidate_v3:
            raise ValueError("V3 candidate schema applies to candidate_portfolio_v3 or quant_pure strategies")
        if self.counter_4h_policy is not None and not is_discretionary and not is_candidate_v3:
            raise ValueError("Counter-4H policy applies to LLM or V3 candidate strategies")
        if self.wakeup_policy is not None and not is_discretionary and not is_candidate_v3:
            raise ValueError("Wakeup policy applies to LLM or V3 candidate strategies")
        if self.risk_overrides is not None:
            _coerce_risk_overrides(self.risk_overrides)
        return self


class OnlineStrategyDraft(StrategyDraft):
    """Create candidates for online V3 Candidate Portfolio, Quant Pure, or legacy V2."""

    mode: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] = V3_STRATEGY_MODE
    schema_version: Literal["candidate_portfolio_v3", "quant_pure", "llm_portfolio_v2"] | None = None
    entry_policy: Literal["original", "trend_guard_v1"] = "original"

    @model_validator(mode="after")
    def _sync_online_fields(self):
        if self.schema_version is None:
            self.schema_version = self.mode
        elif self.schema_version != self.mode:
            raise ValueError(f"schema_version ({self.schema_version}) must match mode ({self.mode})")
        if self.mode == ONLINE_STRATEGY_MODE and self.rules is not None:
            raise ValueError("Rule conditions do not apply to llm_portfolio_v2")
        if self.mode == QUANT_PURE_STRATEGY_MODE:
            self.veto_mode = "deterministic"
            self.council_enabled = False
        return self


def _coerce_risk_overrides(values: dict[str, Any]) -> dict[str, float | int]:
    from astra_backend import risk_config

    if not isinstance(values, dict):
        raise ValueError("risk_overrides must be a mapping")
    normalized = risk_config.normalize(values)
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}
    coerced: dict[str, float | int] = {}
    for key, raw_val in normalized.items():
        meta = schema_by_key.get(key, {})
        coerced[key] = int(float(raw_val)) if meta.get("type") == "int" else float(raw_val)
    return coerced


def _path() -> Path:
    return config_path(ROOT).with_name("strategy_versions.json")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("versions", {})
    data.setdefault("active", {})
    data.setdefault("previous", {})
    data.setdefault("activation_history", {})
    data.setdefault("account_risk_overrides", {})
    return data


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


def _is_online_strategy(version: dict) -> bool:
    mode = version.get("mode")
    if mode not in ONLINE_STRATEGY_MODES:
        return False
    return version.get("schema_version", mode) == mode


def require_online_strategy(version: dict | None) -> dict:
    if not version or not _is_online_strategy(version):
        raise ValueError("Only LLM Portfolio V2, Candidate Portfolio V3, or Quant Pure versions can run online")
    return version


def online_strategy(account: str) -> dict | None:
    version = active_strategy(account)
    return require_online_strategy(version) if version is not None else None


def get_version(version_id: str) -> dict:
    version = _read(_path())["versions"].get(version_id)
    if version is None:
        raise ValueError("Strategy version not found")
    return version


def public_version(version: dict) -> dict:
    out = {key: value for key, value in version.items() if key not in {"prompt_snapshot", "prompt_override"}}
    out["read_only_benchmark"] = not _is_online_strategy(version)
    return out


def _rollback_version_ids(state: dict, account: str) -> list[str]:
    history = state["activation_history"].get(account) or []
    previous = [entry.get("from_version") for entry in reversed(history)]
    if not previous:
        previous = [state["previous"].get(account)]
    versions = state["versions"]
    return list(dict.fromkeys(
        vid for vid in previous
        if vid in versions and vid != state["active"].get(account)
        and _is_online_strategy(versions[vid])
    ))[:50]


def list_versions(account: str) -> dict:
    state = _read(_path())
    history = state["activation_history"].get(account) or []
    return {
        "active_version": state["active"].get(account),
        "previous_version": state["previous"].get(account),
        "versions": [public_version(version) for version in reversed(tuple(state["versions"].values()))],
        "activation_history": list(reversed(history[-20:])),
        "rollback_version_ids": _rollback_version_ids(state, account),
        "account_risk_overrides": dict(state["account_risk_overrides"].get(account) or {}),
    }


def _combined_prompt_text(version: dict) -> str:
    parts: list[str] = []
    snap = version.get("prompt_snapshot")
    if isinstance(snap, dict):
        sys_txt = str(snap.get("trading_system") or "").strip()
        if sys_txt:
            parts.append(f"[trading_system]\n{sys_txt}")
    ovr = str(version.get("prompt_override") or "").strip()
    if ovr:
        parts.append(f"[prompt_override]\n{ovr}")
    return "\n\n".join(parts)


def get_version_detail(version_id: str) -> dict:
    version = get_version(version_id)
    out = public_version(version)
    snap = version.get("prompt_snapshot") if isinstance(version.get("prompt_snapshot"), dict) else {}
    sys_txt = str(snap.get("trading_system") or "")
    out["prompt_override"] = str(version.get("prompt_override") or "")
    out["prompt_snapshot_summary"] = {
        "id": snap.get("id") or version.get("prompt_profile_id") or "",
        "name": snap.get("name") or "",
        "trading_system_chars": len(sys_txt),
        "trading_system_sha256": hashlib.sha256(sys_txt.encode("utf-8")).hexdigest()[:12] if sys_txt else "",
    }
    return out


def diff_versions(base_version_id: str, target_version_id: str) -> dict:
    base = get_version(base_version_id)
    target = get_version(target_version_id)
    compare_fields = (
        "name", "mode", "schema_version", "cadence_minutes", "exit_policy",
        "entry_policy", "counter_4h_policy", "council_enabled", "position_handoff",
        "model_binding", "prompt_profile_id", "prompt_mode", "wakeup_policy", "rules",
        "playbook_overrides", "allow_experimental_playbooks", "include_range_repricing", "veto_mode",
        "hypothesis", "parent_version_id",
    )
    field_diffs = [
        {"field": field, "before": base.get(field), "after": target.get(field)}
        for field in compare_fields
        if base.get(field) != target.get(field)
    ]
    base_risk = {**(base.get("risk_snapshot") or {}), **(base.get("risk_overrides") or {})}
    target_risk = {**(target.get("risk_snapshot") or {}), **(target.get("risk_overrides") or {})}
    risk_diffs = [
        {"key": key, "before": base_risk.get(key), "after": target_risk.get(key)}
        for key in sorted(set(base_risk) | set(target_risk))
        if base_risk.get(key) != target_risk.get(key)
    ]
    prompt_diff = list(difflib.unified_diff(
        _combined_prompt_text(base).splitlines(),
        _combined_prompt_text(target).splitlines(),
        fromfile=base_version_id,
        tofile=target_version_id,
        lineterm="",
    ))
    return {
        "base_version_id": base_version_id,
        "target_version_id": target_version_id,
        "field_diffs": field_diffs,
        "risk_diffs": risk_diffs,
        "prompt_diff": prompt_diff,
        "summary": {
            "field_changes": len(field_diffs),
            "risk_changes": len(risk_diffs),
            "prompt_diff_lines": len(prompt_diff),
        },
    }


def freeze_draft(draft: StrategyDraft) -> dict:
    is_discretionary = draft.mode in {"llm", "llm_portfolio_v2"}
    is_v3 = draft.mode == V3_STRATEGY_MODE
    is_quant_pure = draft.mode == QUANT_PURE_STRATEGY_MODE
    spec = draft.model_dump()
    if draft.entry_policy == "original":
        spec.pop("entry_policy")
    if draft.position_handoff == "isolate_legacy":
        spec.pop("position_handoff", None)
    if draft.mode in {ONLINE_STRATEGY_MODE, V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE} and draft.counter_4h_policy is None:
        spec["counter_4h_policy"] = "strict_4h"
    elif draft.counter_4h_policy is None:
        spec.pop("counter_4h_policy", None)
    if draft.wakeup_policy is None:
        spec.pop("wakeup_policy", None)
    if draft.prompt_mode is None:
        spec.pop("prompt_mode", None)
    if draft.mode in {ONLINE_STRATEGY_MODE, V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE}:
        spec["schema_version"] = draft.mode
    elif draft.schema_version is None:
        spec.pop("schema_version", None)
    if is_quant_pure:
        spec["veto_mode"] = "deterministic"
        spec.pop("council_enabled", None)
    elif not draft.council_enabled:
        spec.pop("council_enabled", None)
    if not draft.playbook_overrides:
        spec.pop("playbook_overrides", None)
    if not draft.allow_experimental_playbooks:
        spec.pop("allow_experimental_playbooks", None)
    if not draft.include_range_repricing:
        spec.pop("include_range_repricing", None)
    if not (is_v3 or is_quant_pure) and draft.veto_mode == "llm_veto":
        spec.pop("veto_mode", None)
    spec["name"] = draft.name.strip()
    spec["cadence_minutes"] = draft.cadence_minutes or (
        60 if draft.mode in {ONLINE_STRATEGY_MODE, V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE}
        else (15 if is_discretionary else 240)
    )
    spec["exit_policy"] = draft.exit_policy or (
        "managed" if (is_discretionary or is_v3 or is_quant_pure) else "chandelier"
    )
    needs_llm_binding = (
        draft.mode not in {"quant", QUANT_PURE_STRATEGY_MODE}
        and not (is_v3 and draft.veto_mode == "deterministic")
    )
    if needs_llm_binding:
        from astra_backend.llm_manager import get_active_llm_runtime

        try:
            runtime = get_active_llm_runtime()
        except RuntimeError as exc:
            raise ValueError("Configure a trading model before saving an LLM or hybrid version") from exc
        if not (runtime.get("model") and runtime.get("api_key")):
            raise ValueError("Configure a trading model before saving an LLM or hybrid version")
        spec["model_binding"] = {key: runtime.get(key) for key in ("model", "provider_id", "api_format",
                                                                 "reasoning_effort", "thinking_timeout")}
    parent_id = (draft.parent_version_id or "").strip()
    if parent_id:
        spec["parent_version_id"] = parent_id
    else:
        spec.pop("parent_version_id", None)
    hyp = (draft.hypothesis or "").strip()
    if hyp:
        spec["hypothesis"] = hyp
    else:
        spec.pop("hypothesis", None)
    if draft.risk_overrides:
        spec["risk_overrides"] = _coerce_risk_overrides(draft.risk_overrides)
    else:
        spec.pop("risk_overrides", None)
    if spec.get("risk_overrides") or is_discretionary or is_v3 or is_quant_pure:
        from astra_backend import risk_config

        spec["risk_snapshot"] = {**risk_config.current_values(), **(spec.get("risk_overrides") or {})}
    if is_discretionary or (is_v3 and draft.prompt_profile_id):
        from scripts.ai_brain_trader import read_prompt_override
        from scripts.prompt_library import active_profile, get_profile, resolve_profile

        profile = resolve_profile(get_profile(draft.prompt_profile_id)) if draft.prompt_profile_id else active_profile()
        spec["prompt_profile_id"] = profile["id"]
        spec["prompt_snapshot"] = profile
        spec["prompt_override"] = "\n\n".join(filter(None, (read_prompt_override(), draft.prompt_instruction)))
    return spec


def resolve_strategy_model(version: dict) -> dict:
    from astra_backend.llm_manager import get_active_llm_runtime, resolve_model_runtime

    if version.get("mode") == QUANT_PURE_STRATEGY_MODE or (
        version.get("mode") == V3_STRATEGY_MODE
        and version.get("veto_mode") == "deterministic"
        and not version.get("model_binding")
    ):
        return {}
    binding = version.get("model_binding") or {}
    if not binding:
        raise ValueError("The model bound to this strategy version is unavailable")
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
    path = _path()
    with file_lock(path):
        state = _read(path)
        count = len(state["versions"])
        version = _store_version(state, spec)
        if len(state["versions"]) != count:
            _atomic_write_json(path, state)
    return version


def _store_version(state: dict, spec: dict) -> dict:
    encoded = json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    version_id = hashlib.sha256(encoded.encode()).hexdigest()[:20]
    return state["versions"].setdefault(
        version_id, {**spec, "id": version_id, "created_at": datetime.now(timezone.utc).isoformat()}
    )


class StrategyChanged(ValueError):
    """Another operator published a strategy after the caller loaded the workbench."""


def _record_activation(
    state: dict, account: str, version_id: str, *, actor: str, reason: str, action: str,
) -> None:
    current = state["active"].get(account)
    state["previous"][account] = current
    state["active"][account] = version_id
    history = list(state["activation_history"].get(account) or [])
    history.append({
        "from_version": current,
        "to_version": version_id,
        "at": datetime.now(timezone.utc).isoformat(),
        "actor": actor,
        "reason": reason,
        "action": action,
    })
    state["activation_history"][account] = history[-50:]


def migrate_active_llm_strategy(account: str, *, expected: str, actor: str) -> dict:
    """Publish a V2 descendant of a pinned LLM version without altering its historical record."""
    path = _path()
    with file_lock(path):
        state = _read(path)
        if state["active"].get(account) != expected:
            raise StrategyChanged("The active strategy changed before migration")
        source = state["versions"].get(expected)
        if not source:
            raise ValueError("Active strategy version not found")
        if _is_online_strategy(source):
            return source
        if source.get("mode") != "llm" or not source.get("prompt_snapshot"):
            raise ValueError("Migration requires an active LLM version with a frozen prompt")
        resolve_strategy_model(source)
        spec = {k: v for k, v in source.items() if k not in {"id", "created_at", "rules", "entry_policy"}}
        if spec.get("risk_overrides"):
            spec["risk_overrides"] = _coerce_risk_overrides(spec["risk_overrides"])
        spec.update(
            name=f"{str(source['name'])[:76]} V2",
            mode=ONLINE_STRATEGY_MODE,
            schema_version=ONLINE_STRATEGY_MODE,
            parent_version_id=expected,
            counter_4h_policy=source.get("counter_4h_policy") or "llm_decides",
            position_handoff="isolate_legacy",
        )
        OnlineStrategyDraft.model_validate({k: spec[k] for k in OnlineStrategyDraft.model_fields if k in spec})
        version = _store_version(state, spec)
        _record_activation(state, account, version["id"], actor=actor,
                           reason="LLM Portfolio V2 migration", action="migrate")
        _atomic_write_json(path, state)
        return version


def activate(
    account: str,
    version_id: str | None,
    *,
    expected: str | None,
    actor: str = "",
    reason: str = "",
) -> dict:
    path = _path()
    with file_lock(path):
        state = _read(path)
        current = state["active"].get(account)
        if current != expected:
            raise StrategyChanged("The active strategy changed. Refresh before publishing.")
        if version_id is None:
            raise ValueError("Select a V2 version to publish")
        if version_id not in state["versions"]:
            raise ValueError("Strategy version not found")
        resolve_strategy_model(require_online_strategy(state["versions"][version_id]))
        changed = current != version_id
        if changed:
            _record_activation(state, account, version_id, actor=actor, reason=reason, action="activate")
            _atomic_write_json(path, state)
    return {"account": account, "from_version": current, "to_version": version_id, "changed": changed}


def rollback_to_version(
    account: str,
    target_version_id: str | None = None,
    *,
    steps: int = 1,
    to_default: bool = False,
    expected: str | None = None,
    actor: str = "",
    reason: str = "",
) -> dict:
    if to_default:
        raise ValueError("Rollback requires a saved V2 version")
    if target_version_id is None and steps < 1:
        raise ValueError("steps must be >= 1")
    path = _path()
    with file_lock(path):
        state = _read(path)
        current = state["active"].get(account)
        if current != expected:
            raise StrategyChanged("The active strategy changed. Refresh before rolling back.")
        if target_version_id is not None:
            if target_version_id not in state["versions"]:
                raise ValueError("Strategy version not found")
            resolved = target_version_id
        else:
            chain = _rollback_version_ids(state, account)
            if steps > len(chain):
                raise ValueError(f"Only {len(chain)} prior V2 version(s) available for rollback")
            resolved = chain[steps - 1]
        resolve_strategy_model(require_online_strategy(state["versions"][resolved]))
        changed = resolved != current
        if changed:
            _record_activation(state, account, resolved, actor=actor,
                               reason=reason or f"rollback(steps={steps})", action="rollback")
            _atomic_write_json(path, state)
    return {"account": account, "from_version": current, "to_version": resolved, "changed": changed}


def get_account_risk_overrides(account: str) -> dict[str, float | int]:
    state = _read(_path())
    raw = state["account_risk_overrides"].get(account) or {}
    return dict(raw) if isinstance(raw, dict) else {}


def set_account_risk_overrides(
    account: str,
    overrides: dict[str, Any],
    *,
    replace: bool = False,
) -> dict[str, float | int]:
    if not isinstance(overrides, dict):
        raise ValueError("overrides must be a mapping")
    path = _path()
    with file_lock(path):
        state = _read(path)
        current = {} if replace else dict(state["account_risk_overrides"].get(account) or {})
        pending_updates: dict[str, Any] = {}
        for key, value in overrides.items():
            if value is None:
                current.pop(key, None)
            else:
                pending_updates[key] = value
        if pending_updates:
            current.update(_coerce_risk_overrides(pending_updates))
        if current:
            state["account_risk_overrides"][account] = current
        else:
            state["account_risk_overrides"].pop(account, None)
        _atomic_write_json(path, state)
    return dict(current)


def resolve_strategy_prompt_profile(version: dict | None) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(profile, override_text)`` honoring ``prompt_mode == 'follow_baseline'``.

    Versions with ``prompt_mode == 'follow_baseline'`` track the live shipped prompt
    baseline (plus any local user edits in ``prompt_library.local.json``) so deploying
    updated prompts takes effect immediately instead of staying frozen on an old snapshot.
    Explicitly pinned/legacy versions keep their frozen ``prompt_snapshot``.
    """
    if not isinstance(version, dict):
        return None, None
    mode = str(version.get("prompt_mode") or "").strip().lower()
    if mode == "follow_baseline":
        from scripts.ai_brain_trader import read_prompt_override
        from scripts.prompt_library import active_profile, get_profile, resolve_profile

        pid = str(version.get("prompt_profile_id") or "").strip()
        try:
            profile = resolve_profile(get_profile(pid)) if pid else active_profile()
        except Exception:
            profile = active_profile()
        extra = str(version.get("prompt_instruction") or "").strip()
        override = "\n\n".join(filter(None, (read_prompt_override(), extra)))
        return profile, override
    snap = version.get("prompt_snapshot")
    if isinstance(snap, dict):
        return snap, str(version.get("prompt_override") or "")
    return None, None


def effective_risk_for_account(account: str, version: dict | None = None) -> dict[str, float | int]:
    from astra_backend import risk_config

    baseline = dict(risk_config.current_values())
    ver = version if version is not None else active_strategy(account)
    stored = (ver or {}).get("risk_overrides") or {}
    for overrides in (stored, get_account_risk_overrides(account)):
        if isinstance(overrides, dict):
            baseline.update({key: value for key, value in overrides.items() if key in baseline})
    return baseline


def _sync_risk_consumers(rc_mod: Any) -> dict[tuple[Any, str], Any]:
    """Sync module-level imported constants on active trader modules with reloaded ``rc_mod``."""
    import sys

    attr_names = (
        "PORTFOLIO_RISK_BUDGET_USDT",
        "MAX_TOTAL_EXPOSURE_USDT",
        "MAX_CONCURRENT_POSITIONS_CAP",
        "MAX_SAME_DIRECTION_POSITIONS",
        "MAX_MARGIN_EQUITY_RATIO",
        "SINGLE_ASSET_EQUITY_RATIO",
        "MAX_SINGLE_ASSET_MARGIN",
        "MIN_LEVERAGE",
        "MAX_LEVERAGE",
        "RISK_PER_TRADE_EQUITY_RATIO",
        "MAX_RISK_PER_TRADE_USDT",
        "MIN_RISK_REWARD_RATIO",
        "MAX_RISK_REWARD_RATIO",
        "MIN_ENTRY_CONFIDENCE",
        "STOP_LOSS_ATR_MULT",
        "MAX_DAILY_LOSS_USDT",
        "DAILY_LOSS_EQUITY_RATIO",
        "TIME_STOP_HOURS",
        "TIME_STOP_ATR_BAND",
        "STOP_COOLDOWN_MINUTES",
        "MAX_SCALE_IN_COUNT",
        "MIN_SCALE_IN_PROFIT_RATIO",
        "MIN_SCALE_IN_CONFIDENCE",
        "SCALE_OUT_ENABLED",
        "SCALE_OUT_RATIO",
        "SCALE_OUT_TRIGGER_ATR",
        "MAX_TAKE_PROFIT_ATR",
        "MAX_PORTFOLIO_OPEN_RISK_R",
        "MAX_CORRELATED_RISK_R",
        "COUNTER_4H_RISK_SCALE",
        "COUNTER_4H_MIN_CONFIDENCE",
        "LIMIT_ORDER_TTL_MINUTES",
        "LIMIT_ORDER_DRIFT_ATR",
    )
    module_names = (
        "scripts.ai_factor_trader",
        "ai_factor_trader",
        "scripts.ai_brain_trader",
        "ai_brain_trader",
        "scripts.trader.entry_execution",
        "trader.entry_execution",
        "scripts.trader.scale_out",
        "trader.scale_out",
        "scripts.trader.order_lifecycle",
        "trader.order_lifecycle",
        "scripts.trader.position_exit",
        "trader.position_exit",
        "scripts.order_risk",
        "order_risk",
        "astra_backend.execution.circuit_breaker",
    )
    saved: dict[tuple[Any, str], Any] = {}
    seen_mods: set[int] = set()
    for mod_name in module_names:
        mod = sys.modules.get(mod_name)
        if mod is None or id(mod) in seen_mods:
            continue
        seen_mods.add(id(mod))
        for attr in attr_names:
            if hasattr(mod, attr) and hasattr(rc_mod, attr):
                saved[(mod, attr)] = getattr(mod, attr)
                setattr(mod, attr, getattr(rc_mod, attr))
    return saved


_RISK_APPLY_LOCK = threading.RLock()

_VERSION_RISK_FIELD_MAP: tuple[tuple[str, str, type], ...] = (
    ("ASTRA_MIN_RISK_REWARD", "min_rr", float),
    ("ASTRA_MAX_RISK_REWARD", "max_rr", float),
    ("ASTRA_MAX_PORTFOLIO_OPEN_RISK_R", "max_portfolio_open_r", float),
    ("ASTRA_MAX_INITIAL_ENTRY_RISK_R", "max_initial_entry_r", float),
    ("ASTRA_MAX_MARGIN_EQUITY_RATIO", "margin_ratio", float),
    ("ASTRA_MAX_LEVERAGE", "leverage", float),
    ("ASTRA_MAX_RISK_PER_TRADE_USDT", "risk_usdt", float),
    ("ASTRA_MAX_CORRELATED_RISK_R", "max_correlated_r", float),
)


def resolve_version_risk_dict(
    base_risk: Mapping[str, Any],
    version: Mapping[str, Any] | None,
    *,
    universe_size: int = 1,
) -> tuple[dict[str, Any], float | None]:
    """Return a version-scoped copy of ``base_risk`` and optional ``risk_ratio`` override without mutating env."""
    from scripts.risk_constants import effective_max_positions

    out = dict(base_risk)
    overrides = (version or {}).get("risk_overrides")
    if not isinstance(overrides, Mapping) or not overrides:
        return out, None

    for env_key, risk_key, caster in _VERSION_RISK_FIELD_MAP:
        raw = overrides.get(env_key)
        if raw is None or raw == "":
            continue
        try:
            out[risk_key] = caster(raw)
        except (TypeError, ValueError):
            continue

    raw_cap = overrides.get("ASTRA_MAX_CONCURRENT_POSITIONS")
    raw_dir = overrides.get("ASTRA_MAX_SAME_DIRECTION_POSITIONS")
    if raw_cap is not None or raw_dir is not None:
        try:
            cap_val = int(raw_cap) if raw_cap not in (None, "") else int(out.get("max_positions") or 0)
            dir_val = int(raw_dir) if raw_dir not in (None, "") else int(out.get("max_direction") or 2)
            total, same = effective_max_positions(
                max(1, int(universe_size or 1)),
                cap=cap_val,
                same_direction_cap=dir_val,
            )
            out["max_positions"] = total
            out["max_direction"] = same
        except (TypeError, ValueError):
            pass

    ratio_override: float | None = None
    raw_ratio = overrides.get("ASTRA_RISK_PER_TRADE_RATIO")
    if raw_ratio not in (None, ""):
        try:
            ratio_override = float(raw_ratio)
        except (TypeError, ValueError):
            ratio_override = None
    return out, ratio_override


@contextmanager
def applied_strategy_risk(account: str, version: dict | None = None):
    """Apply version-level and account-level risk overrides for the duration of a cycle."""
    from astra_backend import risk_config, trading_settings
    import scripts.risk_constants as rc

    ver = version if version is not None else active_strategy(account)
    overrides: dict[str, Any] = {}
    for src in ((ver or {}).get("risk_overrides"), get_account_risk_overrides(account)):
        if isinstance(src, dict):
            for key, val in src.items():
                if key in rc.DEFAULTS and val is not None:
                    overrides[key] = val
    if not overrides:
        yield {}
        return

    with _RISK_APPLY_LOCK:
        sentinel = object()
        prev_env: dict[str, Any] = {}
        saved_attrs: dict[tuple[Any, str], Any] = {}
        pinned = set(overrides.keys())
        try:
            for key, val in overrides.items():
                prev_env[key] = os.environ.get(key, sentinel)
                os.environ[key] = str(val)
            trading_settings._PINNED_OVERRIDE_KEYS.update(pinned)
            risk_config.reload_risk_constants()
            saved_attrs = _sync_risk_consumers(rc)
            yield dict(overrides)
        finally:
            trading_settings._PINNED_OVERRIDE_KEYS.difference_update(pinned)
            for key, prev_val in prev_env.items():
                if prev_val is sentinel:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = str(prev_val)
            try:
                risk_config.reload_risk_constants()
            except Exception:
                pass
            for (mod, attr), old_val in saved_attrs.items():
                try:
                    setattr(mod, attr, old_val)
                except Exception:
                    pass
