"""Tracker persistence, atomic JSON writes, signal journaling, entry diagnostics, and cycle disclosures."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import warnings
from typing import Any, Callable, Dict, Optional

from astra_backend.execution.risk_tiers import cycle_policy
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.risk_incidents import record_cycle as record_risk_cycle

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


class UnreadableTrackers(dict):
    """Marker dict returned when `position_trackers.json` exists but cannot be parsed."""


def preserve_file_owner(tmp_path: str, target_path: str, *, os_mod: Any = os) -> None:
    """When running as root, preserve target/dir uid:gid so non-root workers keep read access."""
    geteuid = getattr(os_mod, "geteuid", None)
    chown = getattr(os_mod, "chown", None)
    if not callable(geteuid) or not callable(chown):
        return
    try:
        if geteuid() != 0:
            return
        ref_path = target_path if os_mod.path.exists(target_path) else os_mod.path.dirname(os_mod.path.abspath(target_path))
        st = os_mod.stat(ref_path)
        if st.st_uid != 0 or st.st_gid != 0:
            chown(tmp_path, st.st_uid, st.st_gid)
    except OSError as exc:
        _logger.debug("Skipped preserving owner on %s: %s", target_path, exc)


def atomic_write_json(path: Any, payload: Any, *, os_mod: Any = os) -> None:
    """Atomically write JSON with 0600 permissions (mkstemp + fsync + os.replace)."""
    _dir = os_mod.path.dirname(os_mod.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix="." + os_mod.path.basename(path) + "-", dir=_dir)
    try:
        with os_mod.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os_mod.fsync(f.fileno())
        os_mod.chmod(tmp, 0o600)
        preserve_file_owner(tmp, path, os_mod=os_mod)
        os_mod.replace(tmp, path)
    except Exception:
        try:
            os_mod.unlink(tmp)
        except OSError as unlink_exc:
            _logger.debug("Temp cleanup unlink skipped for %s: %s", tmp, unlink_exc)
        raise


def load_trackers_state(tracker_file: str) -> Dict[str, Any]:
    """Read `position_trackers.json`; return `UnreadableTrackers` if present but corrupt."""
    if os.path.exists(tracker_file):
        try:
            with open(tracker_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as load_err:
            warnings.warn(
                f"[trader] 持仓追踪文件读取失败，本轮按「无在管持仓」继续"
                f"（高风险：移动止损/水位丢失；**加仓次数上限无法核验**；"
                f"且本轮拒绝覆盖该文件）: {load_err!r}",
                RuntimeWarning,
                stacklevel=2,
            )
            return UnreadableTrackers()
    return {}


def save_trackers_state(
    trackers: Dict[str, Any],
    *,
    tracker_file: str,
    write_json: Callable[[Any, Any], None],
) -> None:
    """Persist tracker state safely; refuse to overwrite if loaded state was unreadable."""
    if isinstance(trackers, UnreadableTrackers):
        warnings.warn(
            "[trader] 本轮持仓追踪状态不可读 ⇒ **拒绝落盘**（防止把其它持仓的水位/"
            "加仓计数覆盖成空）；请检查 " + os.path.basename(tracker_file),
            RuntimeWarning,
            stacklevel=2,
        )
        return
    try:
        write_json(tracker_file, trackers)
    except Exception as save_err:
        warnings.warn(
            f"[trader] 持仓追踪文件写入失败，本轮追踪状态未落盘"
            f"（下轮将按旧状态继续）: {save_err!r}",
            RuntimeWarning,
            stacklevel=2,
        )


def record_signal_snapshot_to_journal(
    snap: dict,
    *,
    journal_file: str,
    write_json: Callable[[Any, Any], None],
) -> None:
    """Atomically append an entry signal snapshot deduplicated by `(instId, side, entryTs)`."""
    try:
        journal = []
        if os.path.exists(journal_file):
            with open(journal_file, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
                if isinstance(raw, list):
                    journal = raw
        if isinstance(snap, dict):
            _inst = str(snap.get("instId") or "").strip()
            _side = str(snap.get("side") or "").strip().lower()
            try:
                _ets = int(float(snap.get("entryTs") or 0))
            except (TypeError, ValueError):
                _ets = 0
            if _inst and _ets > 0:
                journal = [
                    row for row in journal
                    if not (
                        isinstance(row, dict)
                        and str(row.get("instId") or "").strip() == _inst
                        and str(row.get("side") or "").strip().lower() == _side
                        and int(float(row.get("entryTs") or 0)) == _ets
                    )
                ]
        journal.append(snap)
        write_json(journal_file, journal[-500:])
    except Exception as exc:
        _out_log.warning("Failed to record signal snapshot: %s", exc)


def emit_entry_diagnostics_and_outcomes(
    *,
    entry_scan_ran: bool,
    all_factors: list[dict[str, Any]],
    brain_cache: Any,
    timestamp_full: str,
    log_file: str,
    data_dir: str,
    cancelled_limits: list[dict[str, Any]],
    env: Any,
    format_diagnostics_fn: Callable[[Any], str],
    record_outcomes_fn: Callable[..., list[dict[str, Any]]],
    write_json: Callable[[Any, Any], None],
) -> list[dict[str, Any]]:
    """Log per-symbol hold/reject diagnostics and record cycle entry outcomes (fail-soft)."""
    outcomes_ref: Dict[str, Any] = {}
    try:
        from scripts.trader.entry_execution import ENTRY_DIAGNOSTICS as _entry_diag, ENTRY_OUTCOMES

        outcomes_ref = ENTRY_OUTCOMES
        omitted = 0
        if isinstance(brain_cache, dict):
            omitted = sum(1 for f in all_factors if f.get("instId") not in brain_cache)
        if entry_scan_ran:
            detail = format_diagnostics_fn(_entry_diag) or "全标的均未产生观望"
            total_symbols = len(all_factors)
            audit_scope = f"全量 {total_symbols} 标的已审" if omitted == 0 else f"{total_symbols} 标的 · {omitted} 漏答兜底"
            line = f"[{timestamp_full}] 🔍 标的观望归因 ({audit_scope}): {detail}\n"
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(line)
            _out_log.info("%s", line.strip())
        _entry_diag.clear()
    except Exception as diag_err:
        _out_log.warning("[观望明细] 落盘失败（不影响交易）: %s", diag_err)

    try:
        return record_outcomes_fn(
            data_dir,
            decisions=brain_cache if entry_scan_ran else {},
            outcomes=outcomes_ref if entry_scan_ran else {},
            cancellations=cancelled_limits,
            env=env,
            write_json=write_json,
        )
    except Exception as exc:
        _out_log.warning("[entry outcomes] Could not record cycle: %s", type(exc).__name__)
        return []


def emit_cycle_disclosure(
    *,
    broken_venues: Any,
    entries_blocked: Any,
    session: Any,
    shape_violations: Optional[list[Any]] = None,
    health_block: str = "",
    risk_reason: str = "",
    env: Any = None,
    assessed: bool = True,
    decisions: Any = None,
    factors: Any = (),
    disclosure_file: str,
    payload_fn: Callable[..., Dict[str, Any]],
    summary_fn: Callable[[Dict[str, Any]], str],
    write_snapshot_fn: Callable[..., None],
    write_json: Callable[[Any, Any], None],
) -> None:
    """Build, log, and atomically write the cycle disclosure snapshot."""
    kwargs: Dict[str, Any] = {
        "broken_venues": broken_venues,
        "entries_blocked": entries_blocked,
        "session": session,
    }
    if shape_violations is not None:
        kwargs["shape_violations"] = shape_violations
    disc = payload_fn(**kwargs)
    if health_block:
        disc["health_block"] = health_block
    policy = cycle_policy(health_block or risk_reason, bool(entries_blocked), bool(disc.get("session_restricted")))
    disc.update(policy)
    if policy["entry_budget_pct"] < 100:
        disc.update(entries_blocked=not policy["entry_budget_pct"], clean=False)
    _out_log.info("%s", summary_fn(disc))
    write_snapshot_fn(path=disclosure_file, payload=disc, _atomic_write_json=write_json)
    if env is not None:
        from scripts.trader.entry_execution import ENTRY_OUTCOMES

        record_risk_cycle(env, disc, at_ms=time.time_ns() // 1_000_000, decisions=decisions, assessed=assessed,
                          outcomes=ENTRY_OUTCOMES if decisions else None, factors=factors)


def prune_trackers_state(trackers: Dict[str, Any], real_pos_dict: Dict[str, Any]) -> int:
    """Remove stale/non-universe trackers while preserving every live exchange position."""
    valid_keys = set()
    for inst_id, position in real_pos_dict.items():
        raw_pos = float(position.get("pos", 0) or 0)
        if abs(raw_pos) <= 0:
            continue
        raw_side = str(position.get("posSide") or position.get("side") or "net").lower()
        if raw_side not in ("long", "short"):
            raw_side = "long" if raw_pos > 0 else "short"
        valid_keys.add(f"{inst_id}_{raw_side}")
    removed = 0
    for key in list(trackers):
        if key not in valid_keys:
            trackers.pop(key, None)
            removed += 1
    return removed


def resolve_instrument_profile(
    inst: Dict[str, Any],
    asset_type: str,
    *,
    asset_class_profiles: Dict[str, Dict[str, Any]],
    logger: Any,
) -> Dict[str, Any]:
    """Merge per-instrument parameter overrides onto asset-class defaults."""
    base = dict(asset_class_profiles.get(asset_type, asset_class_profiles["crypto"]))
    for key in ("sl_atr_mult", "tp_atr_mult", "trailing_kick_in", "trailing_pullback", "entry_threshold", "min_profit_ratio"):
        raw = (inst or {}).get(key)
        try:
            if raw is not None and str(raw).strip() != "":
                base[key] = float(raw)
        except (TypeError, ValueError) as exc:
            logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return base
