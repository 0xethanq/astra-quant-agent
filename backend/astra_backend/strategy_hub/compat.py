"""Security scanner, edition/version compatibility checks, and conservative risk comparison."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from astra_backend import risk_config
from astra_backend.strategy_workbench_risk import capped_value, tighten_confidence_tiers
from astra_backend.trading_settings import config_path
from astra_backend.editions import get_edition, localize_prompt_example_symbols
from astra_backend.playbook_registry import PLAYBOOK_CATALOG
from astra_backend.strategy_hub.schema import (
    AstraPackage,
    ImportOptions,
    PACKAGE_FORMAT,
    SUPPORTED_FEATURES,
    _SLUG_RE,
    compute_canonical_sha256,
    normalize_incoming_package,
    signature_message,
)
from astra_backend.version import get_version

_logger = logging.getLogger(__name__)

_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_prefix", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE)),
    ("private_key_block", re.compile(r"-----BEGIN\s+[A-Z ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)

_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "passphrase",
    "password",
    "credential",
    "private_key",
    "webhook",
    "model_binding",
    "risk_snapshot",
    "account_scope",
)

def _parse_semver_tuple(raw: str) -> tuple[int, int, int]:
    cleaned = str(raw or "0.0.0").strip().lstrip("v").split("-", 1)[0]
    parts = cleaned.split(".")
    nums: list[int] = []
    for idx in range(3):
        try:
            nums.append(int(parts[idx]))
        except (IndexError, ValueError):
            nums.append(0)
    return (nums[0], nums[1], nums[2])


def scan_for_secrets(obj: Any, *, path: str = "$") -> list[str]:
    """Fail-closed recursive scanner for forbidden secret keys or credential patterns."""
    findings: list[str] = []
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            k_str = str(key)
            k_low = k_str.lower()
            child_path = f"{path}.{k_str}"
            if any(sub in k_low for sub in _FORBIDDEN_KEY_SUBSTRINGS):
                findings.append(f"Forbidden sensitive key at {child_path}")
                continue
            findings.extend(scan_for_secrets(value, path=child_path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            findings.extend(scan_for_secrets(item, path=f"{path}[{idx}]"))
    elif isinstance(obj, str):
        for label, pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(obj):
                findings.append(f"Potential secret ({label}) detected at {path}")
    return findings


def _extract_rules_features(rules: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(rules, Mapping):
        return []
    found: list[str] = []
    for side in ("long", "short"):
        for cond in rules.get(side) or ():
            if not isinstance(cond, Mapping):
                continue
            feat = str(cond.get("feature") or "").strip()
            if feat and feat not in found:
                found.append(feat)
            val = cond.get("value")
            if isinstance(val, str) and val not in found:
                found.append(val)
    return found


def _extract_conditions_features(conditions: list[dict[str, Any]] | None) -> list[str]:
    found: list[str] = []
    for cond in conditions or ():
        if not isinstance(cond, Mapping):
            continue
        feat = str(cond.get("feature") or "").strip()
        if feat and feat not in found:
            found.append(feat)
        val = cond.get("value")
        if isinstance(val, str) and val not in found:
            found.append(val)
    return found


def _collect_prompt_texts(prompt_payload: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(prompt_payload, Mapping):
        return []
    texts: list[str] = []
    for key in ("trading_system", "trading_user", "evolution_system", "evolution_user"):
        val = str(prompt_payload.get(key) or "").strip()
        if val:
            texts.append(val)
    pipelines = prompt_payload.get("pipelines")
    if isinstance(pipelines, Mapping):
        for mods in pipelines.values():
            if not isinstance(mods, list):
                continue
            for mod in mods:
                if isinstance(mod, Mapping):
                    content = str(mod.get("content") or "").strip()
                    if content:
                        texts.append(content)
    return texts


def localize_prompt_payload_symbols(prompt_payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Localize OKX example symbols inside a prompt payload to the active edition's format."""
    edition = get_edition()
    if edition.venue == "okx":
        return prompt_payload, 0

    changes = 0
    localized = dict(prompt_payload)
    for key in ("trading_system", "trading_user", "evolution_system", "evolution_user"):
        orig = str(localized.get(key) or "")
        if not orig:
            continue
        new_val = localize_prompt_example_symbols(orig, edition)
        if new_val != orig:
            changes += 1
            localized[key] = new_val

    pipelines = localized.get("pipelines")
    if isinstance(pipelines, dict):
        new_pipelines: dict[str, list[dict[str, Any]]] = {}
        for pipe_key, mods in pipelines.items():
            if not isinstance(mods, list):
                continue
            new_mods: list[dict[str, Any]] = []
            for mod in mods:
                if not isinstance(mod, dict):
                    continue
                mod_copy = dict(mod)
                orig_c = str(mod_copy.get("content") or "")
                if orig_c:
                    new_c = localize_prompt_example_symbols(orig_c, edition)
                    if new_c != orig_c:
                        changes += 1
                        mod_copy["content"] = new_c
                new_mods.append(mod_copy)
            new_pipelines[pipe_key] = new_mods
        localized["pipelines"] = new_pipelines
    return localized, changes


def compare_advisory_risk(advisory_risk: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, float | int], list[str]]:
    """Compare package advisory risk overrides against local baseline & high-risk limits.

    Imported packages may NEVER relax a local safety cap. When an advisory value is more
    aggressive than the operator's current setting or ``HIGH_RISK_LIMITS``, it is clamped
    back to the safer local value and flagged for transparent operator review.
    """
    if not isinstance(advisory_risk, Mapping) or not advisory_risk:
        return [], {}, []

    errors: list[str] = []
    try:
        normalized = risk_config.normalize(dict(advisory_risk))
    except ValueError as exc:
        try:
            risk_config.normalize({})
        except ValueError as local_error:
            return [], {}, [f"Check local risk settings before importing this suite: {local_error}"]
        return [], {}, [f"Invalid advisory_risk parameter: {exc}"]

    local_values = risk_config.current_values()
    schema_by_key = {p["key"]: p for p in risk_config.schema().get("params") or []}
    high_limits = risk_config.HIGH_RISK_LIMITS

    diff_rows: list[dict[str, Any]] = []
    clamped: dict[str, float | int] = {}

    for key, raw_val in normalized.items():
        meta = schema_by_key.get(key, {})
        caster = int if meta.get("type") == "int" else float
        proposed = caster(float(raw_val))
        local_val = local_values.get(key)
        clamped_val = proposed
        exceeds_local_cap = False
        reason = ""

        if local_val is not None:
            local_num = float(local_val)
            prop_num = float(proposed)
            bounded = capped_value(key, prop_num, local_num)
            if bounded != prop_num:
                clamped_val = caster(bounded)
                exceeds_local_cap = True
                reason = "exceeds_local_upper_cap" if prop_num > local_num or not prop_num else "below_local_lower_floor"

        if key in high_limits and float(clamped_val) >= float(high_limits[key]):
            exceeds_local_cap = True
            reason = reason or "exceeds_high_risk_threshold"
            if local_val is not None and float(local_val) < float(high_limits[key]):
                clamped_val = caster(float(local_val))

        clamped[key] = clamped_val
        diff_rows.append({
            "key": key,
            "label": str(meta.get("label") or key),
            "local_current": local_val,
            "package_advisory": proposed,
            "clamped_value": clamped_val,
            "exceeds_local_cap": exceeds_local_cap,
            "reason": reason,
        })
    tighten_confidence_tiers(clamped)
    for row in diff_rows:
        if row["clamped_value"] != clamped[row["key"]]:
            row.update(clamped_value=clamped[row["key"]], exceeds_local_cap=True, reason="confidence_tier_floor")
    try:
        risk_config.normalize(clamped)
    except ValueError as exc:
        errors.append(f"Invalid risk settings after applying local caps: {exc}")
    return diff_rows, clamped, errors


def _validate_prompt_profile_compat(prompt_payload: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        from scripts.prompt_library import validate_profile

        check = validate_profile(dict(prompt_payload))
        if not check.get("valid"):
            for err in check.get("errors") or ():
                errors.append(f"Prompt validation error: {err}")
        for warn in check.get("warnings") or ():
            warnings.append(str(warn))
    except Exception as exc:
        _logger.warning("Prompt compatibility check failed: %s", exc)
        errors.append(f"Prompt validator unavailable: {exc}")
    return errors, warnings


def _llm_runtime_ready() -> bool:
    try:
        from astra_backend.llm_manager import get_active_llm_runtime

        rt = get_active_llm_runtime()
        return bool(isinstance(rt, dict) and rt.get("model") and rt.get("api_key"))
    except RuntimeError:
        return False
    except Exception as exc:
        _logger.debug("LLM readiness probe returned error: %s", exc)
        return False


def inspect_package(raw_payload: dict[str, Any], options: ImportOptions | None = None) -> dict[str, Any]:
    """Run read-only security, schema, edition, feature, and risk compatibility inspection."""
    opts = options or ImportOptions()
    secret_findings = scan_for_secrets(raw_payload)
    if secret_findings:
        return {
            "ok": False,
            "origin_format": str(raw_payload.get("format") or "unknown") if isinstance(raw_payload, dict) else "invalid",
            "errors": secret_findings,
            "warnings": [],
            "compatibility": {},
            "risk_diff": [],
            "clamped_risk_overrides": {},
            "symbol_localization": {"edition": get_edition().venue, "replacements": 0},
        }

    try:
        pkg, origin_format = normalize_incoming_package(raw_payload)
    except Exception as exc:
        return {
            "ok": False,
            "origin_format": str(raw_payload.get("format") or "unknown") if isinstance(raw_payload, dict) else "invalid",
            "errors": [str(exc)],
            "warnings": [],
            "compatibility": {},
            "risk_diff": [],
            "clamped_risk_overrides": {},
            "symbol_localization": {"edition": get_edition().venue, "replacements": 0},
        }

    return inspect_validated_package(pkg, origin_format=origin_format, options=opts, raw_payload=raw_payload)


def _trusted_keys(pairs: list[tuple[str, Any]]) -> dict[str, str]:
    keys = {}
    for key, value in pairs:
        if key in keys or not _SLUG_RE.fullmatch(key) or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("Invalid strategy trust configuration")
        keys[key] = value
    return keys


def _verify_signature(pkg: AstraPackage, root: Path | None) -> str:
    path = config_path(root or Path(__file__).resolve().parents[2], use_data_dir=root is None).with_name(
        "strategy_trusted_keys.json"
    )
    try:
        keys = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_trusted_keys)
    except FileNotFoundError:
        keys = {}
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot read strategy trust configuration") from exc
    if not isinstance(keys, dict):
        raise ValueError("Invalid strategy trust configuration")
    pinned = keys.get(pkg.package_id)
    signature = pkg.integrity.ed25519
    if not pinned and not signature:
        return "unsigned"
    if not pinned:
        raise ValueError("No locally trusted signing key for this package ID")
    if not signature:
        raise ValueError("Signature required for this package ID")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pinned)).verify(
            bytes.fromhex(signature), signature_message(pkg),
        )
    except InvalidSignature as exc:
        raise ValueError("Invalid strategy package signature") from exc
    return "verified"


def inspect_validated_package(
    pkg: AstraPackage,
    *,
    origin_format: str = PACKAGE_FORMAT,
    options: ImportOptions | None = None,
    raw_payload: Mapping[str, Any] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Inspect a schema-validated ``AstraPackage`` against the current AstraQuant runtime."""
    opts = options or ImportOptions()
    errors: list[str] = []
    warnings: list[str] = []

    pkg_dict = pkg.model_dump(exclude_none=True)
    computed_sha = compute_canonical_sha256(pkg_dict)
    raw_sha = compute_canonical_sha256(dict(raw_payload)) if isinstance(raw_payload, Mapping) and origin_format == PACKAGE_FORMAT else ""
    declared_sha = str(pkg.integrity.canonical_sha256 or "").strip().lower()
    integrity_valid = (not declared_sha) or (declared_sha == computed_sha) or (bool(raw_sha) and declared_sha == raw_sha)
    if declared_sha and not integrity_valid:
        errors.append("Package integrity check failed: canonical_sha256 mismatch")

    try:
        signature_status = _verify_signature(pkg, root)
    except ValueError as exc:
        errors.append(str(exc))
        signature_status = "rejected"

    client_version = get_version()
    if _parse_semver_tuple(client_version) < _parse_semver_tuple(pkg.compatibility.min_client_version):
        warnings.append(
            f"Package targets AstraQuant >= {pkg.compatibility.min_client_version} "
            f"(current client is {client_version})"
        )

    edition = get_edition()
    venue_compatible = edition.venue in pkg.compatibility.venues
    if not venue_compatible:
        warnings.append(
            f"Package lists venues {pkg.compatibility.venues}, while this node runs edition '{edition.venue}'"
        )

    used_features: list[str] = list(pkg.compatibility.required_features)
    if pkg.kind == "strategy":
        for feat in _extract_rules_features(pkg.payload.get("rules")) + _extract_rules_features(pkg.payload.get("suite")):
            if feat not in used_features:
                used_features.append(feat)
    elif pkg.kind == "factor":
        for feat in _extract_conditions_features(pkg.payload.get("conditions")):
            if feat not in used_features:
                used_features.append(feat)
    elif pkg.kind == "factor_set":
        for feat in _extract_rules_features(pkg.payload.get("rules")):
            if feat not in used_features:
                used_features.append(feat)

    unsupported_features = [f for f in used_features if f not in SUPPORTED_FEATURES]
    if unsupported_features:
        errors.append(f"Unsupported closed-bar feature(s): {', '.join(unsupported_features)}")

    used_playbooks = list(pkg.compatibility.required_playbooks)
    if pkg.kind == "strategy":
        for pb in (pkg.payload.get("playbook_overrides") or {}).keys():
            if pb not in used_playbooks:
                used_playbooks.append(pb)
    unknown_playbooks = [pb for pb in used_playbooks if pb not in PLAYBOOK_CATALOG]
    if unknown_playbooks:
        errors.append(f"Unknown playbook(s): {', '.join(unknown_playbooks)}")

    supported_entry_policies = {"original", "trend_guard_v1", "dual_enhanced_v1"}
    if pkg.kind == "strategy":
        declared_entry = str(pkg.payload.get("entry_policy") or "original").strip()
        if declared_entry and declared_entry not in supported_entry_policies:
            errors.append(f"Unsupported entry_policy '{declared_entry}' (supported: {', '.join(sorted(supported_entry_policies))})")

    symbol_replacements = 0
    if pkg.kind == "prompt":
        p_errs, p_warns = _validate_prompt_profile_compat(pkg.payload)
        errors.extend(p_errs)
        warnings.extend(p_warns)
        if opts.localize_symbols:
            _, symbol_replacements = localize_prompt_payload_symbols(pkg.payload)
    elif pkg.kind == "strategy" and isinstance(pkg.payload.get("embedded_prompt"), dict):
        p_errs, p_warns = _validate_prompt_profile_compat(pkg.payload["embedded_prompt"])
        errors.extend(p_errs)
        warnings.extend(p_warns)
        if opts.localize_symbols:
            _, symbol_replacements = localize_prompt_payload_symbols(pkg.payload["embedded_prompt"])

    if pkg.kind == "strategy" and opts.localize_symbols and edition.venue != "okx":
        instr = str(pkg.payload.get("prompt_instruction") or "")
        if instr and localize_prompt_example_symbols(instr, edition) != instr:
            symbol_replacements += 1

    needs_llm = pkg.compatibility.requires_llm
    if pkg.kind == "strategy":
        mode = str(pkg.payload.get("mode") or "")
        veto = str(pkg.payload.get("veto_mode") or "llm_veto")
        needs_llm = mode != "quant_pure" and not (mode == "candidate_portfolio_v3" and veto == "deterministic")
    elif pkg.kind in {"prompt", "council"}:
        needs_llm = True

    llm_ready = _llm_runtime_ready()
    if needs_llm and not llm_ready:
        warnings.append(
            "No active LLM trading model is configured yet. You can import as a draft, "
            "but configuring a trading model is required before live activation."
        )

    risk_diff: list[dict[str, Any]] = []
    clamped_risk: dict[str, float | int] = {}
    if pkg.kind == "strategy" and pkg.payload.get("advisory_risk"):
        risk_diff, clamped_risk, risk_errs = compare_advisory_risk(pkg.payload.get("advisory_risk"))
        errors.extend(risk_errs)
        if any(row["exceeds_local_cap"] for row in risk_diff):
            warnings.append(
                "One or more advisory risk parameters exceed your local safety caps and will be clamped if applied."
            )

    if pkg.kind == "council":
        warnings.append("Council seat model bindings are always cleared on import and will follow your active model.")

    result = {
        "ok": len(errors) == 0,
        "origin_format": origin_format,
        "kind": pkg.kind,
        "package_id": pkg.package_id,
        "version": pkg.version,
        "metadata": pkg.metadata.model_dump(),
        "canonical_sha256": computed_sha,
        "integrity_valid": integrity_valid,
        "signature_status": signature_status,
        "errors": errors,
        "warnings": warnings,
        "compatibility": {
            "client_version": client_version,
            "min_client_version": pkg.compatibility.min_client_version,
            "edition": edition.venue,
            "venues": list(pkg.compatibility.venues),
            "venue_compatible": venue_compatible,
            "features": used_features,
            "playbooks": used_playbooks,
            "requires_llm": needs_llm,
            "llm_ready": llm_ready,
            "requires_council": bool(
                pkg.compatibility.requires_council
                or pkg.kind == "council"
                or (pkg.kind == "strategy" and (pkg.payload.get("council_enabled") or pkg.payload.get("veto_mode") == "council_veto"))
            ),
        },
        "symbol_localization": {
            "edition": edition.venue,
            "enabled": opts.localize_symbols,
            "replacements": symbol_replacements,
        },
        "risk_diff": risk_diff,
        "clamped_risk_overrides": clamped_risk,
        "evidence": pkg.evidence.model_dump() if pkg.evidence else None,
        "duplicate_match": None,
        "summary": {
            "mode": pkg.payload.get("mode") if pkg.kind == "strategy" else None,
            "veto_mode": pkg.payload.get("veto_mode") if pkg.kind == "strategy" else None,
            "has_rules": bool(pkg.payload.get("rules")) if pkg.kind in {"strategy", "factor_set"} else False,
            "has_custom_instruction": pkg.kind == "strategy" and bool(pkg.payload.get("prompt_instruction") or (pkg.payload.get("suite") or {}).get("position_instruction")),
            "has_embedded_prompt": bool(pkg.payload.get("embedded_prompt")) if pkg.kind == "strategy" else False,
            "has_embedded_council": bool(pkg.payload.get("embedded_council")) if pkg.kind == "strategy" else False,
            "prompt_texts_count": len(_collect_prompt_texts(pkg.payload)) if pkg.kind == "prompt" else 0,
        },
    }
    if result["ok"] and pkg.kind == "strategy":
        from astra_backend.strategy_hub.importer import find_matching_strategy_version

        dup = find_matching_strategy_version(pkg, result, opts)
        if dup is not None:
            result["duplicate_match"] = dup
            result["warnings"].append(
                f"An identical strategy configuration already exists locally ({dup['version_id']})."
            )
    return result
