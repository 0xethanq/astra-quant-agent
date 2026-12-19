"""策略快照生成与完整策略包抓取。"""
from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from astra_backend.config import resolve_order_mode
from astra_backend.policy.fingerprints import (
    extract_council_fingerprint,
    extract_evolution_mind_fingerprint,
    extract_prompt_profile_fingerprint,
)
from astra_backend.policy.schema import DEFAULT_BASE_VERSION
_logger = logging.getLogger(__name__)

logger = logging.getLogger(__name__)


def generate_policy_snapshot(
    root: Path,
    root_dir: Optional[Path] = None,
    prompt_profile: Optional[Dict[str, Any]] = None,
    memory_snapshot: Optional[Dict[str, Any]] = None,
    council_config: Optional[Dict[str, Any]] = None,
    base_version: str = DEFAULT_BASE_VERSION,
) -> Dict[str, Any]:
    """Generates an immutable snapshot fingerprint across prompt_profile, evolution_mind, and model_council."""
    prompt_info = extract_prompt_profile_fingerprint(root, prompt_profile, root_dir=root_dir)
    evolution_info = extract_evolution_mind_fingerprint(root, memory_snapshot, root_dir=root_dir)
    council_info = extract_council_fingerprint(council_config, root_dir=root_dir)

    canonical_fingerprint = {
        "prompt_profile": {
            "id": prompt_info["active_profile_id"],
            "layout_hash": prompt_info["layout_hash"],
            "editor_mode": prompt_info["editor_mode"],
        },
        "evolution_mind": {
            "version": evolution_info["version"],
            "enabled_count": evolution_info["enabled_count"],
        },
        "model_council": {
            "enabled": council_info["enabled"],
            "consensus_mode": council_info["consensus_mode"],
            "active_roles": council_info["active_roles"],
            "role_models": council_info["role_models"],
        },
    }

    canon_bytes = json.dumps(canonical_fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    policy_hash = hashlib.sha256(canon_bytes).hexdigest()[:8]
    policy_version = f"{base_version}@{policy_hash}"

    mind_ver_short = evolution_info["version"][:8] if evolution_info["version"] != "missing" else "missing"
    summary = (
        f"Policy[{policy_version}] "
        f"prompt:{prompt_info['active_profile_id']}#{prompt_info['layout_hash']} "
        f"mind:{mind_ver_short}({evolution_info['enabled_count']}) "
        f"council:{'on' if council_info['enabled'] else 'off'}({council_info['consensus_mode']})"
    )

    return {
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        "base_version": base_version,
        "timestamp": int(time.time()),
        "summary": summary,
        "units": {
            "prompt_profile": prompt_info,
            "evolution_mind": evolution_info,
            "model_council": council_info,
        },
    }


def get_current_policy_snapshot(root: Path) -> Dict[str, Any]:
    """Convenience accessor for live current policy snapshot."""
    return generate_policy_snapshot(root)


def format_policy_snapshot_summary(snapshot: Dict[str, Any]) -> str:
    """Formats a concise single-line summary of a policy snapshot."""
    return str(snapshot.get("summary") or snapshot.get("policy_version") or "unknown_policy")


def _capture_strategy_workbench_summary() -> Dict[str, Any]:
    """Fail-soft capture of account-scoped strategy workbench metadata outside package hash."""
    try:
        from astra_backend.strategy_workbench import account_key, list_versions

        account = account_key()
        listing = list_versions(account)
        active_id = listing.get("active_version")
        active_meta = next((v for v in listing.get("versions") or [] if v.get("id") == active_id), None)
        return {
            "account_scope": account,
            "active_version": active_id,
            "previous_version": listing.get("previous_version"),
            "active_strategy": active_meta,
            "version_count": len(listing.get("versions") or []),
            "account_risk_overrides": listing.get("account_risk_overrides") or {},
        }
    except Exception:
        return {}


def capture_full_strategy_package(root: Path, root_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Captures complete runtime data payload across prompt, evolution memory, council, and risk config units."""
    r_dir = root_dir or root
    sys_path_added = False
    scripts_dir = str(r_dir / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
        sys_path_added = True

    try:
        try:
            from prompt_library import load_library
            prompt_full = load_library()
        except (ImportError, AttributeError):
            from prompt_library import load_prompt_config
            prompt_full = load_prompt_config()
    except Exception as e:
        logger.warning("Failed to capture prompt library: %s", e)
        prompt_full = {}

    try:
        from evolution_shield import STRUCTURED_MEMORY_FILE
        if STRUCTURED_MEMORY_FILE.is_file():
            raw_text = STRUCTURED_MEMORY_FILE.read_text(encoding="utf-8")
            memory_full = json.loads(raw_text)
        else:
            from evolution_shield import read_memory_snapshot
            memory_full = read_memory_snapshot()
    except Exception as e:
        logger.warning("Failed to capture evolution memory: %s", e)
        memory_full = {"version": "missing", "lessons": []}

    try:
        from astra_backend.council_manager import load_council_config
        council_full = load_council_config()
    except Exception as e:
        logger.warning("Failed to capture council config: %s", e)
        council_full = {}

    try:
        from astra_backend import risk_config
        risk_full = risk_config.current_values()
    except Exception as e:
        logger.warning("Failed to capture risk config: %s", e)
        risk_full = {}

    finally:
        if sys_path_added and scripts_dir in sys.path:
            try:
                sys.path.remove(scripts_dir)
            except ValueError as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    snapshot = generate_policy_snapshot(root, root_dir=r_dir)

    return {
        "format": "astra_policy_package_v1",
        "policy_version": snapshot["policy_version"],
        "policy_hash": snapshot["policy_hash"],
        "captured_at": snapshot["timestamp"],
        "summary": snapshot["summary"],
        "snapshot": snapshot,
        "strategy_workbench": _capture_strategy_workbench_summary(),
        "package": {
            "prompt_config": prompt_full,
            "evolution_memory": memory_full,
            "council_config": council_full,
            "risk_config": risk_full,
            "order_mode": resolve_order_mode("limit"),
        },
    }
