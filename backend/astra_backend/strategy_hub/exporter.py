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
    "entry_policy",
    "suite",
    "position_handoff",
    "counter_4h_policy",
    "wakeup_policy",
    "rules",
    "prompt_mode",
    "prompt_instruction",
    "hypothesis",
    "playbook_overrides",
    "allow_experimental_playbooks",
    "include_range_repricing",
    "dynamic_weight_enabled",
    "veto_mode",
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
    mode = str(payload.get("mode") or "candidate_portfolio_v3")
    veto_mode = str(payload.get("veto_mode") or "llm_veto")

    if include_prompt and mode != "quant_pure":
        pid = str(version.get("prompt_profile_id") or "").strip()
        snap = version.get("prompt_snapshot") if isinstance(version.get("prompt_snapshot"), dict) else None
        if pid or snap:
            payload["embedded_prompt"] = _sanitized_prompt_payload(None if snap else pid, snap)

    if include_council and mode != "quant_pure":
        payload["embedded_council"] = version.get("council_draft") or version.get("council_snapshot") or _sanitized_council_payload()

    if include_advisory_risk:
        risk = {**(version.get("risk_snapshot") or {}), **(version.get("risk_overrides") or {})}
        if risk:
            payload["advisory_risk"] = risk

    req_features = sorted(set(_extract_rules_features(payload.get("rules")) + _extract_rules_features(payload.get("suite"))))
    req_playbooks = list((payload.get("playbook_overrides") or {}).keys())
    reclaim = (payload.get("playbook_overrides") or {}).get("trend_reclaim_15m") in {"active", "canary"}
    if reclaim:
        req_features = sorted(set(req_features) | {"ema21_4h", "ema55_4h"})
    if payload.get("rules") and "CUSTOM_4H_RULES" not in req_playbooks:
        req_playbooks.append("CUSTOM_4H_RULES")

    requires_llm = mode != "quant_pure" and not (mode == "candidate_portfolio_v3" and veto_mode == "deterministic")
    meta = _merge_metadata(
        str(version.get("name") or "Astra Strategy"),
        str(version.get("hypothesis") or f"AstraQuant {mode} strategy"),
        metadata_overrides,
        default_style="multi_factor" if reclaim else "trend",
        default_timeframe="15m" if reclaim else "4h",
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
            "min_client_version": "1.7.2" if payload.get("suite") else ("1.5.0" if reclaim else "1.1.0"),
            "venues": selected_venues,
            "required_features": req_features,
            "required_playbooks": req_playbooks,
            "requires_llm": requires_llm,
            "requires_council": bool(payload.get("council_enabled") or veto_mode == "council_veto"),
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
    examples = []
    for slug, name, summary, long_conds, short_conds in (
        (
            "ema",
            "EMA 4H",
            "Research example: EMA21/55 alignment gated by ADX>=20 trend strength",
            [
                {"feature": "ema21_4h", "op": ">", "value": "ema55_4h"},
                {"feature": "adx_4h", "op": ">=", "value": 20.0},
            ],
            [
                {"feature": "ema21_4h", "op": "<", "value": "ema55_4h"},
                {"feature": "adx_4h", "op": ">=", "value": 20.0},
            ],
        ),
        (
            "rsi",
            "RSI 4H",
            "Research example: trend-aligned RSI pullback (never catches falling knives)",
            [
                {"feature": "ema21_4h", "op": ">", "value": "ema55_4h"},
                {"feature": "rsi_4h", "op": "<=", "value": 42.0},
            ],
            [
                {"feature": "ema21_4h", "op": "<", "value": "ema55_4h"},
                {"feature": "rsi_4h", "op": ">=", "value": 58.0},
            ],
        ),
    ):
        rules = {"long": long_conds, "short": short_conds, "stop_atr": 2.5, "trail_atr": 3.0}
        examples.append(_finalize_package({
            "package_id": f"astra-examples/{slug}-4h",
            "kind": "strategy",
            "metadata": {
                "name": name, "summary": summary,
                "author": {"handle": "astraquant", "display_name": "AstraQuant"},
            },
            "compatibility": {"min_client_version": "1.0.19", "required_features": _extract_rules_features(rules)},
            "payload": {
                "name": name, "mode": "quant_pure", "rules": rules,
                "cadence_minutes": 240, "exit_policy": "managed",
            },
        }))
    return examples


def _starter(raw: dict[str, Any]) -> dict[str, Any]:
    """Ship public defaults only, independent of the exporting machine's settings."""
    from astra_backend.playbook_registry import PLAYBOOK_CATALOG
    from astra_backend.risk_config import DEFAULTS, suite_values

    payload = raw["payload"]
    policy = payload["suite"]
    policy["weights"] = {key: row["default_weight"] for key, row in PLAYBOOK_CATALOG.items()}
    policy["states"] = {key: row["default_state"].lower() for key, row in PLAYBOOK_CATALOG.items()}
    payload["advisory_risk"] = {
        **DEFAULTS,
        **suite_values(raw["metadata"]["risk_tier"]),
        **payload.get("advisory_risk", {}),
        "ASTRA_AI_DECISION_INTERVAL_MINUTES": payload["cadence_minutes"],
    }
    return _finalize_package(raw)


def _starter_packages() -> list[dict[str, Any]]:
    """Curated built-in `.astra` starter presets ready for inspection & inactive import."""
    pullback_rules = {
        "long": [
            {"feature": "ret_14d_pct", "op": ">", "value": 4.0},
            {"feature": "ema_spread_4h_pct", "op": ">", "value": 0.2},
            {"feature": "ret_3d_pct", "op": "<", "value": -1.5},
            {"feature": "rsi_4h", "op": "<=", "value": 42.0},
            {"feature": "btc_ret_14d_pct", "op": ">", "value": -5.0},
        ],
        "short": [
            {"feature": "ret_14d_pct", "op": "<", "value": -4.0},
            {"feature": "ema_spread_4h_pct", "op": "<", "value": -0.2},
            {"feature": "ret_3d_pct", "op": ">", "value": 1.5},
            {"feature": "rsi_4h", "op": ">=", "value": 58.0},
            {"feature": "btc_ret_14d_pct", "op": "<", "value": 5.0},
        ],
        "stop_atr": 2.5,
        "trail_atr": 3.0,
    }
    return [
        _starter({
            "package_id": "astra-official/trend-reclaim-15m",
            "kind": "strategy",
            "metadata": {
                "name": "顺势回踩 · 15 分钟",
                "summary": "4 小时均线定方向，15 分钟放量重回均价趋势侧。AI 复核入场，默认半权重。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "multi_factor", "timeframe": "15m", "risk_tier": "balanced",
                "tags": ["VWAP", "EMA", "ATR", "15m"],
            },
            "compatibility": {
                "min_client_version": "1.7.2",
                "required_features": ["ema21_4h", "ema55_4h"],
                "required_playbooks": ["trend_reclaim_15m"],
                "requires_llm": True,
            },
            "payload": {
                "name": "顺势回踩 · 15 分钟",
                "suite": {"max_spread_bps": 8, "position_instruction": "收复结构失效时复核退出，持有时间不单独构成平仓条件。"},
                "mode": "candidate_portfolio_v3", "veto_mode": "llm_veto",
                "cadence_minutes": 15, "exit_policy": "managed", "counter_4h_policy": "strict_4h",
                "position_handoff": "isolate_legacy",
                "playbook_overrides": {
                    "trend_reclaim_15m": "canary", "S4_DONCHIAN_BREAKOUT": "disabled",
                    "S5_TREND_PULLBACK": "disabled", "CUSTOM_4H_RULES": "disabled",
                    "shock_confirm_fade": "disabled", "shock_continuation": "disabled",
                    "wide_range_repricing": "disabled",
                },
                "hypothesis": "趋势回调后等待放量收复近 20 根均价。预期持仓约 3 小时，按止损、目标和持仓管理退出。",
                "prompt_instruction": (
                    "仅审查 trend_reclaim_15m。4 小时 EMA21 高于 EMA55 只做多，低于只做空。"
                    "vwap_20 是信号前 20 根的成交量加权典型价。多头须 previous_close 不高于均价、"
                    "close_15m 与现价均站上均价，空头反向。volume_ratio_15m 至少 1.2，"
                    "close_strength 是顺交易方向的收盘位置，至少 0.65。方向冲突、收复失败或价格越过止损则 VETO。"
                    "结合 spread_bps、atr_15m、净盈亏比判断剩余空间，拒绝追价。"
                    "若结构成立但有明确资金费率逆风或 BTC 同期大幅逆向，考虑 REDUCE；"
                    "只有 14 日数据时不得推断 BTC 当下走势。无实质反证时 APPROVE。"
                    "持仓复核以实际失效证据为准，3 小时为观察周期，不是强制平仓时间。"
                    "理由引用关键数值，说明哪个条件最影响裁决。"
                ),
                "advisory_risk": {
                    "ASTRA_MAX_LEVERAGE": 3, "ASTRA_MIN_RISK_REWARD": 1.6,
                    "ASTRA_MID_CONF_THRESHOLD": 78, "ASTRA_HIGH_CONF_THRESHOLD": 88,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.005, "ASTRA_MAX_CONCURRENT_POSITIONS": 2,
                    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 1,
                },
            },
        }),
        _starter({
            "package_id": "astra-official/v3-core-dual-engine",
            "kind": "strategy",
            "metadata": {
                "name": "趋势双引擎 · 4 小时",
                "summary": "结合通道突破与趋势回调两种入场方式，由 AI 复核信号并跟踪持仓。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "trend",
                "timeframe": "4h",
                "risk_tier": "balanced",
                "tags": ["v3", "s4", "s5", "4h"],
            },
            "compatibility": {
                "min_client_version": "1.7.2",
                "required_playbooks": ["S4_DONCHIAN_BREAKOUT", "S5_TREND_PULLBACK"],
                "requires_llm": True,
            },
            "payload": {
                "name": "V3 Dual-Engine Core",
                "prompt_instruction": "逐笔核对 4H 突破或回调条件，结合净盈亏比、成交成本与失效价审核入场。",
                "suite": {"position_instruction": "按原入场结构、失效价与持仓风险复核，区分趋势回撤与结构破坏。"},
                "mode": "candidate_portfolio_v3",
                "veto_mode": "llm_veto",
                "cadence_minutes": 60,
                "exit_policy": "managed",
                "entry_policy": "original",
                "position_handoff": "isolate_legacy",
                "dynamic_weight_enabled": True,
                "advisory_risk": {
                    "ASTRA_MAX_LEVERAGE": 5,
                    "ASTRA_MIN_RISK_REWARD": 1.6,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.015,
                },
            },
        }),
        _starter({
            "package_id": "astra-official/quant-trend-pullback-4h",
            "kind": "strategy",
            "metadata": {
                "name": "纯量化趋势回调 · 4 小时",
                "summary": "用均线、动量、RSI 和 BTC 走势筛选趋势中的回调，无需 AI 模型。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "trend",
                "timeframe": "4h",
                "risk_tier": "conservative",
                "tags": ["pullback", "macro-filter", "rsi"],
            },
            "compatibility": {
                "min_client_version": "1.7.2",
                "required_features": _extract_rules_features(pullback_rules),
                "required_playbooks": ["CUSTOM_4H_RULES"],
            },
            "payload": {
                "name": "4H Conservative Trend Pullback",
                "suite": {"routing": "auto"},
                "mode": "quant_pure", "veto_mode": "deterministic",
                "cadence_minutes": 240, "exit_policy": "managed",
                "hypothesis": "Trend-aligned pullback with BTC 14D macro guard.",
                "rules": pullback_rules,
            },
        }),
        _starter({
            "package_id": "astra-official/v3-dual-enhanced-4h",
            "kind": "strategy",
            "metadata": {
                "name": "趋势双引擎增强版 · 4 小时",
                "summary": "实验版，要求 BTC 数据。放量突破或突破后回踩确认，AI 复核。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "trend",
                "timeframe": "4h",
                "risk_tier": "balanced",
                "tags": ["v3", "s4", "s5", "4h"],
            },
            "compatibility": {
                "min_client_version": "1.7.2",
                "required_features": ["adx_4h", "vol_ratio_4h", "ema21_4h", "ema55_4h"],
                "required_playbooks": ["S4_DONCHIAN_BREAKOUT", "S5_TREND_PULLBACK"],
                "requires_llm": True,
            },
            "payload": {
                "name": "V3 Dual-Engine Enhanced 4H",
                "prompt_instruction": "复核成交量、BTC 方向和通道边界，拒绝已失效或报价明显偏离的入场。",
                "suite": {"position_instruction": "复核突破边界与回踩支撑，结构失效时优先保护仓位。"},
                "mode": "candidate_portfolio_v3",
                "veto_mode": "llm_veto",
                "cadence_minutes": 240,
                "exit_policy": "managed",
                "entry_policy": "dual_enhanced_v1",
                "position_handoff": "isolate_legacy",
                "dynamic_weight_enabled": True,
                "playbook_overrides": {
                    "shock_confirm_fade": "disabled", "shock_continuation": "disabled",
                    "wide_range_repricing": "disabled", "trend_reclaim_15m": "disabled",
                    "CUSTOM_4H_RULES": "disabled",
                },
                "advisory_risk": {
                    "ASTRA_MAX_LEVERAGE": 5,
                    "ASTRA_MIN_RISK_REWARD": 1.6,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.015,
                },
            },
        }),
    ]


def client_capabilities_payload() -> dict[str, Any]:
    """Return runtime capability manifest for Strategy Hub inspection & UI."""
    from astra_backend.playbook_registry import PLAYBOOK_CATALOG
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
        "supported_kinds": list(SUPPORTED_KINDS),
        "supported_features": list(SUPPORTED_FEATURES),
        "supported_playbooks": sorted(PLAYBOOK_CATALOG.keys()),
    }
