"""Account-scoped multi-strategy parallel shadow portfolio configuration & comparison view.

Manages the master ON/OFF toggle, multi-selected shadow strategy versions (up to
``MAX_CONCURRENT_SHADOW_ARMS``), per-day USD cost budget circuit-breaker, primary
switch handoff (promoting a shadow arm or moving the previous primary into shadow),
and the unified primary-vs-shadow comparison payload.
"""
from __future__ import annotations

from datetime import datetime
from astra_backend.time_utils import BJ_TZ
from decimal import Decimal
from functools import wraps
import logging
from pathlib import Path
import time
from typing import Any, Optional

from astra_backend.file_locks import file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.shadow_experiments import experiment_ids
from astra_backend.shadow_report import _primary_baseline_summary, _adapter_report_summary, _evaluation_status, attach_receipts, comparison_details
from astra_backend import strategy_workbench as workbench
from astra_backend.shadow_runner import (
    MAX_CONCURRENT_SHADOW_ARMS,
    _account_arms_dir,
    _account_state_path,
    _account_slug,
    _arm_state_path,
    _read_session,
    _shadow_dir,
    list_shadow_arms,
    start_shadow_arm,
    stop_shadow_arm,
)
from astra_backend.strategy_workbench import (
    ONLINE_STRATEGY_MODE,
    get_version,
    list_versions,
    require_online_strategy,
)

_logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_INITIAL_EQUITY",
    "DEFAULT_RISK_RATIO",
    "DEFAULT_MAX_DAILY_COST_USD",
    "DEFAULT_MAX_COST_PER_ARM_USD",
    "DEFAULT_MAX_TOKENS_PER_ARM",
    "portfolio_config_exists",
    "get_shadow_portfolio_config",
    "update_shadow_portfolio",
    "enable_installed_shadows",
    "start_selected_arm",
    "stop_selected_arm",
    "toggle_shadow_portfolio",
    "reset_shadow_arm",
    "delete_shadow_arm",
    "handle_primary_strategy_switch",
    "record_daily_shadow_cost",
    "get_shadow_portfolio_view",
]

DEFAULT_INITIAL_EQUITY = 10_000.0
DEFAULT_RISK_RATIO = 0.015
DEFAULT_MAX_DAILY_COST_USD = 5.0
DEFAULT_MAX_COST_PER_ARM_USD = 5.0
DEFAULT_MAX_TOKENS_PER_ARM = 500_000


def _budget_day(now_ms: Optional[int] = None) -> str:
    ts = (now_ms / 1000.0) if now_ms is not None else time.time()
    return datetime.fromtimestamp(ts, tz=BJ_TZ).strftime("%Y-%m-%d")


def _portfolio_path(account: str, state_dir: Optional[Path] = None) -> Path:
    return _shadow_dir(state_dir) / _account_slug(account) / "portfolio.json"


def portfolio_config_exists(account: str, *, state_dir: Optional[Path] = None) -> bool:
    return _portfolio_path(account, state_dir).is_file()


def _default_portfolio(account: str, *, now_ms: Optional[int] = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "revision": 0,
        "account_key": str(account),
        "enabled": False,
        "selected_version_ids": [],
        "initial_equity": DEFAULT_INITIAL_EQUITY,
        "risk_ratio": DEFAULT_RISK_RATIO,
        "max_total_tokens_per_arm": DEFAULT_MAX_TOKENS_PER_ARM,
        "max_cost_usd_per_arm": DEFAULT_MAX_COST_PER_ARM_USD,
        "max_daily_cost_usd": DEFAULT_MAX_DAILY_COST_USD,
        "daily_cost_date": _budget_day(now_ms),
        "daily_cost_spent_usd": 0.0,
        "daily_budget_halted": False,
        "updated_at_ms": int(now_ms if now_ms is not None else time.time() * 1000),
        "updated_by": "",
    }


def _normalize_portfolio(raw: Optional[dict[str, Any]], account: str, *, now_ms: Optional[int] = None) -> dict[str, Any]:
    base = _default_portfolio(account, now_ms=now_ms)
    if not isinstance(raw, dict):
        return base
    out = {**base, **raw}
    if "daily_cost_date_utc" in out:
        out["daily_cost_date"] = out.pop("daily_cost_date_utc")
    out["account_key"] = str(account)
    out["enabled"] = bool(out.get("enabled", False))
    seen: set[str] = set()
    cleaned_ids: list[str] = []
    for raw_id in out.get("selected_version_ids") or []:
        vid = str(raw_id or "").strip()
        if vid and vid not in seen:
            seen.add(vid)
            cleaned_ids.append(vid)
    out["selected_version_ids"] = cleaned_ids[:MAX_CONCURRENT_SHADOW_ARMS]
    out["initial_equity"] = max(10.0, float(out.get("initial_equity") or DEFAULT_INITIAL_EQUITY))
    out["risk_ratio"] = min(0.2, max(0.001, float(out.get("risk_ratio") or DEFAULT_RISK_RATIO)))
    out["max_total_tokens_per_arm"] = max(10_000, int(out.get("max_total_tokens_per_arm") or DEFAULT_MAX_TOKENS_PER_ARM))
    out["max_cost_usd_per_arm"] = max(0.1, float(out.get("max_cost_usd_per_arm") or DEFAULT_MAX_COST_PER_ARM_USD))
    out["max_daily_cost_usd"] = max(0.1, float(out.get("max_daily_cost_usd") or DEFAULT_MAX_DAILY_COST_USD))
    today = _budget_day(now_ms)
    if str(out.get("daily_cost_date") or "") != today:
        out["daily_cost_date"] = today
        out["daily_cost_spent_usd"] = 0.0
        out["daily_budget_halted"] = False
    else:
        spent = max(0.0, float(out.get("daily_cost_spent_usd") or 0.0))
        out["daily_cost_spent_usd"] = round(spent, 6)
        out["daily_budget_halted"] = bool(spent >= out["max_daily_cost_usd"])
    return out


def _migrate_single(account, state_dir):
    """Adopt the old single-session ledger once, without overriding explicit selections."""
    source = _account_state_path(account, state_dir)
    if not source.is_file():
        return
    path = _portfolio_path(account, state_dir)
    with file_lock(path.with_suffix(".lock")), file_lock(source.with_suffix(".lock")):
        session = _read_session(source)
        if not session:
            return
        vid = session["candidate_version_id"]
        target = _arm_state_path(account, vid, state_dir)
        if target.exists():
            target = _arm_state_path(account, "legacy-" + session["session_id"], state_dir)
            session["status"] = "paused"
        current = _read_session(path)
        if current and vid not in current.get("selected_version_ids", []):
            session["status"] = "paused"
        if len([a for a in list_shadow_arms(account, state_dir=state_dir) if a["status"] == "active"]) >= MAX_CONCURRENT_SHADOW_ARMS:
            session["status"] = "paused"
        session["arm_id"] = target.stem
        session["legacy_single"] = True
        with file_lock(target.with_suffix(".lock")):
            _atomic_write_json(target, session)
            source.unlink()


def _serialized(fn):
    @wraps(fn)
    def locked(account, *args, **kwargs):
        path = _portfolio_path(account, kwargs.get("state_dir"))
        with file_lock(workbench._path()), file_lock(path.with_suffix(".lock")):
            return fn(account, *args, **kwargs)
    return locked


def get_shadow_portfolio_config(
    account: str,
    *,
    state_dir: Optional[Path] = None,
    now_ms: Optional[int] = None,
) -> dict[str, Any]:
    path = _portfolio_path(account, state_dir)
    _migrate_single(account, state_dir)
    raw = _read_session(path)
    if raw is None and path.exists():
        raise ValueError("Shadow portfolio is unreadable")
    cfg = _normalize_portfolio(raw, account, now_ms=now_ms)
    if raw is None:
        # Infer selected list from already-active legacy arms if any exist
        active_arms = [a for a in list_shadow_arms(account, state_dir=state_dir) if a.get("status") == "active"]
        if active_arms:
            cfg["enabled"] = True
            cfg["selected_version_ids"] = [
                str(a["candidate_version_id"])
                for a in active_arms
                if a.get("candidate_version_id")
            ][:MAX_CONCURRENT_SHADOW_ARMS]
    cfg["max_concurrent_arms"] = MAX_CONCURRENT_SHADOW_ARMS
    return cfg


def _set_arm_status(
    account: str,
    arm_id: str,
    new_status: str,
    *,
    state_dir: Optional[Path] = None,
    update_budget: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    path = _arm_state_path(account, arm_id, state_dir)
    if not path.is_file():
        return None
    with file_lock(path.with_suffix(".lock")):
        session = _read_session(path)
        if not session:
            return None
        session["status"] = new_status
        now_ms = int(time.time() * 1000)
        if new_status in {"paused", "stopped", "promoted"}:
            session["stopped_at_ms"] = now_ms
        elif new_status == "active":
            session["stopped_at_ms"] = None
            if isinstance(update_budget, dict):
                if "max_total_tokens" in update_budget:
                    session["max_total_tokens"] = int(update_budget["max_total_tokens"])
                if "max_cost_usd" in update_budget:
                    session["max_cost_usd"] = float(update_budget["max_cost_usd"])
                if "risk_ratio" in update_budget:
                    session["risk_ratio"] = float(update_budget["risk_ratio"])
                usage = session.get("token_usage")
                if isinstance(usage, dict) and float(usage.get("estimated_cost_usd") or 0.0) < float(session["max_cost_usd"]):
                    usage["budget_halted"] = False
        _atomic_write_json(path, session)
        rep = _adapter_report_summary(session)
        rep["arm_id"] = str(session.get("arm_id") or arm_id)
        return rep


def _ensure_arm_for_version(
    account: str,
    version_id: str,
    *,
    cfg: dict[str, Any],
    venue: str,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    matches = [a for a in list_shadow_arms(account, state_dir=state_dir)
               if a["candidate_version_id"] == version_id]
    arm_id = matches[0]["arm_id"] if matches else version_id
    path = _arm_state_path(account, arm_id, state_dir)
    existing = _read_session(path)
    budget_patch = {
        "max_total_tokens": int(cfg["max_total_tokens_per_arm"]),
        "max_cost_usd": float(cfg["max_cost_usd_per_arm"]),
        "risk_ratio": float(cfg["risk_ratio"]),
    }
    if existing is not None:
        resumed = _set_arm_status(
            account,
            arm_id,
            "active",
            state_dir=state_dir,
            update_budget=budget_patch,
        )
        if resumed is not None:
            return resumed
    primary = cfg.get("experiment_primary")
    modes = experiment_ids(primary, cfg.get("transition_at"))
    if version_id in modes.values():
        version = require_online_strategy(get_version(primary))
    else:
        version = require_online_strategy(get_version(version_id))
    return start_shadow_arm(
        account,
        version_id,
        arm_id=version_id,
        initial_equity=float(cfg["initial_equity"]),
        risk_ratio=float(cfg["risk_ratio"]),
        candidate_version=version,
        venue=venue,
        replace=True,
        max_total_tokens=int(cfg["max_total_tokens_per_arm"]),
        max_cost_usd=float(cfg["max_cost_usd_per_arm"]),
        state_dir=state_dir,
    )


def _sync_arms_to_selection(
    account: str,
    cfg: dict[str, Any],
    *,
    venue: str,
    state_dir: Optional[Path] = None,
) -> None:
    selected_set = set(cfg["selected_version_ids"])
    seen = set()
    # Pause any currently active arm that is no longer selected
    for arm in list_shadow_arms(account, state_dir=state_dir):
        arm_id = str(arm.get("arm_id") or "")
        vid = str(arm.get("candidate_version_id") or "")
        if not arm_id:
            continue
        if arm.get("status") == "active":
            if vid not in selected_set or vid in seen:
                _set_arm_status(account, arm_id, "paused", state_dir=state_dir)
            seen.add(vid)

    # Ensure every selected version has an active arm file (preserving prior equity/history if paused)
    for vid in cfg["selected_version_ids"]:
        _ensure_arm_for_version(account, vid, cfg=cfg, venue=venue, state_dir=state_dir)


@_serialized
def update_shadow_portfolio(
    account: str,
    *,
    enabled: Optional[bool] = None,
    selected_version_ids: Optional[list[str]] = None,
    expected_revision: int | None = None,
    initial_equity: Optional[float] = None,
    risk_ratio: Optional[float] = None,
    max_total_tokens_per_arm: Optional[int] = None,
    max_cost_usd_per_arm: Optional[float] = None,
    max_daily_cost_usd: Optional[float] = None,
    actor: str = "",
    venue: Optional[str] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Update multi-strategy parallel shadow selection, master toggle, and budget caps."""
    listing = list_versions(account)
    active_primary_id = listing.get("active_version")
    eff_venue = venue or (account.partition(":")[0] if ":" in account else "okx")

    path = _portfolio_path(account, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        cfg = get_shadow_portfolio_config(account, state_dir=state_dir)
        cfg.pop("max_concurrent_arms", None)
        if expected_revision is not None and expected_revision != cfg.get("revision", 0):
            raise workbench.StrategyChanged("Shadow selection changed. Refresh before saving.")
        cfg["revision"] = cfg.get("revision", 0) + 1
        if listing.get("activation_history"):
            cfg["transition_at"] = listing["activation_history"][0]["at"]
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if initial_equity is not None:
            if float(initial_equity) <= 0:
                raise ValueError("initial_equity must be positive")
            cfg["initial_equity"] = float(initial_equity)
        if risk_ratio is not None:
            if not (0.0 < float(risk_ratio) <= 0.2):
                raise ValueError("risk_ratio must be in (0, 0.2]")
            cfg["risk_ratio"] = float(risk_ratio)
        if max_total_tokens_per_arm is not None:
            cfg["max_total_tokens_per_arm"] = max(10_000, int(max_total_tokens_per_arm))
        if max_cost_usd_per_arm is not None:
            cfg["max_cost_usd_per_arm"] = max(0.1, float(max_cost_usd_per_arm))
        if max_daily_cost_usd is not None:
            cfg["max_daily_cost_usd"] = max(0.1, float(max_daily_cost_usd))

        modes = experiment_ids(active_primary_id, cfg.get("transition_at"))
        cfg["experiment_primary"] = active_primary_id
        if selected_version_ids is not None:
            deduped: list[str] = []
            seen: set[str] = set()
            for raw_id in selected_version_ids:
                vid = str(raw_id or "").strip()
                if not vid or vid in seen:
                    continue
                if active_primary_id and vid == active_primary_id:
                    raise ValueError("Active primary strategy cannot also be selected as a shadow suite")
                if vid in modes.values():
                    if expected_revision is None:
                        raise workbench.StrategyChanged("Refresh before selecting a simulated primary.")
                    require_online_strategy(get_version(active_primary_id))
                else:
                    require_online_strategy(get_version(vid))
                seen.add(vid)
                deduped.append(vid)
            if len(deduped) > MAX_CONCURRENT_SHADOW_ARMS:
                raise ValueError(f"At most {MAX_CONCURRENT_SHADOW_ARMS} shadow suites can be selected concurrently")
            cfg["selected_version_ids"] = deduped
        else:
            # Filter out active primary if it changed externally
            cfg["selected_version_ids"] = [
                vid for vid in cfg["selected_version_ids"]
                if not (active_primary_id and vid == active_primary_id)
            ]

        cfg = _normalize_portfolio(cfg, account)
        cfg["updated_at_ms"] = int(time.time() * 1000)
        cfg["updated_by"] = str(actor or "")
        _atomic_write_json(path, cfg)

    _sync_arms_to_selection(account, cfg, venue=eff_venue, state_dir=state_dir)
    return get_shadow_portfolio_view(account, state_dir=state_dir)


def toggle_shadow_portfolio(
    account: str,
    enabled: bool,
    *,
    actor: str = "",
    venue: Optional[str] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Quickly turn parallel shadow execution ON or OFF without losing selected suites or equity history."""
    return update_shadow_portfolio(
        account,
        enabled=bool(enabled),
        actor=actor,
        venue=venue,
        state_dir=state_dir,
    )


@_serialized
def enable_installed_shadows(account, version_ids, *, actor, expected_revision=None):
    """A full selection or a primary-only import must not start unrelated parked arms."""
    cfg = get_shadow_portfolio_config(account)
    if expected_revision is not None and cfg["revision"] != expected_revision:
        raise workbench.StrategyChanged("Shadow selection changed. Refresh before installing.")
    primary = list_versions(account)["active_version"]
    candidates = [vid for vid in version_ids if vid and vid != primary]
    if not candidates:
        raise workbench.StrategyChanged("The imported suite is already the primary. Shadow selection unchanged.")
    merged = list(dict.fromkeys([*cfg["selected_version_ids"], *candidates]))
    if len(merged) > MAX_CONCURRENT_SHADOW_ARMS:
        raise workbench.StrategyChanged("Suites imported. Not enough shadow slots. Existing selection unchanged.")
    return update_shadow_portfolio(account, enabled=True, selected_version_ids=merged, actor=actor,
                                   expected_revision=cfg.get("revision", 0))


def _save_legacy_selection(account, cfg, actor):
    cfg.pop("max_concurrent_arms", None)
    cfg.update(revision=cfg.get("revision", 0) + 1, updated_at_ms=int(time.time() * 1000), updated_by=actor)
    _atomic_write_json(_portfolio_path(account), cfg)


@_serialized
def start_selected_arm(account, version_id, *, actor, initial_equity, risk_ratio,
                       arm_id=None, legacy_single=False, replace=True):
    """Make legacy starts visible to the same scheduler as portfolio edits."""
    version = require_online_strategy(get_version(version_id))
    listing = list_versions(account)
    if version_id == listing["active_version"]:
        raise ValueError("Active primary strategy cannot also be a shadow suite")
    cfg = get_shadow_portfolio_config(account)
    arms = list_shadow_arms(account)
    previous = next((a for a in arms if a["legacy_single"] and a["status"] == "active"), None) if legacy_single else None
    if previous and not replace:
        raise ValueError("Stop the current shadow session before starting another")
    existing = next((a for a in arms if a["candidate_version_id"] == version_id), None)
    target = arm_id or (existing["arm_id"] if existing else version_id)
    if (existing and existing["arm_id"] != target) or target != _arm_state_path(account, target).stem:
        raise ValueError("Invalid or conflicting shadow arm identifier")
    if any(a["arm_id"] == target and a["candidate_version_id"] != version_id for a in arms):
        raise ValueError("Shadow arm identifier is already in use")
    selected = cfg["selected_version_ids"]
    if previous and previous["candidate_version_id"] in selected:
        selected.remove(previous["candidate_version_id"])
    if version_id not in selected:
        selected.append(version_id)
    if len(selected) > MAX_CONCURRENT_SHADOW_ARMS:
        raise ValueError("Too many shadow suites")
    if previous and previous["arm_id"] != target:
        stop_shadow_arm(account, previous["arm_id"])
    report = start_shadow_arm(
        account, version_id, arm_id=target, legacy_single=legacy_single, replace=replace,
        initial_equity=initial_equity, risk_ratio=risk_ratio, candidate_version=version,
        venue=account.partition(":")[0], max_total_tokens=cfg["max_total_tokens_per_arm"],
        max_cost_usd=cfg["max_cost_usd_per_arm"],
    )
    if listing.get("activation_history"):
        cfg["transition_at"] = listing["activation_history"][0]["at"]
    cfg["enabled"] = True
    _save_legacy_selection(account, cfg, actor)
    return report


@_serialized
def stop_selected_arm(account, arm_id=None, *, actor):
    cfg = get_shadow_portfolio_config(account)
    if arm_id is None:
        arm_id = next((a["arm_id"] for a in list_shadow_arms(account)
                       if a["legacy_single"] and a["status"] == "active"), None)
    if not arm_id or arm_id != _arm_state_path(account, arm_id).stem:
        return None
    report = stop_shadow_arm(account, arm_id)
    if report and report["candidate_version_id"] in cfg["selected_version_ids"]:
        cfg["selected_version_ids"].remove(report["candidate_version_id"])
        _save_legacy_selection(account, cfg, actor)
    return report


@_serialized
def reset_shadow_arm(
    account: str,
    arm_id: str,
    *,
    initial_equity: Optional[float] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Reset one shadow arm's virtual balance, positions, trades, and equity curve."""
    path = _arm_state_path(account, arm_id, state_dir)
    existing = _read_session(path)
    if existing is None:
        raise ValueError(f"Shadow arm not found: {arm_id}")
    cfg = get_shadow_portfolio_config(account, state_dir=state_dir)
    vid = str(existing.get("candidate_version_id") or arm_id)
    try:
        version = get_version(vid)
    except ValueError:
        version = dict(existing.get("candidate_version") or {})
    eq = float(initial_equity if initial_equity is not None else existing.get("initial_equity") or cfg["initial_equity"])
    venue = str(existing.get("venue") or (account.partition(":")[0] if ":" in account else "okx"))
    prev_status = str(existing.get("status") or "active")
    rep = start_shadow_arm(
        account,
        vid,
        arm_id=arm_id,
        initial_equity=eq,
        risk_ratio=float(existing.get("risk_ratio") or cfg["risk_ratio"]),
        candidate_version=version,
        venue=venue,
        replace=True,
        max_total_tokens=int(cfg["max_total_tokens_per_arm"]),
        max_cost_usd=float(cfg["max_cost_usd_per_arm"]),
        state_dir=state_dir,
        status=prev_status,
        legacy_single=bool(existing.get("legacy_single")),
    )
    if prev_status != "active":
        updated = _set_arm_status(account, arm_id, prev_status, state_dir=state_dir)
        if updated is not None:
            rep = updated
    return rep


@_serialized
def delete_shadow_arm(
    account: str,
    arm_id: str,
    *,
    actor: str = "",
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Remove a shadow arm file and unselect it from the portfolio."""
    path = _arm_state_path(account, arm_id, state_dir)
    existing = _read_session(path)
    if existing is None:
        raise ValueError(f"Shadow arm not found: {arm_id}")
    vid = str(existing.get("candidate_version_id") or arm_id)

    p_path = _portfolio_path(account, state_dir)
    if p_path.is_file():
        with file_lock(p_path.with_suffix(".lock")):
            cfg = _normalize_portfolio(_read_session(p_path), account)
            cfg["selected_version_ids"] = [x for x in cfg["selected_version_ids"] if x not in {arm_id, vid}]
            cfg["revision"] = cfg.get("revision", 0) + 1
            cfg["updated_at_ms"] = int(time.time() * 1000)
            cfg["updated_by"] = str(actor or "")
            _atomic_write_json(p_path, cfg)

    lock_path = path.with_suffix(".lock")
    with file_lock(lock_path):
        if path.is_file():
            path.unlink()
    return get_shadow_portfolio_view(account, state_dir=state_dir)


def reconcile_transition(account, entry, *, state_dir=None):
    path = _portfolio_path(account, state_dir)
    if not entry or (not entry.get("move_previous_to_shadow") and not path.parent.exists()
                     and not _account_state_path(account, state_dir).exists()):
        return
    with file_lock(path.with_suffix(".lock")):
        if (_read_session(path) or {}).get("transition_at") == entry["at"]:
            return
        handle_primary_strategy_switch(
            account, entry.get("from_version"), entry.get("to_version"),
            move_old_to_shadow=entry.get("move_previous_to_shadow", False),
            actor=entry.get("actor", ""), state_dir=state_dir, transition_at=entry["at"],
        )


def handle_primary_strategy_switch(
    account: str,
    old_version_id: Optional[str],
    new_version_id: Optional[str],
    *,
    move_old_to_shadow: bool = False,
    transition_at: str | None = None,
    actor: str = "",
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Keep shadow portfolio consistent after switching or rolling back the active primary suite."""
    p_path = _portfolio_path(account, state_dir)
    arms_dir = _account_arms_dir(account, state_dir)
    _migrate_single(account, state_dir)
    has_portfolio = p_path.is_file()
    has_arms = arms_dir.is_dir() and any(arms_dir.glob("*.json"))
    if not has_portfolio and not has_arms and not move_old_to_shadow:
        if transition_at:
            return {}
        return get_shadow_portfolio_view(account, state_dir=state_dir)

    eff_venue = account.partition(":")[0] if ":" in account else "okx"
    p_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p_path.with_suffix(".lock")):
        cfg = get_shadow_portfolio_config(account, state_dir=state_dir)
        cfg.pop("max_concurrent_arms", None)
        selected = [vid for vid in cfg["selected_version_ids"] if not vid.startswith("sim-")]
        changed = selected != cfg["selected_version_ids"]
        cfg["experiment_primary"] = new_version_id
        for arm in list_shadow_arms(account, state_dir=state_dir):
            if arm["candidate_version_id"].startswith("sim-") and arm["status"] == "active":
                _set_arm_status(account, arm["arm_id"], "paused", state_dir=state_dir)

        if new_version_id and new_version_id in selected:
            selected = [vid for vid in selected if vid != new_version_id]
            changed = True

        # Mark any matching shadow arm for the newly promoted primary as 'promoted'
        for arm in list_shadow_arms(account, state_dir=state_dir):
            if new_version_id and arm.get("candidate_version_id") == new_version_id and arm.get("status") == "active":
                _set_arm_status(account, str(arm["arm_id"]), "promoted", state_dir=state_dir)
            elif arm["status"] == "promoted" and arm["candidate_version_id"] != new_version_id:
                _set_arm_status(account, str(arm["arm_id"]), "paused", state_dir=state_dir)

        if (
            move_old_to_shadow
            and old_version_id
            and old_version_id != new_version_id
            and old_version_id not in selected
            and len(selected) < MAX_CONCURRENT_SHADOW_ARMS
        ):
            try:
                old_ver = get_version(old_version_id)
                if old_ver.get("mode") == ONLINE_STRATEGY_MODE:
                    selected.append(old_version_id)
                    changed = True
            except ValueError as exc:
                _logger.debug("Skipping move_old_to_shadow for %s: %s", old_version_id, exc)

        if move_old_to_shadow and old_version_id in selected:
            _ensure_arm_for_version(account, old_version_id, cfg=cfg, venue=eff_venue, state_dir=state_dir)
        if transition_at:
            cfg["transition_at"] = transition_at
        if changed or has_portfolio or transition_at:
            cfg["selected_version_ids"] = selected[:MAX_CONCURRENT_SHADOW_ARMS]
            cfg["revision"] = cfg.get("revision", 0) + 1
            cfg["updated_at_ms"] = int(time.time() * 1000)
            cfg["updated_by"] = str(actor or "")
            _atomic_write_json(p_path, cfg)

    if transition_at:
        return cfg
    return get_shadow_portfolio_view(account, state_dir=state_dir)


def record_daily_shadow_cost(
    account: str,
    delta_usd: float | Decimal,
    *,
    now_ms: Optional[int] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Atomically increment Beijing daily shadow LLM spend and update daily_budget_halted."""
    path = _portfolio_path(account, state_dir)
    if not path.is_file():
        return get_shadow_portfolio_config(account, state_dir=state_dir, now_ms=now_ms)
    with file_lock(path.with_suffix(".lock")):
        cfg = _normalize_portfolio(_read_session(path), account, now_ms=now_ms)
        if delta_usd > 0:
            cfg["daily_cost_spent_usd"] = float(Decimal(str(cfg["daily_cost_spent_usd"])) + Decimal(str(delta_usd)))
            cfg["daily_budget_halted"] = bool(cfg["daily_cost_spent_usd"] >= cfg["max_daily_cost_usd"])
            _atomic_write_json(path, cfg)
        return cfg


def reserve_daily_cost(account, version_id, amount: Decimal, *, state_dir, now_ms):
    """Reserve before dispatch. Interrupted and unpriced calls retain their estimate."""
    path = _portfolio_path(account, state_dir)
    lock = path.with_suffix(".lock")
    with file_lock(lock):
        cfg = get_shadow_portfolio_config(account, state_dir=state_dir, now_ms=now_ms)
        spent = Decimal(str(cfg["daily_cost_spent_usd"]))
        if (not cfg["enabled"] or version_id not in cfg["selected_version_ids"]
                or spent + amount > Decimal(str(cfg["max_daily_cost_usd"]))):
            return None
        cfg["daily_cost_spent_usd"] = float(spent + amount)
        _atomic_write_json(path, cfg)

    def settle(actual: Decimal):
        with file_lock(lock):
            current = _read_session(path)
            if not current or current.get("daily_cost_date") != cfg["daily_cost_date"]:
                return
            balance = Decimal(str(current["daily_cost_spent_usd"])) - amount + actual
            current["daily_cost_spent_usd"] = float(max(Decimal(0), balance))
            _atomic_write_json(path, current)
    return settle


def get_shadow_portfolio_view(
    account: str,
    *,
    window: str = "common",
    candidate: str | None = None,
    simulated: bool = False,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Build the unified primary-vs-shadow arena view for the Strategy Run tab."""
    from astra_backend.shadow_comparison import compare, recent_trades, yesterday_report

    with file_lock(workbench._path()):
        listing = list_versions(account)
        history = listing.get("activation_history") or []
        if history:
            reconcile_transition(account, history[0], state_dir=state_dir)
        cfg = get_shadow_portfolio_config(account, state_dir=state_dir)
    now_ms = int(time.time() * 1000)
    # Resolve the shared model once, outside the configuration lock.
    default_model = listing.get("active_model_status") or {}
    if default_model.get("model_mode") != "follow_active":
        default_model = workbench.describe_strategy_model_status({"model_mode": "follow_active"})
    model_ready = default_model["status"] != "unavailable"
    selected_set = set(cfg["selected_version_ids"])

    directory = _account_arms_dir(account, state_dir).parent
    sessions = {}
    enriched_arms: list[dict[str, Any]] = []
    for path in sorted((directory / "arms").glob("*.json")):
        session = _read_session(path)
        if not session:
            continue
        arm = _adapter_report_summary(session)
        arm["arm_id"] = str(session.get("arm_id") or path.stem)
        vid = arm["candidate_version_id"]
        is_selected = vid in selected_set and vid != listing["active_version"] and arm["status"] == "active"
        ready = model_ready
        if is_selected:
            sessions[vid] = session
            version = session.get("candidate_version") or {}
            if version.get("model_mode") != "follow_active":
                ready = workbench.describe_strategy_model_status(version)["status"] != "unavailable"
        eff_status = str(arm.get("status") or "stopped")
        if is_selected and not cfg["enabled"] and eff_status == "active":
            eff_status = "paused_by_master"
        elif is_selected and cfg.get("daily_budget_halted") and eff_status == "active":
            eff_status = "budget_halted"
        elif is_selected and (arm.get("token_usage") or {}).get("budget_halted"):
            eff_status = "budget_halted"
        elif is_selected and not ready:
            eff_status = "model_missing"
        elif is_selected and arm.get("last_error"):
            eff_status = "error"
        elif is_selected:
            eff_status = _evaluation_status(arm, path, now_ms)
        elif not is_selected and (eff_status == "active" or
                                  (eff_status == "promoted" and vid != listing["active_version"])):
            eff_status = "paused"
        last = arm.get("last_llm_eval_at_ms")
        enriched_arms.append({
            "comparisons": comparison_details(session) if is_selected else [],
            "recent_trades": recent_trades(session),
            "next_eval_at_ms": last + int(arm.get("cadence_minutes") or 15) * 60_000 if last and eff_status == "active" else None,
            **arm,
            "is_selected": is_selected,
            "effective_status": eff_status,
        })

    attach_receipts(account, enriched_arms)
    activation = history[0]["at"] if history else None
    modes = experiment_ids(listing["active_version"], activation)
    mirror = modes.get("mirror") if simulated else None
    if candidate and (candidate not in sessions or candidate == mirror):
        raise ValueError("Select an active shadow candidate")
    subset = {k: v for k, v in sessions.items() if not candidate or k in (candidate, mirror)}
    comparison = compare(directory, listing["active_version"], subset, window=window, now_ms=now_ms,
                         activation=activation, simulated_id=mirror)
    if simulated and mirror not in sessions:
        raise ValueError("No simulated primary available")
    for item in enriched_arms:
        row = comparison["rows"].get(item["candidate_version_id"], {})
        item["alpha_vs_live_pct"] = row.get("alpha_pct") if item["is_selected"] and not simulated else None
    enriched_arms.sort(key=lambda a: not a["is_selected"])
    return {
        "account_scope": account,
        "portfolio": cfg,
        "as_of_ms": now_ms,
        "default_model_ready": model_ready,
        "primary": _primary_baseline_summary(account, listing, comparison),
        "delivery": _read_session(directory / "delivery.json") or {},
        "experiments": modes,
        "comparison": comparison,
        "daily_report": yesterday_report(directory, now_ms),
        "arms": enriched_arms,
    }
