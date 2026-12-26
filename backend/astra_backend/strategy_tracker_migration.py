"""Reconcile active strategy attributes on persisted positions."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.trading_settings import config_path

_logger = logging.getLogger(__name__)


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}

def _resolve_active_strategy_for_trackers(
    active_map: dict[str, str],
    versions: dict[str, Any],
    wb: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    if not active_map:
        return None, None

    account_id = ""
    try:
        account_id = str(wb.account_key() or "").strip()
    except Exception:
        account_id = ""

    selected_vid = active_map.get(account_id) if account_id else None
    if not selected_vid and len(active_map) == 1:
        selected_vid = next(iter(active_map.values()))
    if not selected_vid:
        try:
            from astra_backend.editions import active_venue

            prefix = f"{str(active_venue() or '').strip().lower()}:"
            matches = [vid for acc, vid in active_map.items() if str(acc).lower().startswith(prefix)]
            if len(matches) == 1:
                selected_vid = matches[0]
        except Exception as exc:
            _logger.debug("Active venue version lookup fallback failed: %s", exc)

    if not selected_vid:
        return None, None
    ver = versions.get(selected_vid)
    return (selected_vid, ver) if isinstance(ver, dict) else (None, None)


def _reconcile_position_trackers(
    root: Path,
    *,
    mode: str,
    use_data_dir: bool = True,
) -> dict[str, Any]:
    """Migrate open position trackers off retired 4H chandelier when active strategy adopts into managed."""
    from astra_backend import risk_config, strategy_workbench as wb
    from scripts.trader.scenario_exit import fixed_range_exit

    base_settings_path = config_path(root, use_data_dir=use_data_dir)
    sv_path = base_settings_path.with_name("strategy_versions.json")
    tracker_path = base_settings_path.with_name("position_trackers.json")
    actions: list[str] = []
    if not sv_path.exists() or not tracker_path.exists():
        return {"changed": False, "actions": actions}

    chandelier_retired = (
        str(risk_config.current_values().get("ASTRA_CHANDELIER_4H_EXIT") or "0").strip().lower()
        in {"0", "false", ""}
    )
    if not chandelier_retired and mode != "force":
        return {"changed": False, "actions": actions}

    sv_state = wb._read(sv_path)
    active_id, active_ver = _resolve_active_strategy_for_trackers(
        dict(sv_state.get("active") or {}),
        sv_state.get("versions") or {},
        wb,
    )
    if not active_id or not isinstance(active_ver, dict):
        return {"changed": False, "actions": actions}

    active_exit = str(active_ver.get("exit_policy") or "").strip().lower()
    handoff_policy = str(active_ver.get("position_handoff") or "isolate_legacy").strip().lower()
    if active_exit != "managed" or handoff_policy != "adopt_existing":
        return {"changed": False, "actions": actions}

    migrated = 0
    with file_lock(tracker_path):
        trackers = _read_json_safe(tracker_path)
        if not trackers:
            return {"changed": False, "actions": actions}

        for _pos_key, tracker in trackers.items():
            if not isinstance(tracker, dict) or fixed_range_exit(tracker):
                continue
            cur_exit = str(tracker.get("strategy_exit_policy") or "").strip().lower()
            cur_ver = tracker.get("strategy_version")
            has_dual = bool(tracker.get("dual_engine_setup"))
            needs_tracker_sync = (
                cur_exit == "chandelier"
                or has_dual
                or (cur_ver != active_id and cur_exit != "managed")
            )
            if not needs_tracker_sync:
                continue

            if cur_ver != active_id:
                if cur_ver is not None:
                    tracker["adopted_from_version"] = cur_ver
                tracker["strategy_version"] = active_id
            if cur_exit and cur_exit != "managed":
                tracker["adopted_from_exit_policy"] = cur_exit
            tracker["strategy_exit_policy"] = "managed"
            tracker.pop("dual_engine_setup", None)
            if "吊灯" in str(tracker.get("stage_desc") or ""):
                tracker["stage_desc"] = "持有监控中"
            migrated += 1

        if migrated > 0:
            _atomic_write_json(tracker_path, trackers)
            actions.append(f"position_trackers({migrated} -> managed:{active_id[:8]})")

    return {"changed": migrated > 0, "actions": actions}
