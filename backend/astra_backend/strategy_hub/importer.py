"""Fail-closed `.astra` v1.0 package importer (always inactive candidate; zero auto-activation)."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any

from astra_backend import risk_config
from astra_backend.council_manager import import_council_config
from astra_backend.editions import get_edition, localize_prompt_example_symbols
from astra_backend.strategy_hub.compat import (
    inspect_validated_package,
    localize_prompt_payload_symbols,
    scan_for_secrets,
)
from astra_backend.strategy_hub.factor_store import list_factor_items, upsert_factor_item
from astra_backend.strategy_hub.schema import (
    AstraPackage,
    ImportOptions,
    normalize_incoming_package,
)
from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    OnlineStrategyDraft,
    QUANT_PURE_STRATEGY_MODE,
    V3_STRATEGY_MODE,
    public_version,
    save_version,
)

_logger = logging.getLogger(__name__)


def _build_source_meta(pkg: AstraPackage, inspection: dict[str, Any], *, origin: str, actor: str) -> dict[str, Any]:
    return {
        "origin": origin,
        "package_id": pkg.package_id,
        "package_version": pkg.version,
        "author": pkg.metadata.author.handle,
        "author_name": pkg.metadata.author.display_name,
        "license": pkg.metadata.license,
        "canonical_sha256": inspection["canonical_sha256"],
        "signature_status": inspection["signature_status"],
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "imported_by": str(actor or "admin")[:64],
    }


def _import_prompt_dict(prompt_payload: dict[str, Any], *, name_override: str, localize: bool) -> dict[str, Any]:
    from scripts.prompt_library import import_profile
    from scripts.prompt_schema import EXPORT_FORMAT, EXPORT_VERSION

    data = dict(prompt_payload)
    if localize:
        data, _ = localize_prompt_payload_symbols(data)
    envelope = {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "profile": data,
    }
    return import_profile(envelope, name_override=name_override.strip())


_LEGACY_COUNCIL_MODES = {
    "cio": "standard",
    "majority": "standard",
    "unanimous": "cross_examination",
    "weighted": "debate",
}


def _council_draft(council_payload: dict[str, Any]) -> dict[str, Any]:
    roles_in = council_payload.get("roles") if isinstance(council_payload.get("roles"), dict) else {}
    stripped_roles: dict[str, Any] = {}
    for rid, role in roles_in.items():
        if not isinstance(role, dict):
            continue
        cleaned = dict(role)
        cleaned["model_id"] = ""
        stripped_roles[str(rid)] = cleaned
    raw_mode = str(council_payload.get("consensus_mode") or "standard").strip().lower()
    mapped_mode = _LEGACY_COUNCIL_MODES.get(raw_mode, raw_mode)
    # 严格遵守零自动激活原则：导入的议会包默认 disabled，需操作员手动检查并启用
    return {
        "enabled": False,
        "consensus_mode": mapped_mode,
        "timeout_seconds": float(council_payload.get("timeout_seconds", 60.0)),
        "max_cycle_budget_usd": float(council_payload.get("max_cycle_budget_usd") or 0.0),
        "max_cycle_tokens": int(council_payload.get("max_cycle_tokens") or 0),
        "roles": stripped_roles,
    }


def _import_council_dict(council_payload: dict[str, Any]) -> dict[str, Any]:
    """Apply only a standalone council import. Embedded councils stay with their suite."""
    return import_council_config(_council_draft(council_payload))


def _freeze_imported_strategy_spec(
    draft: OnlineStrategyDraft,
    *,
    prompt_profile_data: dict[str, Any] | None,
    source_meta: dict[str, Any],
) -> dict[str, Any]:
    """Freeze an imported ``OnlineStrategyDraft`` without requiring an active LLM API key.

    Imported LLM strategies use ``model_mode='follow_active'`` and omit ``model_binding``
    when no LLM is currently configured. Live activation remains strictly fail-closed via
    ``strategy_workbench.activate() -> resolve_strategy_model()``.
    """
    is_discretionary = draft.mode == ONLINE_STRATEGY_MODE
    is_v3 = draft.mode == V3_STRATEGY_MODE
    is_quant_pure = draft.mode == QUANT_PURE_STRATEGY_MODE

    spec = draft.model_dump()
    if draft.entry_policy == "original":
        spec.pop("entry_policy", None)
    if draft.position_handoff == "isolate_legacy":
        spec.pop("position_handoff", None)
    if draft.counter_4h_policy is None:
        spec["counter_4h_policy"] = "strict_4h"
    if draft.wakeup_policy is None:
        spec.pop("wakeup_policy", None)
    if draft.prompt_mode is None:
        spec.pop("prompt_mode", None)

    spec["schema_version"] = draft.mode
    if is_quant_pure:
        spec["veto_mode"] = "deterministic"
        spec.pop("council_enabled", None)
        spec.pop("model_mode", None)
    else:
        if not draft.council_enabled:
            spec.pop("council_enabled", None)
        if is_v3 and draft.veto_mode == "deterministic":
            spec.pop("model_mode", None)
        else:
            spec["model_mode"] = "follow_active"

    if not draft.playbook_overrides:
        spec.pop("playbook_overrides", None)
    if not draft.allow_experimental_playbooks:
        spec.pop("allow_experimental_playbooks", None)
    if not draft.include_range_repricing:
        spec.pop("include_range_repricing", None)
    if not (is_v3 or is_quant_pure) and draft.veto_mode == "llm_veto":
        spec.pop("veto_mode", None)

    spec["name"] = draft.name.strip()
    spec["cadence_minutes"] = draft.cadence_minutes or 60
    spec["exit_policy"] = draft.exit_policy or "managed"

    if draft.hypothesis:
        spec["hypothesis"] = draft.hypothesis.strip()
    else:
        spec.pop("hypothesis", None)
    spec.pop("parent_version_id", None)

    if draft.risk_overrides:
        spec["risk_overrides"] = dict(draft.risk_overrides)
        spec["risk_snapshot"] = {**risk_config.current_values(), **spec["risk_overrides"]}
    else:
        spec.pop("risk_overrides", None)
        spec["risk_snapshot"] = dict(risk_config.current_values())

    if prompt_profile_data is not None:
        spec["prompt_profile_id"] = prompt_profile_data["id"]
        spec["prompt_snapshot"] = prompt_profile_data
        spec["prompt_override"] = str(draft.prompt_instruction or "").strip()
    elif is_discretionary:
        from scripts.prompt_library import active_profile

        base_prof = active_profile()
        spec["prompt_profile_id"] = base_prof["id"]
        spec["prompt_snapshot"] = base_prof
        spec["prompt_override"] = str(draft.prompt_instruction or "").strip()
    else:
        spec.pop("prompt_profile_id", None)
        if draft.prompt_instruction:
            spec["prompt_override"] = draft.prompt_instruction.strip()

    spec["source_meta"] = source_meta
    return spec


def import_package(
    raw_payload: dict[str, Any],
    options: ImportOptions | None = None,
    *,
    actor: str = "admin",
    origin: str = "file",
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate and import a `.astra` package into local inactive storage."""
    opts = options or ImportOptions()
    secret_findings = scan_for_secrets(raw_payload)
    if secret_findings:
        raise ValueError("Import rejected by secret scanner: " + "; ".join(secret_findings))

    pkg, origin_format = normalize_incoming_package(raw_payload)
    inspection = inspect_validated_package(pkg, origin_format=origin_format, options=opts, raw_payload=raw_payload, root=root)
    if not inspection["ok"]:
        raise ValueError("Import failed compatibility check: " + "; ".join(inspection["errors"]))

    source_meta = _build_source_meta(pkg, inspection, origin=origin, actor=actor)
    edition = get_edition()

    if pkg.kind == "prompt":
        profile = _import_prompt_dict(
            pkg.payload,
            name_override=opts.name_override or pkg.metadata.name,
            localize=opts.localize_symbols,
        )
        return {
            "ok": True,
            "kind": "prompt",
            "imported_id": profile["id"],
            "activated": False,
            "profile": profile,
            "inspection": inspection,
            "source_meta": source_meta,
        }

    if pkg.kind in {"factor", "factor_set"}:
        payload_copy = dict(pkg.payload)
        existing_id = ""
        if opts.name_override.strip():
            payload_copy["name"] = opts.name_override.strip()[:80]
        else:
            for existing in list_factor_items(kind=pkg.kind, root=root):
                if (existing.get("source_meta") or {}).get("package_id") == pkg.package_id:
                    existing_id = str(existing.get("id") or "")
                    break
        payload_copy["id"] = existing_id
        saved = upsert_factor_item(
            pkg.kind,
            payload_copy,
            item_id=existing_id or None,
            actor=actor,
            source_meta=source_meta,
            root=root,
        )
        return {
            "ok": True,
            "kind": pkg.kind,
            "imported_id": saved["id"],
            "activated": False,
            "item": saved,
            "inspection": inspection,
            "source_meta": source_meta,
        }

    if pkg.kind == "council":
        result = _import_council_dict(pkg.payload)
        return {
            "ok": True,
            "kind": "council",
            "imported_id": "council_config",
            "activated": False,
            "council": result,
            "inspection": inspection,
            "source_meta": source_meta,
        }

    # pkg.kind == "strategy"
    sp = dict(pkg.payload)
    imported_prompt: dict[str, Any] | None = None
    if opts.import_embedded_prompt and isinstance(sp.get("embedded_prompt"), dict) and sp.get("mode") != QUANT_PURE_STRATEGY_MODE:
        imported_prompt = _import_prompt_dict(
            sp["embedded_prompt"],
            name_override=f"{(opts.name_override or sp.get('name') or pkg.metadata.name)[:48]} Prompt",
            localize=opts.localize_symbols,
        )

    imported_council: dict[str, Any] | None = None
    if opts.import_embedded_council and isinstance(sp.get("embedded_council"), dict) and sp.get("mode") != QUANT_PURE_STRATEGY_MODE:
        imported_council = _council_draft(sp["embedded_council"])

    prompt_instr = sp.get("prompt_instruction")
    if isinstance(prompt_instr, str) and opts.localize_symbols and edition.venue != "okx":
        prompt_instr = localize_prompt_example_symbols(prompt_instr, edition)

    risk_overrides = dict(inspection["clamped_risk_overrides"]) if (opts.apply_advisory_risk and inspection["clamped_risk_overrides"]) else None

    draft_fields: dict[str, Any] = {
        "name": (opts.name_override.strip() or str(sp.get("name") or pkg.metadata.name))[:80],
        "mode": sp["mode"],
        "schema_version": sp.get("schema_version") or sp["mode"],
        "cadence_minutes": sp.get("cadence_minutes"),
        "exit_policy": sp.get("exit_policy"),
        "entry_policy": sp.get("entry_policy") or "original",
        "position_handoff": sp.get("position_handoff") or "isolate_legacy",
        "counter_4h_policy": sp.get("counter_4h_policy"),
        "wakeup_policy": sp.get("wakeup_policy"),
        "rules": sp.get("rules"),
        "prompt_profile_id": imported_prompt["id"] if imported_prompt else None,
        "prompt_mode": sp.get("prompt_mode"),
        "prompt_instruction": prompt_instr,
        "model_mode": "follow_active" if sp["mode"] != QUANT_PURE_STRATEGY_MODE else None,
        "hypothesis": sp.get("hypothesis") or pkg.metadata.summary or None,
        "risk_overrides": risk_overrides,
        "playbook_overrides": sp.get("playbook_overrides"),
        "allow_experimental_playbooks": bool(sp.get("allow_experimental_playbooks", False)),
        "include_range_repricing": bool(sp.get("include_range_repricing", False)),
        "dynamic_weight_enabled": bool(sp.get("dynamic_weight_enabled", False)),
        "veto_mode": sp.get("veto_mode") or "llm_veto",
        "council_enabled": bool(sp.get("council_enabled", False)),
    }
    draft = OnlineStrategyDraft.model_validate(draft_fields)
    frozen = _freeze_imported_strategy_spec(draft, prompt_profile_data=imported_prompt, source_meta=source_meta)
    if imported_council is not None:
        # A suite must never replace the live node's global council during import.
        frozen["council_draft"] = imported_council
    saved_version = save_version(frozen)
    return {
        "ok": True,
        "kind": "strategy",
        "imported_id": saved_version["id"],
        "activated": False,
        "version": public_version(saved_version),
        "imported_prompt_id": imported_prompt["id"] if imported_prompt else None,
        "imported_council": {"roles": list(imported_council["roles"]), "enabled": False} if imported_council else None,
        "inspection": inspection,
        "source_meta": source_meta,
    }
