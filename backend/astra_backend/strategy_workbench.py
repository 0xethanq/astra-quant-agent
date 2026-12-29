"""Versioned trading strategies and account-scoped activation."""
from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
import json
import logging

_logger = logging.getLogger(__name__)
from pathlib import Path
from typing import Any


from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.strategy_workbench_risk import (  # noqa: F401
    _RISK_APPLY_LOCK,
    _VERSION_RISK_FIELD_MAP,
    _coerce_risk_overrides,
    _sync_risk_consumers,
    applied_strategy_risk,
    effective_risk_for_account,
    get_account_risk_overrides,
    resolve_version_risk_dict,
    set_account_risk_overrides,
)
from astra_backend.trading_settings import config_path

ROOT = Path(__file__).resolve().parents[1]
from astra_backend.strategy_models import (
    Feature as Feature,
    ENTRY_STRATEGY_FIELDS as ENTRY_STRATEGY_FIELDS,
    ONLINE_STRATEGY_MODE,
    V3_STRATEGY_MODE,
    QUANT_PURE_STRATEGY_MODE,
    ONLINE_STRATEGY_MODES,
    ENTRY_V2_PLAN_FIELDS as ENTRY_V2_PLAN_FIELDS,
    Condition as Condition,
    Rules as Rules,
    StrategyDraft,
    OnlineStrategyDraft,
)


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


def trading_strategy(version: dict | None) -> dict | None:
    """Use one model contract online, including for previously activated research engines.

    Keep the frozen version, account limits and model binding intact. Never use
    candidate rules or a veto-only request to create executable orders.
    """
    if version is None:
        return None
    require_online_strategy(version)
    return {
        **version, "mode": ONLINE_STRATEGY_MODE, "schema_version": ONLINE_STRATEGY_MODE,
        "counter_4h_policy": "llm_decides", "exit_policy": "managed",
    }


def _publishable_strategy(version: dict) -> dict:
    if version.get("mode") != ONLINE_STRATEGY_MODE:
        raise ValueError("Only AI portfolio versions can be published. Quantitative versions are research-only.")
    return require_online_strategy(version)


def online_strategy(account: str) -> dict | None:
    version = active_strategy(account)
    return require_online_strategy(version) if version is not None else None


def get_version(version_id: str) -> dict:
    version = _read(_path())["versions"].get(version_id)
    if version is None:
        raise ValueError("Strategy version not found")
    return version


def public_version(version: dict) -> dict:
    out = {key: value for key, value in version.items() if key not in {"prompt_snapshot", "prompt_override", "council_draft", "council_snapshot"}}
    if version.get("suite"):
        council = version.get("council_draft") or version.get("council_snapshot") or {}
        out["suite_summary"] = {
            "council_roles": sorted(council.get("roles") or {}),
            "risk_count": len(version.get("risk_snapshot") or {}),
            "prompt_chars": len(_combined_prompt_text(version)),
        }
    out["read_only_benchmark"] = version.get("mode") != ONLINE_STRATEGY_MODE or not _is_online_strategy(version)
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
        and versions[vid].get("mode") == ONLINE_STRATEGY_MODE and _is_online_strategy(versions[vid])
    ))[:50]


def _review_revision(state: dict, account: str) -> str:
    history = state["activation_history"].get(account) or []
    inputs = [state["active"].get(account), history[-1].get("at") if history else None,
              state["account_risk_overrides"].get(account) or {}]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _verify_publish_prompt(version: dict) -> None:
    from astra_backend.direction_review.prompt_experiment import STRATEGY_P_PROFILE_ID, verify_p_binding

    if version.get("prompt_profile_id") == STRATEGY_P_PROFILE_ID:
        profile, _ = resolve_strategy_prompt_profile(version)
        verify_p_binding(STRATEGY_P_PROFILE_ID, profile)


def _prompt_binding_status(version: dict | None) -> dict | None:
    if not version or version.get("mode") != ONLINE_STRATEGY_MODE:
        return None
    from scripts.prompt_library import active_profile
    from astra_backend.direction_review.prompt_experiment import verify_p_binding

    bound = version.get("prompt_profile_id")
    try:
        default = active_profile()["id"]
        profile, _ = resolve_strategy_prompt_profile(version)
        verify_p_binding(bound, profile)
        effective = (profile or {}).get("id")
    except (OSError, ValueError, KeyError, RuntimeError):
        return {"status": "unavailable", "bound": bound}
    status = "unavailable" if not effective or (bound and effective != bound) else (
        "different_default" if effective != default else "ok"
    )
    return {"status": status, "bound": bound, "effective": effective, "default": default}


def list_versions(account: str) -> dict:
    state = _read(_path())
    history = state["activation_history"].get(account) or []
    active_vid = state["active"].get(account)
    active_ver = state["versions"].get(active_vid) if active_vid else None
    if active_ver and _is_online_strategy(active_ver):
        active_ver = trading_strategy(active_ver)
    return {
        "active_version": active_vid,
        "review_revision": _review_revision(state, account),
        "previous_version": state["previous"].get(account),
        "versions": [public_version(version) for version in reversed(tuple(state["versions"].values()))],
        "activation_history": list(reversed(history[-20:])),
        "rollback_version_ids": _rollback_version_ids(state, account),
        "account_risk_overrides": dict(state["account_risk_overrides"].get(account) or {}),
        "active_model_status": describe_strategy_model_status(active_ver) if active_ver else None,
        "active_prompt_status": _prompt_binding_status(active_ver),
    }


def _combined_prompt_text(version: dict) -> str:
    parts: list[str] = []
    snap = version.get("prompt_snapshot")
    if isinstance(snap, dict):
        sys_txt = str(snap.get("trading_system") or "").strip()
        if sys_txt:
            parts.append(f"[trading_system]\n{sys_txt}")
    position = (version.get("suite") or {}).get("position_instruction")
    if position:
        parts.append(f"[position]\n{position}")
    ovr = str(version.get("prompt_override") or version.get("prompt_instruction") or "").strip()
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
        "model_binding", "model_mode", "prompt_profile_id", "prompt_mode", "wakeup_policy", "rules",
        "playbook_overrides", "allow_experimental_playbooks", "include_range_repricing",
        "dynamic_weight_enabled", "veto_mode",
        "hypothesis", "parent_version_id", "suite",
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
    if draft.mode == ONLINE_STRATEGY_MODE:
        spec["counter_4h_policy"] = "llm_decides"
    elif draft.mode in {V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE} and draft.counter_4h_policy is None:
        spec["counter_4h_policy"] = "strict_4h"
    elif draft.counter_4h_policy is None:
        spec.pop("counter_4h_policy", None)
    if draft.wakeup_policy is None:
        spec.pop("wakeup_policy", None)
    if draft.prompt_mode is None:
        spec.pop("prompt_mode", None)
    if draft.model_mode is None:
        if draft.mode in ONLINE_STRATEGY_MODES and not (is_quant_pure or (is_v3 and draft.veto_mode == "deterministic")):
            spec["model_mode"] = "follow_active"
        else:
            spec.pop("model_mode", None)
    if draft.mode in {ONLINE_STRATEGY_MODE, V3_STRATEGY_MODE, QUANT_PURE_STRATEGY_MODE}:
        spec["schema_version"] = draft.mode
    elif draft.schema_version is None:
        spec.pop("schema_version", None)
    if is_quant_pure:
        spec["veto_mode"] = "deterministic"
        spec.pop("council_enabled", None)
    elif not draft.council_enabled and not is_v3:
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
    if draft.mode in ONLINE_STRATEGY_MODES:
        from astra_backend.strategy_suite import freeze_suite

        return freeze_suite(spec)
    spec.pop("suite", None)
    return spec


def _has_valid_llm_runtime(runtime: Any) -> bool:
    return bool(isinstance(runtime, dict) and runtime.get("model") and runtime.get("api_key"))


def resolve_strategy_model(version: dict) -> dict:
    from astra_backend.llm_manager import get_active_llm_runtime, resolve_model_runtime

    if version.get("mode") == QUANT_PURE_STRATEGY_MODE or (
        version.get("mode") == V3_STRATEGY_MODE
        and version.get("veto_mode") == "deterministic"
        and not version.get("model_binding")
    ):
        return {}

    model_mode = str(version.get("model_mode") or "").strip().lower()
    binding = version.get("model_binding") or {}
    try:
        active_rt = get_active_llm_runtime()
    except RuntimeError:
        active_rt = {}

    if model_mode == "follow_active":
        if not _has_valid_llm_runtime(active_rt):
            raise ValueError("The model bound to this strategy version is unavailable")
        out = dict(active_rt)
        if binding.get("thinking_timeout") and not out.get("thinking_timeout"):
            out["thinking_timeout"] = binding["thinking_timeout"]
        return out

    if not binding:
        if model_mode != "pinned" and _has_valid_llm_runtime(active_rt):
            _logger.warning(
                "Strategy version %s missing model_binding; falling back to active model %s/%s",
                version.get("id"), active_rt.get("provider_id"), active_rt.get("model"),
            )
            return dict(active_rt)
        raise ValueError("The model bound to this strategy version is unavailable")

    runtime = active_rt
    if (runtime.get("model"), runtime.get("provider_id")) != (binding.get("model"), binding.get("provider_id")):
        runtime = resolve_model_runtime(binding.get("model") or "") or {}
    if runtime.get("provider_id") == binding.get("provider_id") and runtime.get("api_key"):
        return {**runtime, **binding}

    if model_mode != "pinned" and _has_valid_llm_runtime(active_rt):
        _logger.warning(
            "Strategy version %s bound model %s/%s is unavailable; falling back to active model %s/%s",
            version.get("id"),
            binding.get("provider_id"),
            binding.get("model"),
            active_rt.get("provider_id"),
            active_rt.get("model"),
        )
        return dict(active_rt)

    raise ValueError("The model bound to this strategy version is unavailable")


def describe_strategy_model_status(version: dict | None) -> dict[str, Any]:
    """Return non-secret resolution metadata for UI visibility of the active strategy model."""
    if not isinstance(version, dict):
        return {"status": "none", "model_mode": None, "bound_model": None, "effective_model": None}
    mode = str(version.get("mode") or "")
    model_mode = str(version.get("model_mode") or "").strip().lower() or None
    binding = version.get("model_binding") if isinstance(version.get("model_binding"), dict) else {}
    bound_model = str(binding.get("model") or "") or None
    if mode == QUANT_PURE_STRATEGY_MODE or (
        mode == V3_STRATEGY_MODE and version.get("veto_mode") == "deterministic" and not binding
    ):
        return {"status": "deterministic", "model_mode": model_mode, "bound_model": None, "effective_model": None}
    try:
        resolved = resolve_strategy_model(version)
    except (ValueError, RuntimeError):
        return {
            "status": "unavailable",
            "model_mode": model_mode,
            "bound_model": bound_model,
            "effective_model": None,
        }
    eff_model = str(resolved.get("model") or "") or None
    if model_mode == "follow_active":
        status = "follow_active"
    elif bound_model and eff_model and eff_model != bound_model:
        status = "fallback_active"
    else:
        status = "ok"
    return {
        "status": status,
        "model_mode": model_mode,
        "bound_model": bound_model,
        "effective_model": eff_model,
    }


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
    review: dict | None = None, idempotency_key: str | None = None,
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
        **({"review": review} if review is not None else {}),
        **({"idempotency_key": idempotency_key} if idempotency_key else {}),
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
            counter_4h_policy=source.get("counter_4h_policy") or "strict_4h",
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
    review: dict | None = None,
    idempotency_key: str | None = None,
) -> dict:
    path = _path()
    with file_lock(path):
        state = _read(path)
        current = state["active"].get(account)
        if idempotency_key:
            history = state["activation_history"].get(account) or []
            matched = next((h for h in reversed(history) if h.get("idempotency_key") == idempotency_key), None)
            if matched is not None:
                prev_review_id = (matched.get("review") or {}).get("review_id")
                req_review_id = (review or {}).get("review_id")
                if matched.get("to_version") == version_id and prev_review_id == req_review_id:
                    return {
                        "account": account,
                        "from_version": matched.get("from_version"),
                        "to_version": matched.get("to_version"),
                        "changed": False,
                        "idempotent_replay": True,
                    }
                raise StrategyChanged("Idempotency key already used with different activation intent.")
        if review is not None and (
            account_key() != account or review["revision"] != _review_revision(state, account)
            or review["account_scope"] != account or review["candidate"]["id"] != version_id
            or (review["baseline"] or {}).get("id") != current
        ):
            raise StrategyChanged("Review expired. Refresh before publishing.")
        if current != expected:
            raise StrategyChanged("The active strategy changed. Refresh before publishing.")
        if version_id is None:
            raise ValueError("Select a V2 version to publish")
        if version_id not in state["versions"]:
            raise ValueError("Strategy version not found")
        _verify_publish_prompt(state["versions"][version_id])
        resolve_strategy_model(_publishable_strategy(state["versions"][version_id]))
        changed = current != version_id
        if changed:
            _record_activation(
                state, account, version_id, actor=actor, reason=reason, action="activate",
                review=review, idempotency_key=idempotency_key,
            )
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
            _publishable_strategy(state["versions"][target_version_id])
            if target_version_id != current and target_version_id not in _rollback_version_ids(state, account):
                raise ValueError("Rollback target is outside this account's activation history")
            resolved = target_version_id
        else:
            chain = _rollback_version_ids(state, account)
            if steps > len(chain):
                raise ValueError(f"Only {len(chain)} prior V2 version(s) available for rollback")
            resolved = chain[steps - 1]
        _verify_publish_prompt(state["versions"][resolved])
        resolve_strategy_model(_publishable_strategy(state["versions"][resolved]))
        changed = resolved != current
        if changed:
            _record_activation(state, account, resolved, actor=actor,
                               reason=reason or f"rollback(steps={steps})", action="rollback")
            _atomic_write_json(path, state)
    return {"account": account, "from_version": current, "to_version": resolved, "changed": changed}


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
        except ValueError:
            from astra_backend.direction_review.prompt_experiment import STRATEGY_P_PROFILE_ID
            if pid == STRATEGY_P_PROFILE_ID:
                raise
            profile = active_profile()
        extra = str(version.get("prompt_instruction") or "").strip()
        override = "\n\n".join(filter(None, (read_prompt_override(), extra)))
        return profile, override
    snap = version.get("prompt_snapshot")
    if isinstance(snap, dict):
        return snap, str(version.get("prompt_override") or "")
    return None, None
