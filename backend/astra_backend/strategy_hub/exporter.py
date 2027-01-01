"""Whitelist-only, fail-closed `.astra` v1.0 package exporter."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

from astra_backend.council_manager import export_council_config
from astra_backend.editions import get_edition
from astra_backend.plaza_share import sanitize_public_payload
from astra_backend.strategy_hub.compat import scan_for_secrets
from astra_backend.strategy_hub.factor_store import get_factor_item
from astra_backend.strategy_hub.schema import (
    AstraPackage,
    PACKAGE_FORMAT,
    PACKAGE_SPEC_VERSION,
    SUPPORTED_VENUES,
    compute_canonical_sha256,
    slugify_package_name,
)
from astra_backend.strategy_workbench import get_version, require_online_strategy
from astra_backend.version import get_version as get_client_version

_logger = logging.getLogger(__name__)

_STRATEGY_PUBLIC_FIELDS: tuple[str, ...] = (
    "name",
    "mode",
    "schema_version",
    "cadence_minutes",
    "exit_policy",
    "suite",
    "position_handoff",
    "counter_4h_policy",
    "wakeup_policy",
    "prompt_mode",
    "prompt_instruction",
    "hypothesis",
    "council_enabled",
)


def _merge_metadata(
    default_name: str,
    default_summary: str,
    overrides: Mapping[str, Any] | None,
    *,
    default_style: str = "custom",
    default_timeframe: str = "4h",
) -> dict[str, Any]:
    ovr = dict(overrides or {})
    author_ovr = ovr.get("author") if isinstance(ovr.get("author"), Mapping) else {}
    return {
        "name": str(ovr.get("name") or default_name).strip()[:80] or "Astra Strategy",
        "summary": str(ovr.get("summary") or default_summary).strip()[:240],
        "description_md": str(ovr.get("description_md") or "").strip()[:12000],
        "author": {
            "handle": str(author_ovr.get("handle") or "local-operator").strip()[:64] or "local-operator",
            "display_name": str(author_ovr.get("display_name") or "AstraQuant Operator").strip()[:80] or "AstraQuant Operator",
            "url": str(author_ovr.get("url") or "").strip()[:256],
        },
        "license": str(ovr.get("license") or "CC-BY-4.0").strip()[:40],
        "locale": str(ovr.get("locale") or "zh-CN") if str(ovr.get("locale") or "") in {"zh-CN", "en-US"} else "zh-CN",
        "tags": list(ovr.get("tags") or []),
        "style": str(ovr.get("style") or default_style),
        "timeframe": str(ovr.get("timeframe") or default_timeframe),
        "risk_tier": str(ovr.get("risk_tier") or "balanced"),
        "forked_from": str(ovr.get("forked_from")).strip()[:128] if ovr.get("forked_from") else None,
    }


def _finalize_package(raw_pkg: dict[str, Any]) -> dict[str, Any]:
    """Validate, attach integrity digest, and fail-closed assert zero leaked secrets."""
    sanitized = sanitize_public_payload(raw_pkg)
    findings = scan_for_secrets(sanitized)
    if findings:
        raise ValueError("Export blocked by secret scanner: " + "; ".join(findings))
    pkg = AstraPackage.model_validate(sanitized)
    dumped = pkg.model_dump(exclude_none=True)
    dumped["integrity"] = {"canonical_sha256": compute_canonical_sha256(dumped)}
    # Re-validate with computed digest to guarantee exported file passes importer 100%
    return AstraPackage.model_validate(dumped).model_dump(exclude_none=True)


def _extract_rules_features(rules: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(rules, Mapping):
        return []
    feats: list[str] = []
    for side in ("long", "short"):
        for cond in rules.get(side) or ():
            if not isinstance(cond, Mapping):
                continue
            f = str(cond.get("feature") or "").strip()
            if f and f not in feats:
                feats.append(f)
            v = cond.get("value")
            if isinstance(v, str) and v not in feats:
                feats.append(v)
    return feats


def _build_replay_evidence(replay_job_id: str | None, version_id: str) -> dict[str, Any] | None:
    if not replay_job_id:
        return None
    from astra_backend.strategy_replay_jobs import get_replay_job

    job = get_replay_job(replay_job_id)
    if str(job.get("status") or "") != "completed":
        raise ValueError("Only completed replay jobs can be attached as package evidence")
    req = job.get("request") if isinstance(job.get("request"), dict) else {}
    report = job.get("report") if isinstance(job.get("report"), dict) else {}
    arms = report.get("arms") if isinstance(report.get("arms"), list) else []
    matching = [a for a in arms if isinstance(a, dict) and a.get("version_id") == version_id]
    if not matching and len(arms) == 1 and not arms[0].get("version_id") and not req.get("version_ids"):
        matching = arms
    if len(matching) != 1 or not isinstance(matching[0].get("metrics"), dict):
        raise ValueError("Replay must contain exactly one result for the exported version")
    primary_metrics = matching[0]["metrics"]
    compact_metrics: dict[str, float | int | str | None] = {}
    if isinstance(primary_metrics.get("total_trades"), (int, float)) and not isinstance(primary_metrics.get("total_trades"), bool):
        compact_metrics["total_trades"] = int(primary_metrics["total_trades"])
    elif isinstance(primary_metrics.get("trades"), (int, float)) and not isinstance(primary_metrics.get("trades"), bool):
        compact_metrics["total_trades"] = int(primary_metrics["trades"])
    elif isinstance(primary_metrics.get("trades"), list):
        compact_metrics["total_trades"] = len(primary_metrics["trades"])
    for out_key, src_keys in (
        ("win_rate_pct", ("win_rate_pct",)),
        ("profit_factor", ("profit_factor",)),
        ("max_drawdown_pct", ("max_drawdown_pct",)),
        ("total_return_pct", ("total_return_pct",)),
        ("sharpe_ratio", ("sharpe_ratio", "sharpe")),
        ("net_pnl_usdt", ("net_pnl_usdt", "net_pnl")),
    ):
        for sk in src_keys:
            val = primary_metrics.get(sk)
            if isinstance(val, (int, float, str)) and not isinstance(val, bool):
                compact_metrics[out_key] = val
                break
    return {
        "source": "astra_replay_v1",
        "disclaimer": "Generated from local AstraQuant historical replay; past performance does not guarantee future results.",
        "period": {
            "start": str(req.get("start") or ""),
            "end": str(req.get("end") or ""),
        },
        "venue": get_edition().venue,
        "symbols": [str(s) for s in (req.get("symbols") or [])[:32]],
        "metrics": compact_metrics,
    }


def _sanitized_council_payload() -> dict[str, Any]:
    raw = export_council_config()
    cfg = raw.get("config") if isinstance(raw.get("config"), dict) else {}
    roles_in = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    roles_out: dict[str, Any] = {}
    for rid, role in roles_in.items():
        if not isinstance(role, dict):
            continue
        roles_out[str(rid)] = {
            "id": str(role.get("id") or rid)[:48],
            "name": str(role.get("name") or rid)[:60],
            "role_title": str(role.get("role_title") or "")[:80],
            "description": str(role.get("description") or "")[:200],
            "prompt": str(role.get("prompt") or ""),
            "weight": float(role.get("weight", 0.3)),
            "temperature": float(role.get("temperature", 0.2)),
            "reasoning_effort": str(role.get("reasoning_effort") or "medium").lower(),
            "enabled": bool(role.get("enabled", True)),
            "is_arbitrator": bool(role.get("is_arbitrator", False)),
            "model_id": "",  # Never leak local provider/model IDs
        }
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "consensus_mode": str(cfg.get("consensus_mode") or "standard").lower(),
        "timeout_seconds": float(cfg.get("timeout_seconds", 60.0)),
        "max_cycle_budget_usd": float(cfg.get("max_cycle_budget_usd") or 0.0),
        "max_cycle_tokens": int(cfg.get("max_cycle_tokens") or 0),
        "roles": roles_out,
    }


def _sanitized_prompt_payload(profile_id: str | None = None, snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from scripts.prompt_library import export_profile

    if profile_id:
        exported = export_profile(profile_id)
        prof = exported.get("profile") if isinstance(exported.get("profile"), dict) else {}
        allowed = list(exported.get("allowed_variables") or [])
    elif isinstance(snapshot, Mapping):
        prof = dict(snapshot)
        allowed = []
    else:
        raise ValueError("A prompt profile_id or snapshot is required")

    return {
        "name": str(prof.get("name") or profile_id or "Prompt Profile")[:80],
        "description": str(prof.get("description") or "")[:500],
        "editor_mode": (
            str(prof.get("editor_mode") or "advanced")
            if str(prof.get("editor_mode") or "") in {"simple", "advanced", "modules"}
            else "advanced"
        ),
        "pipelines": prof.get("pipelines") if isinstance(prof.get("pipelines"), dict) else {},
        "simple_policy": prof.get("simple_policy") if isinstance(prof.get("simple_policy"), dict) else None,
        "trading_system": str(prof.get("trading_system") or ""),
        "trading_user": str(prof.get("trading_user") or ""),
        "evolution_system": str(prof.get("evolution_system") or ""),
        "evolution_user": str(prof.get("evolution_user") or ""),
        "allowed_variables": allowed,
    }


def export_strategy_version(
    version_id: str,
    *,
    include_prompt: bool = True,
    include_council: bool = False,
    include_advisory_risk: bool = False,
    replay_job_id: str | None = None,
    metadata_overrides: Mapping[str, Any] | None = None,
    venues: list[str] | None = None,
    version_str: str = "1.0.0",
) -> dict[str, Any]:
    """Export an online strategy workbench version into a sanitized `.astra` package."""
    version = require_online_strategy(get_version(version_id))
    payload: dict[str, Any] = {
        key: version[key]
        for key in _STRATEGY_PUBLIC_FIELDS
        if key in version and version[key] is not None
    }
    if not include_prompt:
        payload.pop("prompt_instruction", None)
        if payload.get("suite"):
            payload["suite"] = {**payload["suite"], "position_instruction": ""}
    if include_prompt and not str(payload.get("prompt_instruction") or "").strip() and str(version.get("prompt_override") or "").strip():
        payload["prompt_instruction"] = str(version["prompt_override"]).strip()[:4000]
    if include_prompt:
        pid = str(version.get("prompt_profile_id") or "").strip()
        snap = version.get("prompt_snapshot") if isinstance(version.get("prompt_snapshot"), dict) else None
        if pid or snap:
            payload["embedded_prompt"] = _sanitized_prompt_payload(None if snap else pid, snap)

    if include_council:
        payload["embedded_council"] = version.get("council_draft") or version.get("council_snapshot") or _sanitized_council_payload()

    if include_advisory_risk:
        risk = {**(version.get("risk_snapshot") or {}), **(version.get("risk_overrides") or {})}
        if risk:
            payload["advisory_risk"] = risk

    req_features = sorted(set(_extract_rules_features(payload.get("rules")) + _extract_rules_features(payload.get("suite"))))
    req_playbooks: list[str] = []
    requires_llm = True
    meta = _merge_metadata(
        str(version.get("name") or "Astra Strategy"),
        str(version.get("hypothesis") or "AstraQuant AI Strategy"),
        metadata_overrides,
        default_style="discretionary",
        default_timeframe="30m",
    )
    pkg_id = str((metadata_overrides or {}).get("package_id") or slugify_package_name(meta["name"], prefix="strategy"))
    selected_venues = [v for v in (venues or list(SUPPORTED_VENUES)) if v in SUPPORTED_VENUES] or list(SUPPORTED_VENUES)

    raw_pkg: dict[str, Any] = {
        "format": PACKAGE_FORMAT,
        "spec_version": PACKAGE_SPEC_VERSION,
        "kind": "strategy",
        "package_id": pkg_id,
        "version": version_str,
        "metadata": meta,
        "compatibility": {
            "min_client_version": "2.0.0" if payload.get("suite") else "1.1.0",
            "venues": selected_venues,
            "required_features": req_features,
            "required_playbooks": req_playbooks,
            "requires_llm": requires_llm,
            "requires_council": bool(payload.get("council_enabled")),
        },
        "payload": payload,
    }
    evidence = _build_replay_evidence(replay_job_id, version_id)
    if evidence is not None:
        raw_pkg["evidence"] = evidence
    return _finalize_package(raw_pkg)


def export_prompt_package(
    profile_id: str,
    *,
    metadata_overrides: Mapping[str, Any] | None = None,
    venues: list[str] | None = None,
    version_str: str = "1.0.0",
) -> dict[str, Any]:
    """Export a prompt profile from ``prompt_library`` into a `.astra` package."""
    payload = _sanitized_prompt_payload(profile_id=profile_id)
    meta = _merge_metadata(
        payload["name"],
        payload.get("description") or "AstraQuant AI trading prompt profile",
        metadata_overrides,
        default_style="discretionary",
    )
    pkg_id = str((metadata_overrides or {}).get("package_id") or slugify_package_name(meta["name"], prefix="prompt"))
    selected_venues = [v for v in (venues or list(SUPPORTED_VENUES)) if v in SUPPORTED_VENUES] or list(SUPPORTED_VENUES)
    return _finalize_package({
        "format": PACKAGE_FORMAT,
        "spec_version": PACKAGE_SPEC_VERSION,
        "kind": "prompt",
        "package_id": pkg_id,
        "version": version_str,
        "metadata": meta,
        "compatibility": {
            "min_client_version": "1.1.0",
            "venues": selected_venues,
            "requires_llm": True,
            "requires_council": False,
        },
        "payload": payload,
    })


def export_factor_item_package(
    item_id: str,
    *,
    metadata_overrides: Mapping[str, Any] | None = None,
    venues: list[str] | None = None,
    version_str: str = "1.0.0",
    root: Path | None = None,
) -> dict[str, Any]:
    """Export a saved local ``factor`` or ``factor_set`` into a `.astra` package."""
    entry = get_factor_item(item_id, root=root)
    kind = str(entry["kind"])
    payload = dict(entry["payload"])
    if kind == "factor":
        req_features = []
        for cond in payload.get("conditions") or ():
            for key in ("feature", "value"):
                val = cond.get(key)
                if isinstance(val, str) and val not in req_features:
                    req_features.append(val)
    else:
        req_features = _extract_rules_features(payload.get("rules"))

    meta = _merge_metadata(
        str(entry.get("name") or item_id),
        str(entry.get("description") or f"AstraQuant reusable {kind}"),
        metadata_overrides,
        default_style="multi_factor",
    )
    pkg_id = str((metadata_overrides or {}).get("package_id") or slugify_package_name(meta["name"], prefix=kind))
    selected_venues = [v for v in (venues or list(SUPPORTED_VENUES)) if v in SUPPORTED_VENUES] or list(SUPPORTED_VENUES)
    return _finalize_package({
        "format": PACKAGE_FORMAT,
        "spec_version": PACKAGE_SPEC_VERSION,
        "kind": kind,
        "package_id": pkg_id,
        "version": version_str,
        "metadata": meta,
        "compatibility": {
            "min_client_version": "1.1.0",
            "venues": selected_venues,
            "required_features": req_features,
            "required_playbooks": ["CUSTOM_4H_RULES"] if kind == "factor_set" else [],
            "requires_llm": False,
            "requires_council": False,
        },
        "payload": payload,
    })


def export_council_package(
    *,
    metadata_overrides: Mapping[str, Any] | None = None,
    venues: list[str] | None = None,
    version_str: str = "1.0.0",
) -> dict[str, Any]:
    """Export the active committee configuration into a sanitized `.astra` package."""
    payload = _sanitized_council_payload()
    meta = _merge_metadata(
        "AstraQuant Council Profile",
        f"Multi-seat council ({payload['consensus_mode']}, {len(payload['roles'])} seats)",
        metadata_overrides,
        default_style="discretionary",
    )
    pkg_id = str((metadata_overrides or {}).get("package_id") or slugify_package_name(meta["name"], prefix="council"))
    selected_venues = [v for v in (venues or list(SUPPORTED_VENUES)) if v in SUPPORTED_VENUES] or list(SUPPORTED_VENUES)
    return _finalize_package({
        "format": PACKAGE_FORMAT,
        "spec_version": PACKAGE_SPEC_VERSION,
        "kind": "council",
        "package_id": pkg_id,
        "version": version_str,
        "metadata": meta,
        "compatibility": {
            "min_client_version": "1.1.0",
            "venues": selected_venues,
            "requires_llm": True,
            "requires_council": True,
        },
        "payload": payload,
    })


def _research_examples() -> list[dict[str, Any]]:
    from astra_backend.strategy_hub.starters import _build_research_examples

    return _build_research_examples(
        finalize_package=_finalize_package,
        extract_rules_features=_extract_rules_features,
    )


def _starter_packages() -> list[dict[str, Any]]:
    from astra_backend.strategy_hub.starters import _build_starter_packages

    return _build_starter_packages(
        finalize_package=_finalize_package,
        extract_rules_features=_extract_rules_features,
    )


def client_capabilities_payload() -> dict[str, Any]:
    """Return runtime capability manifest for Strategy Hub inspection & UI."""
    from astra_backend.strategy_hub.starters import range_experiment
    from astra_backend.strategy_hub.schema import SUPPORTED_FEATURES, SUPPORTED_KINDS

    edition = get_edition()
    return {
        "client_version": get_client_version(),
        "package_format": PACKAGE_FORMAT,
        "spec_version": PACKAGE_SPEC_VERSION,
        "edition": edition.venue,
        "display_name": edition.display_name,
        "examples": _research_examples(),
        "starter_packages": _starter_packages(),
        "experimental_starters": [range_experiment(_finalize_package)],
        "supported_kinds": list(SUPPORTED_KINDS),
        "supported_features": list(SUPPORTED_FEATURES),
        "supported_playbooks": [],
    }
