"""Idempotent release-time reconciliation so deployed VPS upgrades run the new strategy.

Solves three production drift modes when deploying a new code/strategy release onto a
VPS with persistent ``data/`` volumes:
1. ``data/trading_settings.json`` snapshotted all 60+ legacy DEFAULTS on the first admin
   save, silently shadowing new release strategy parameters (e.g., confidence-tier sizing,
   30m cadence, 58% entry tier, smart order routing, time-decay stops).
2. ``data/strategy_versions.json`` pinned an older non-V2 version (halting online cycles
   with ``策略配置读取失败``) or pinned an older V2 version with a stale ``prompt_snapshot``
   and ``isolate_legacy`` handoff (blocking AI ``CLOSE_MARKET`` on existing positions).
3. ``data/prompt_library.json`` on the host volume shadowed the image-bundled baseline.

The reconciler is strictly idempotent (keyed by ``STRATEGY_RELEASE_ID`` and shipped
prompt baseline SHA), lock-protected, archives a pre-upgrade policy snapshot before
mutating state, and NEVER alters ``ASTRA_TRADING_PAUSED``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any

from astra_backend.config import env_snapshot, env_str, is_testing_env
from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.trading_settings import config_path, load_into_environment, read as read_trading_settings

ROOT = Path(__file__).resolve().parents[1]
CANONICAL_RELEASE_SUITE = "balanced"

# Legacy pre-release values commonly snapshotted into trading_settings.json on older
# deployments (old DEFAULTS, prior balanced tiers.3 baseline, and older presets).
_LEGACY_UNUPGRADED_VALUES: dict[str, set[str]] = {
    "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED": {"0", "false", "False", ""},
    "ASTRA_MIN_LEVERAGE": {"1", "1.0", "2", "2.0"},
    "ASTRA_MAX_LEVERAGE": {"3", "3.0", "5", "5.0"},
    "ASTRA_MIN_ENTRY_CONFIDENCE": {"55", "55.0", "58", "58.0", "65", "65.0", "68", "68.0", "70", "70.0", "72", "72.0", "75", "75.0", "80", "80.0"},
    "ASTRA_MID_CONF_THRESHOLD": {"65", "65.0", "68", "68.0"},
    "ASTRA_HIGH_CONF_THRESHOLD": {"75", "75.0", "78", "78.0"},
    "ASTRA_LOW_CONF_RISK_SCALE": {"0.35"},
    "ASTRA_AI_DECISION_INTERVAL_MINUTES": {"0", "15", "60", "60.0", "240", "240.0"},
    "ASTRA_LIMIT_ORDER_TTL_MINUTES": {"60", "60.0", "90", "90.0"},
    "ASTRA_LIMIT_ORDER_DRIFT_ATR": {"1.8", "1.80"},
    "ASTRA_STOP_COOLDOWN_MINUTES": {"30", "30.0", "45", "45.0", "90", "90.0", "120", "120.0", "240", "240.0"},
    "ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES": {"30", "30.0", "45", "45.0", "120", "120.0", "240", "240.0"},
    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": {"2", "2.0", "3", "3.0", "4", "4.0", "6", "6.0"},
    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": {"3", "3.0", "4", "4.0"},
    "ASTRA_MAX_CORRELATED_RISK_R": {"1.8", "2.4"},
    "ASTRA_TIME_STOP_HOURS": {"0", "0.0", "6", "6.0"},
    "ASTRA_TIME_STOP_ATR_BAND": {"0.15", "0.2", "0.25", "0.45"},
    "ASTRA_TIME_DECAY_STOP_R": {"0", "0.0"},
    "ASTRA_SCALE_OUT_ENABLED": {"0", "false", "False"},
    "ASTRA_SCALE_OUT_TRIGGER_ATR": {"1.5", "1.50", "1.9", "1.90", "2.2", "2.20"},
    "ASTRA_SCALE_OUT_RATIO": {"0.3", "0.30", "0.35", "0.45", "0.5", "0.50"},
    "ASTRA_MIN_RISK_REWARD": {"1.5", "1.50", "1.6", "1.60"},
    "ASTRA_MAX_RISK_REWARD": {"2.8", "2.80", "10", "10.0"},
    "ASTRA_STOP_LOSS_ATR_MULT": {"1.5", "1.50", "2.5", "2.50"},
    "ASTRA_MAX_TAKE_PROFIT_ATR": {"3.4", "3.40", "3.6", "3.60", "20", "20.0"},
    "ASTRA_AI_CLOSE_MIN_HOLD_MINUTES": {"30", "30.0", "45", "45.0", "60", "60.0"},
    "ASTRA_COUNTER_4H_MIN_CONFIDENCE": {"75", "75.0", "76", "76.0", "80", "80.0"},
    "ASTRA_COUNTER_4H_RISK_SCALE": {"0.4", "0.40", "0.5", "0.50", "0.7", "0.70"},
    "ASTRA_MACRO_COUNTER_MIN_CONFIDENCE": {"72", "72.0"},
    "ASTRA_EVENT_WAKEUP_ENABLED": {"0", "false", "False"},
    "ASTRA_MAX_INITIAL_ENTRY_RISK_R": {"0.5", "0.50"},
    "ASTRA_RISK_PER_TRADE_RATIO": {"0.015", "0.02", "0.03"},
    "ASTRA_MAX_MARGIN_EQUITY_RATIO": {"0.2", "0.20", "0.4", "0.40"},
    "ASTRA_SINGLE_ASSET_EQUITY_RATIO": {"0.3", "0.30", "0.48"},
    "ASTRA_MAX_SINGLE_ASSET_MARGIN_USDT": {"0", "0.0", "600", "600.0"},
    "ASTRA_MAX_TOTAL_EXPOSURE_USDT": {"50000", "50000.0"},
    "ASTRA_MAX_DAILY_LOSS_USDT": {"150", "150.0", "500", "500.0"},
    "ASTRA_DAILY_LOSS_EQUITY_RATIO": {"0.05", "0.1", "0.10"},
    "ASTRA_MAX_SCALE_IN_COUNT": {"0"},
    "ASTRA_MIN_SCALE_IN_CONFIDENCE": {"65", "65.0", "75", "75.0"},
    "ASTRA_MIN_SCALE_IN_PROFIT_RATIO": {"0.006"},
    "ASTRA_SMART_MARKET_DIST_PCT": {"0.0018", "0.0025"},
    "ASTRA_SMART_MARKET_CONFIDENCE": {"78", "78.0", "82", "82.0"},
    "ASTRA_ORDER_MODE": {"market", "limit"},
}

# Legacy non-suite mode toggles that belonged to the retired 4H Chandelier preset.
# Must be written explicitly (not just popped) so they override stale values in .env.
_LEGACY_RETIRED_TOGGLE_TARGETS: dict[str, tuple[set[str], str]] = {
    "ASTRA_CHANDELIER_4H_EXIT": ({"1", "true", "True"}, "0"),
    "ASTRA_SCALE_OUT_LEGS_ENABLED": ({"0", "false", "False"}, "1"),
}

_TIER_ENABLED_KEY = "ASTRA_CONFIDENCE_TIER_SIZING_ENABLED"
_TIER_MIN_KEY = "ASTRA_MIN_ENTRY_CONFIDENCE"
_TIER_MID_KEY = "ASTRA_MID_CONF_THRESHOLD"
_TIER_HIGH_KEY = "ASTRA_HIGH_CONF_THRESHOLD"
_TIER_THRESHOLD_KEYS = (_TIER_MIN_KEY, _TIER_MID_KEY, _TIER_HIGH_KEY)


def _release_state_path(root: Path, *, use_data_dir: bool = True) -> Path:
    return config_path(root, use_data_dir=use_data_dir).with_name("strategy_release_state.json")


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _same_numeric_or_str(a: Any, b: Any) -> bool:
    if str(a).strip() == str(b).strip():
        return True
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def _effective_tier_settings(settings_map: Mapping[str, str | None]) -> dict[str, float | int]:
    from scripts.risk_constants import trading_parameter

    snap = env_snapshot()
    merged: dict[str, str | None] = {
        k: v for k, v in snap.items()
        if k not in settings_map or settings_map[k] is not None
    }
    merged.update({k: v for k, v in settings_map.items() if v is not None})
    return {
        key: trading_parameter(key, merged)
        for key in (_TIER_ENABLED_KEY, *_TIER_THRESHOLD_KEYS)
    }


def _heal_tier_thresholds_in_map(updated: dict[str, str | None]) -> list[str]:
    from scripts.trader.confidence_sizing import thresholds_valid

    eff = _effective_tier_settings(updated)
    if not eff[_TIER_ENABLED_KEY] or thresholds_valid(eff):
        return []

    old_min = float(eff[_TIER_MIN_KEY])
    old_mid = float(eff[_TIER_MID_KEY])
    old_high = float(eff[_TIER_HIGH_KEY])

    new_min = round(min(90.0, max(0.0, old_min)), 2)
    new_mid = round(min(94.0, max(old_mid, new_min + 5.0)), 2)
    new_high = round(min(99.0, max(old_high, new_mid + 5.0)), 2)

    for key, old_val, new_val in (
        (_TIER_MIN_KEY, old_min, new_min),
        (_TIER_MID_KEY, old_mid, new_mid),
        (_TIER_HIGH_KEY, old_high, new_high),
    ):
        if abs(new_val - old_val) > 1e-9 or (
            key in updated and updated[key] is not None and not _same_numeric_or_str(updated[key], new_val)
        ):
            updated[key] = str(new_val)
    return [
        f"healed_confidence_tier_thresholds({old_min:g}/{old_mid:g}/{old_high:g}->{new_min:g}/{new_mid:g}/{new_high:g})"
    ]


def _heal_confidence_tier_thresholds(settings_path: Path) -> dict[str, Any]:
    from astra_backend import risk_config

    actions: list[str] = []
    with file_lock(settings_path):
        existing = read_trading_settings(settings_path)
        updated = dict(existing)
        heal_actions = _heal_tier_thresholds_in_map(updated)
        if not heal_actions:
            return {"changed": False, "actions": actions}
        _atomic_write_json(settings_path, updated)
        actions.extend(heal_actions)

    load_into_environment(settings_path, _TIER_THRESHOLD_KEYS)
    try:
        risk_config.reload_risk_constants()
    except Exception as exc:
        _logger.warning("Failed to reload risk_constants during tier healing: %s", exc)
    return {"changed": True, "actions": actions}


def _conflicting_tier_override_keys(
    overrides: Mapping[str, Any] | None,
    current_vals: Mapping[str, Any],
) -> list[str]:
    if not isinstance(overrides, Mapping) or not overrides:
        return []
    touched = [k for k in _TIER_THRESHOLD_KEYS if k in overrides and overrides.get(k) is not None]
    if not touched:
        return []
    from scripts.trader.confidence_sizing import thresholds_valid

    combined = {**current_vals, **overrides}
    if bool(combined.get(_TIER_ENABLED_KEY)) and not thresholds_valid(combined):
        return touched
    return []


def _archive_pre_upgrade_snapshot(release_id: str, prev_release: str) -> str:
    try:
        from astra_backend.policy_snapshot import archive_current_policy

        tag = prev_release or "legacy"
        entry = archive_current_policy(
            name=f"pre-upgrade-{tag}-to-{release_id}"[:80],
            description=f"Auto backup before strategy release sync ({tag} -> {release_id})",
            author="system:release_migration",
        )
        return str(entry.get("package_hash") or entry.get("policy_hash") or "")
    except Exception:
        return ""


def _reconcile_trading_settings(
    settings_path: Path,
    *,
    mode: str,
    release_upgraded: bool,
) -> dict[str, Any]:
    from astra_backend import risk_config
    from scripts.risk_constants import DEFAULTS, RISK_ENV_KEYS

    actions: list[str] = []
    if not release_upgraded and mode != "force":
        return {"changed": False, "actions": actions}

    canonical_suite = risk_config.suite_values(CANONICAL_RELEASE_SUITE)
    canonical_order_mode = risk_config.suite_order_mode(CANONICAL_RELEASE_SUITE) or "smart"
    canonical_str: dict[str, str] = {k: str(v) for k, v in canonical_suite.items()}
    canonical_str["ASTRA_ORDER_MODE"] = canonical_order_mode
    for legacy_key, (_, target_val) in _LEGACY_RETIRED_TOGGLE_TARGETS.items():
        canonical_str[legacy_key] = target_val

    with file_lock(settings_path):
        existing = read_trading_settings(settings_path)
        paused_preserved = existing.get("ASTRA_TRADING_PAUSED")

        if mode == "force":
            updated = dict(canonical_str)
            if paused_preserved is not None:
                updated["ASTRA_TRADING_PAUSED"] = paused_preserved
            _atomic_write_json(settings_path, updated)
            actions.append(f"force_synced_trading_settings({CANONICAL_RELEASE_SUITE})")
        elif existing:
            updated = dict(existing)
            changed = False

            # 1. Remove untouched legacy/default keys that aren't part of the release overrides
            # so future code default improvements are not shadowed.
            stripped_keys = 0
            for key in list(updated):
                if key == "ASTRA_TRADING_PAUSED" or key in canonical_str:
                    continue
                legacy_set = _LEGACY_UNUPGRADED_VALUES.get(key, set())
                matches_stock = key in DEFAULTS and (
                    _same_numeric_or_str(updated[key], DEFAULTS[key])
                    or any(_same_numeric_or_str(updated[key], lv) for lv in legacy_set)
                )
                if matches_stock:
                    updated.pop(key, None)
                    stripped_keys += 1
                    changed = True
            if stripped_keys:
                actions.append(f"stripped_default_keys({stripped_keys})")

            # 2. On release upgrade, migrate stock/legacy values (including prior canonical
            # release baselines) to the new release suite while strictly preserving explicitly
            # customized operator safety limits.
            upgraded_keys: list[str] = []
            for key, target_val in canonical_str.items():
                cur_val = updated.get(key)
                if cur_val is None or cur_val == "":
                    updated[key] = target_val
                    upgraded_keys.append(key)
                    changed = True
                    continue
                legacy_set = _LEGACY_UNUPGRADED_VALUES.get(key, set())
                matches_legacy = any(_same_numeric_or_str(cur_val, lv) for lv in legacy_set) or (
                    key in DEFAULTS and _same_numeric_or_str(cur_val, DEFAULTS[key])
                )
                if matches_legacy and not _same_numeric_or_str(cur_val, target_val):
                    updated[key] = target_val
                    upgraded_keys.append(key)
                    changed = True
            for legacy_key, (retired_vals, target_val) in _LEGACY_RETIRED_TOGGLE_TARGETS.items():
                cur_eff = updated.get(legacy_key)
                if cur_eff is None:
                    cur_eff = env_str(legacy_key, "") or None
                if str(cur_eff or "").strip() in retired_vals:
                    updated[legacy_key] = target_val
                    if legacy_key not in upgraded_keys:
                        upgraded_keys.append(legacy_key)
                    changed = True
            if upgraded_keys:
                actions.append(
                    f"upgraded_trading_settings({len(upgraded_keys)} keys -> {CANONICAL_RELEASE_SUITE})"
                )
            if paused_preserved is not None:
                updated["ASTRA_TRADING_PAUSED"] = paused_preserved
            heal_actions = _heal_tier_thresholds_in_map(updated)
            if heal_actions:
                actions.extend(heal_actions)
                changed = True
            if changed:
                _atomic_write_json(settings_path, updated)
        else:
            # Fresh deployment without trading_settings.json: seed canonical release overrides.
            updated = dict(canonical_str)
            snap = env_snapshot()
            if "ASTRA_TRADING_PAUSED" in snap:
                updated["ASTRA_TRADING_PAUSED"] = snap["ASTRA_TRADING_PAUSED"]
            heal_actions = _heal_tier_thresholds_in_map(updated)
            if heal_actions:
                actions.extend(heal_actions)
            _atomic_write_json(settings_path, updated)
            actions.append(f"seeded_trading_settings({CANONICAL_RELEASE_SUITE})")

    load_into_environment(settings_path, (*RISK_ENV_KEYS, "ASTRA_ORDER_MODE", "ASTRA_TRADING_PAUSED"))
    try:
        risk_config.reload_risk_constants()
    except Exception as exc:
        _logger.warning("Failed to reload risk_constants during settings reconcile: %s", exc)
    return {"changed": bool(actions), "actions": actions}


def _reconcile_strategy_versions(
    root: Path,
    *,
    mode: str,
    release_id: str,
    prompt_sha: str,
    use_data_dir: bool = True,
) -> dict[str, Any]:
    from astra_backend import risk_config, strategy_workbench as wb
    from scripts.prompt_library import active_profile, get_profile, resolve_profile

    settings_path = config_path(root, use_data_dir=use_data_dir)
    sv_path = settings_path.with_name("strategy_versions.json")
    actions: list[str] = []
    if not sv_path.exists():
        return {"changed": False, "actions": actions}

    with file_lock(sv_path):
        state = wb._read(sv_path)
        active_map = dict(state.get("active") or {})
        versions = state.get("versions") or {}
        if not active_map:
            return {"changed": False, "actions": actions}

        changed = False
        for account, current_id in active_map.items():
            source = versions.get(current_id)
            if not isinstance(source, dict):
                continue

            is_v2 = wb._is_online_strategy(source)
            prompt_mode = str(source.get("prompt_mode") or "").strip().lower()
            is_pinned_prompt = prompt_mode == "pinned" and mode != "force"

            # Resolve fresh shipped prompt profile (respecting user local edits in prompt_library.local.json)
            profile_id = str(source.get("prompt_profile_id") or "").strip()
            try:
                fresh_profile = resolve_profile(get_profile(profile_id)) if profile_id else active_profile()
            except Exception:
                fresh_profile = active_profile()

            old_snap = source.get("prompt_snapshot") if isinstance(source.get("prompt_snapshot"), dict) else {}
            prompt_changed = (
                str(old_snap.get("trading_system") or "") != str(fresh_profile.get("trading_system") or "")
                or str(old_snap.get("trading_user") or "") != str(fresh_profile.get("trading_user") or "")
            )
            current_exit_policy = str(source.get("exit_policy") or "").strip().lower()
            chandelier_retired = (
                str(risk_config.current_values().get("ASTRA_CHANDELIER_4H_EXIT") or "0").strip().lower()
                in {"0", "false", ""}
            )
            retired_chandelier_exit = (
                not is_pinned_prompt
                and current_exit_policy == "chandelier"
                and chandelier_retired
            )
            current_risk_vals = {
                **risk_config.current_values(),
                **_effective_tier_settings(read_trading_settings(settings_path)),
            }
            conflicting_tier_keys = (
                _conflicting_tier_override_keys(source.get("risk_overrides"), current_risk_vals)
                if not is_pinned_prompt or mode == "force"
                else []
            )
            needs_upgrade = (
                (not is_v2)
                or (mode == "force")
                or (not is_pinned_prompt and prompt_changed)
                or (not is_pinned_prompt and str(source.get("release_id") or "") != release_id)
                or retired_chandelier_exit
                or bool(conflicting_tier_keys)
            )
            if not needs_upgrade:
                continue

            spec = {
                k: v for k, v in source.items()
                if k not in {"id", "created_at", "rules", "entry_policy"}
            }
            base_name = str(source.get("name") or "Portfolio V2").strip()
            if not is_v2 and not base_name.endswith("V2"):
                base_name = f"{base_name[:76]} V2"
            spec["name"] = base_name[:80]
            spec["mode"] = wb.ONLINE_STRATEGY_MODE
            spec["schema_version"] = wb.ONLINE_STRATEGY_MODE
            spec["parent_version_id"] = current_id
            spec["prompt_mode"] = "follow_baseline"
            spec["prompt_profile_id"] = fresh_profile.get("id") or profile_id or "allpattern_swing"
            spec["prompt_snapshot"] = fresh_profile
            # Preserve existing positions seamlessly across compatible release upgrades
            # so AI CLOSE_MARKET / UPDATE_SL instructions are not silently skipped.
            spec["position_handoff"] = "adopt_existing"
            spec["release_id"] = release_id
            spec["prompt_baseline_sha"] = prompt_sha
            spec["cadence_minutes"] = int(
                risk_config.current_values().get("ASTRA_AI_DECISION_INTERVAL_MINUTES")
                or spec.get("cadence_minutes")
                or 30
            )
            if spec["cadence_minutes"] not in {15, 30, 60, 120, 240}:
                spec["cadence_minutes"] = 30
            if (
                not spec.get("exit_policy")
                or retired_chandelier_exit
                or (mode == "force" and chandelier_retired and current_exit_policy == "chandelier")
            ):
                spec["exit_policy"] = "managed"
            if (retired_chandelier_exit or conflicting_tier_keys or mode == "force") and isinstance(spec.get("risk_overrides"), dict):
                cleaned_overrides = dict(spec["risk_overrides"])
                for legacy_key, (retired_vals, _target_val) in _LEGACY_RETIRED_TOGGLE_TARGETS.items():
                    if str(cleaned_overrides.get(legacy_key) or "").strip() in retired_vals:
                        cleaned_overrides.pop(legacy_key, None)
                for bad_tier_key in conflicting_tier_keys:
                    cleaned_overrides.pop(bad_tier_key, None)
                spec["risk_overrides"] = cleaned_overrides
            if not spec.get("counter_4h_policy") or (
                not is_pinned_prompt and str(spec.get("counter_4h_policy")).strip().lower() == "llm_decides"
            ):
                spec["counter_4h_policy"] = "strict_4h"
            spec["risk_snapshot"] = {**risk_config.current_values(), **(spec.get("risk_overrides") or {})}

            new_version = wb._store_version(state, spec)
            if new_version["id"] != current_id:
                wb._record_activation(
                    state,
                    account,
                    new_version["id"],
                    actor="system:release_migration",
                    reason=f"Auto strategy release upgrade -> {release_id}",
                    action="release_upgrade",
                )
                actions.append(
                    f"strategy_version({account}: {current_id[:8]} -> {new_version['id'][:8]})"
                )
                changed = True

        if changed:
            _atomic_write_json(sv_path, state)
    return {"changed": changed, "actions": actions}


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


def reconcile_deployed_strategy_release(
    *,
    root: Path | None = None,
    sync_mode: str | None = None,
    allow_in_tests: bool = False,
) -> dict[str, Any]:
    """Ensure a deployed instance runs the shipped strategy release rather than stale volume state."""
    if is_testing_env() and not allow_in_tests:
        return {"status": "skipped_testing"}

    mode = str(sync_mode or env_str("ASTRA_STRATEGY_RELEASE_SYNC") or "auto").strip().lower()
    if mode not in {"auto", "force", "off"}:
        mode = "auto"
    if mode == "off":
        return {"status": "disabled"}

    from scripts.prompt_library import baseline_fingerprint
    from scripts.risk_constants import STRATEGY_RELEASE_ID

    use_data_dir = root is None
    target_root = Path(root) if root is not None else ROOT
    state_path = _release_state_path(target_root, use_data_dir=use_data_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_sha = baseline_fingerprint()

    with file_lock(state_path):
        prev = _read_json_safe(state_path)
        prev_release = str(prev.get("applied_release_id") or "")
        prev_prompt_sha = str(prev.get("prompt_baseline_sha") or "")

        release_upgraded = prev_release != STRATEGY_RELEASE_ID
        prompt_upgraded = bool(prompt_sha and prev_prompt_sha != prompt_sha)
        if mode != "force" and not release_upgraded and not prompt_upgraded:
            settings_path = config_path(target_root, use_data_dir=use_data_dir)
            ts_heal = _heal_confidence_tier_thresholds(settings_path)
            pt_heal = _reconcile_position_trackers(target_root, mode=mode, use_data_dir=use_data_dir)
            healed_actions = [*ts_heal["actions"], *pt_heal["actions"]]
            if not healed_actions:
                return {
                    "status": "up_to_date",
                    "release_id": STRATEGY_RELEASE_ID,
                    "prompt_baseline_sha": prompt_sha,
                    "actions": [],
                }
            record = {
                **prev,
                "release_id": STRATEGY_RELEASE_ID,
                "applied_release_id": STRATEGY_RELEASE_ID,
                "prompt_baseline_sha": prompt_sha,
                "sync_mode": mode,
                "actions": [*list(prev.get("actions") or []), *healed_actions],
                "applied_at": datetime.now(timezone.utc).isoformat(),
            }
            _atomic_write_json(state_path, record)
            _out_log.info(
                "[Strategy Release] Healed stale state release=%s actions=[%s]",
                STRATEGY_RELEASE_ID,
                ", ".join(healed_actions),
            )
            return {"status": "synced", **record}

        settings_path = config_path(target_root, use_data_dir=use_data_dir)
        sv_path = settings_path.with_name("strategy_versions.json")
        snapshot_hash = ""
        if settings_path.exists() or sv_path.exists():
            snapshot_hash = _archive_pre_upgrade_snapshot(STRATEGY_RELEASE_ID, prev_release)

        ts_res = _reconcile_trading_settings(
            settings_path,
            mode=mode,
            release_upgraded=release_upgraded,
        )
        sv_res = _reconcile_strategy_versions(
            target_root,
            mode=mode,
            release_id=STRATEGY_RELEASE_ID,
            prompt_sha=prompt_sha,
            use_data_dir=use_data_dir,
        )
        pt_res = _reconcile_position_trackers(
            target_root,
            mode=mode,
            use_data_dir=use_data_dir,
        )

        actions = [*ts_res["actions"], *sv_res["actions"], *pt_res["actions"]]
        record = {
            "release_id": STRATEGY_RELEASE_ID,
            "applied_release_id": STRATEGY_RELEASE_ID,
            "previous_release_id": prev_release or None,
            "prompt_baseline_sha": prompt_sha,
            "sync_mode": mode,
            "pre_upgrade_snapshot_hash": snapshot_hash or None,
            "actions": actions,
            "applied_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_write_json(state_path, record)

    summary = ", ".join(actions) if actions else "baseline_verified"
    _out_log.info(
        "[Strategy Release] Synced release=%s prompt_sha=%s mode=%s actions=[%s]",
        STRATEGY_RELEASE_ID,
        prompt_sha or "none",
        mode,
        summary,
    )
    return {"status": "synced", **record}
