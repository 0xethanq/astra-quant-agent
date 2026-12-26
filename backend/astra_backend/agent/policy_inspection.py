"""Read-only policy history and comparisons."""
from __future__ import annotations

import json
from typing import Any, Dict, List

def _tool_list_policy_snapshots(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.policy_snapshot import capture_full_strategy_package, generate_policy_snapshot, load_archive_index, package_identity

    try:
        lim = max(1, min(int(args.get("limit") or 15), 50))
    except (TypeError, ValueError):
        lim = 15
    snap = generate_policy_snapshot()
    pkg_hash = package_identity(capture_full_strategy_package().get("package") or {})
    archives = load_archive_index()[:lim]
    return {
        "current": {
            "policy_version": snap.get("policy_version"),
            "policy_hash": snap.get("policy_hash"),
            "package_hash": pkg_hash,
            "summary": snap.get("summary"),
        },
        "archives": archives,
    }


def _tool_diff_policy_snapshot(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.policy_snapshot import ARCHIVE_DIR, _resolve_archive_file, capture_full_strategy_package

    target_hash = str(args.get("target_hash") or "").strip()
    if not target_hash:
        return {"error": "请提供 target_hash（policy_hash 或 package_hash）"}
    arch_file = _resolve_archive_file(ARCHIVE_DIR, target_hash)
    if not arch_file.is_file():
        return {"error": f"未找到策略快照：{target_hash}"}
    archived_doc = json.loads(arch_file.read_text(encoding="utf-8"))
    arch_pkg = archived_doc.get("package") or {}
    cur_pkg = capture_full_strategy_package().get("package") or {}

    risk_diffs: List[Dict[str, Any]] = []
    arch_risk = arch_pkg.get("risk_config") or {}
    cur_risk = cur_pkg.get("risk_config") or {}
    for k in sorted(set(arch_risk.keys()) | set(cur_risk.keys())):
        if arch_risk.get(k) != cur_risk.get(k):
            risk_diffs.append({"key": k, "current": cur_risk.get(k), "snapshot": arch_risk.get(k)})

    arch_prompt = arch_pkg.get("prompt_config") or {}
    cur_prompt = cur_pkg.get("prompt_config") or {}
    arch_council = arch_pkg.get("council_config") or {}
    cur_council = cur_pkg.get("council_config") or {}
    arch_mem = (arch_pkg.get("evolution_memory") or {}).get("lessons") if isinstance(arch_pkg.get("evolution_memory"), dict) else (arch_pkg.get("evolution_memory") or [])
    cur_mem = (cur_pkg.get("evolution_memory") or {}).get("lessons") if isinstance(cur_pkg.get("evolution_memory"), dict) else (cur_pkg.get("evolution_memory") or [])

    return {
        "target_hash": target_hash,
        "snapshot_meta": archived_doc.get("metadata") or {},
        "risk_diffs": risk_diffs,
        "prompt_diff": {
            "current_active_profile": cur_prompt.get("active_profile_id"),
            "snapshot_active_profile": arch_prompt.get("active_profile_id"),
        },
        "council_diff": {
            "current": {"enabled": cur_council.get("enabled"), "consensus_mode": cur_council.get("consensus_mode")},
            "snapshot": {"enabled": arch_council.get("enabled"), "consensus_mode": arch_council.get("consensus_mode")},
        },
        "memory_diff": {
            "current_count": len(cur_mem) if isinstance(cur_mem, list) else 0,
            "snapshot_count": len(arch_mem) if isinstance(arch_mem, list) else 0,
        },
    }
