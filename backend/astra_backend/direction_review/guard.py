"""Runtime direction pause persistence, pre-submission guard, and E-switch execution parity."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import logging
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Optional

from astra_backend.config import env_bool, env_int, env_str, resolve_data_dir
from astra_backend.exchanges.base import canonical_base

from .evidence import (
    BAR_MS,
    CORE,
    SIDES,
    Pause,
    VerifiedWatch,
    advance,
    build_direction_evidence_token,
    classify,
    timing_issue,
)

_logger = logging.getLogger(__name__)

DEFAULT_PAUSE_DB_NAME = "direction_pause.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS direction_pauses (
    venue TEXT NOT NULL,
    account_key TEXT NOT NULL,
    environment TEXT NOT NULL,
    strategy_version_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    last_ms INTEGER NOT NULL,
    since_ms INTEGER,
    clean_close_ms INTEGER,
    reason TEXT NOT NULL,
    evidence_version TEXT NOT NULL DEFAULT '',
    updated_ms INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (venue, account_key, environment, strategy_version_id, symbol, side)
)
"""


def direction_pause_enabled() -> bool:
    """Opt-in runtime G switch (default OFF)."""
    return env_bool("ASTRA_DIRECTION_PAUSE_ENABLED", False)


def direction_pause_release_bars() -> int:
    """Number of distinct clean 15m closes required for backup release (1 or 2)."""
    raw = env_int("ASTRA_DIRECTION_PAUSE_RELEASE_BARS", 1)
    return 2 if raw >= 2 else 1


def pullback_breadth_no_ioc_enabled() -> bool:
    """Opt-in runtime E switch (default OFF)."""
    return env_bool("ASTRA_PULLBACK_BREADTH_NO_IOC", False)


def direction_experiment_arm() -> str:
    """Optional experiment arm tag isolating shared-signal bus publication (default empty)."""
    return env_str("ASTRA_DIRECTION_EXPERIMENT_ARM", "").strip()


def resolve_pause_db_path(data_dir: Optional[str | Path] = None) -> Path:
    base = Path(data_dir) if data_dir is not None else resolve_data_dir()
    return base / DEFAULT_PAUSE_DB_NAME


def build_pool_from_packages(packages: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Normalize runtime brain packages into the exact pool structure consumed by classify()/timing_issue()."""
    pool: dict[str, dict[str, Any]] = {}
    for pkg in packages or ():
        if not isinstance(pkg, dict):
            continue
        inst_id = str(pkg.get("instId") or pkg.get("symbol") or "").strip()
        if not inst_id:
            continue
        base = canonical_base(inst_id)
        if base not in CORE:
            continue
        raw_bars = pkg.get("closed_15m_evidence")
        if not isinstance(raw_bars, list) or not raw_bars:
            closes = pkg.get("entry_watch_closes")
            if isinstance(closes, (list, tuple)) and closes:
                converted = []
                for item in closes:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        try:
                            ts_i = int(item[0])
                            px_d = Decimal(str(item[1]))
                            converted.append([ts_i, px_d])
                        except (ArithmeticError, TypeError, ValueError) as exc:
                            _logger.debug("Ignored malformed 15m close %r: %s", item, exc)
                raw_bars = converted
        norm_row = dict(pkg)
        if isinstance(raw_bars, list):
            norm_row["closed_15m_evidence"] = raw_bars
        pool[base] = norm_row
    return pool


class DirectionPauseStore:
    """Isolated SQLite store for direction pauses with optimistic versioned updates."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(_SCHEMA_SQL)
        return conn

    def get_pause(
        self,
        *,
        venue: str,
        account_key: str,
        environment: str,
        strategy_version_id: str,
        symbol: str,
        side: str,
    ) -> tuple[Pause, int, str]:
        """Return (Pause, row_version, reason). Raises sqlite3.Error on corrupt DB."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT last_ms, since_ms, clean_close_ms, version, reason
                   FROM direction_pauses
                   WHERE venue=? AND account_key=? AND environment=?
                     AND strategy_version_id=? AND symbol=? AND side=?""",
                (venue, account_key, environment, strategy_version_id, symbol, side),
            ).fetchone()
        if row is None:
            return Pause(), 0, "baseline"
        return (
            Pause(
                last_ms=int(row["last_ms"]),
                since_ms=int(row["since_ms"]) if row["since_ms"] is not None else None,
                clean_close_ms=int(row["clean_close_ms"]) if row["clean_close_ms"] is not None else None,
            ),
            int(row["version"]),
            str(row["reason"] or ""),
        )

    def update_pause(
        self,
        *,
        venue: str,
        account_key: str,
        environment: str,
        strategy_version_id: str,
        symbol: str,
        side: str,
        next_pause: Pause,
        expected_version: int,
        reason: str,
        evidence_version: str,
        updated_ms: int,
    ) -> bool:
        """Compare-and-swap update using version column. Returns True on commit, False on version conflict."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if expected_version == 0:
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO direction_pauses (
                               venue, account_key, environment, strategy_version_id,
                               symbol, side, last_ms, since_ms, clean_close_ms,
                               reason, evidence_version, updated_ms, version
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                        (
                            venue, account_key, environment, strategy_version_id,
                            symbol, side, next_pause.last_ms, next_pause.since_ms,
                            next_pause.clean_close_ms, reason, evidence_version, updated_ms,
                        ),
                    )
                    committed = cur.rowcount == 1
                else:
                    cur = conn.execute(
                        """UPDATE direction_pauses
                           SET last_ms=?, since_ms=?, clean_close_ms=?,
                               reason=?, evidence_version=?, updated_ms=?, version=version+1
                           WHERE venue=? AND account_key=? AND environment=?
                             AND strategy_version_id=? AND symbol=? AND side=? AND version=?""",
                        (
                            next_pause.last_ms, next_pause.since_ms, next_pause.clean_close_ms,
                            reason, evidence_version, updated_ms,
                            venue, account_key, environment, strategy_version_id,
                            symbol, side, expected_version,
                        ),
                    )
                    committed = cur.rowcount == 1
                conn.execute("COMMIT")
                return committed
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_paused_pairs(
        self,
        *,
        venue: str,
        account_key: str,
        environment: str,
        strategy_version_id: Optional[str] = None,
    ) -> set[tuple[str, str]]:
        """Return currently paused (symbol, side) pairs for this account scope."""
        with closing(self._connect()) as conn:
            if strategy_version_id is not None:
                rows = conn.execute(
                    """SELECT symbol, side FROM direction_pauses
                       WHERE venue=? AND account_key=? AND environment=?
                         AND strategy_version_id=? AND since_ms IS NOT NULL""",
                    (venue, account_key, environment, strategy_version_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT symbol, side FROM direction_pauses
                       WHERE venue=? AND account_key=? AND environment=?
                         AND since_ms IS NOT NULL""",
                    (venue, account_key, environment),
                ).fetchall()
        return {(str(r["symbol"]), str(r["side"])) for r in rows}


def direction_prompt_feedback(
    packages: list[dict], context: dict, version_id: str, *, data_dir: str | Path | None = None,
) -> str:
    """Describe the last committed pause and current conflicts without advancing either."""
    if not direction_pause_enabled():
        return ""
    scope = {key: str(context.get(key) or "") for key in ("venue", "account_key", "environment")}
    store = DirectionPauseStore(resolve_pause_db_path(data_dir))
    try:
        paused = store.list_paused_pairs(**scope, strategy_version_id=version_id)
    except (sqlite3.Error, OSError):
        _logger.warning("Direction prompt pause lookup unavailable")
        return "Direction pause status unavailable. WAIT on new entries. Manage existing positions normally."
    pool = build_pool_from_packages(packages)
    conflicts, waiting = [], []
    for symbol in CORE:
        for action, side in SIDES.items():
            ev = classify(pool, symbol, side)
            if ev.issue:
                return "Direction evidence incomplete. WAIT on new core entries. Manage existing positions normally."
            label = f"{symbol} {action}"
            if ev.group == "both":
                conflicts.append(f"{label} ({ev.opposed}/4)")
            if (symbol, side) in paused:
                waiting.append(label)
    if not conflicts and not waiting:
        return ""
    return (
        "[Direction guard / entry only] 1H and >=3/4 VWAP opposed: "
        + (", ".join(conflicts) or "none")
        + ". Previously paused: " + (", ".join(waiting) or "none")
        + ". For double opposition use WAIT with verifiable entry_watches. Do not reverse by default. "
        "Once opposition clears, a valid fresh confirmed 15m watch within its price band allows recheck. "
        f"Otherwise wait for {direction_pause_release_bars()} consecutive clean new 15m closes "
        "and reapply on the following decision. Existing position protection remains mandatory."
    )


def _verified_watch_from_decision(decision: dict[str, Any]) -> VerifiedWatch | None:
    guard = decision.get("entry_watch_guard")
    if not isinstance(guard, dict):
        return None
    created = guard.get("created_ms")
    confirmed = guard.get("confirmed_ms")
    valid_until = guard.get("valid_until_ms")
    if all(type(x) is int for x in (created, confirmed, valid_until)):
        return VerifiedWatch(created_ms=created, confirmed_ms=confirmed, valid_until_ms=valid_until)
    return None


def annotate_and_apply_direction_guard(
    *,
    plan: dict[str, Any],
    packages: Iterable[dict[str, Any]],
    venue: str,
    account_key: str,
    environment: str,
    strategy_version_id: str,
    as_of_ms: int,
    completed_ms: int,
    data_dir: Optional[str | Path] = None,
    enforce_pause: Optional[bool] = None,
    release_bars: Optional[int] = None,
) -> dict[str, Any]:
    """Attach point-in-time direction evidence to decisions and (when enabled) enforce G pause."""
    decisions = plan.get("decisions") if isinstance(plan, dict) else None
    if not isinstance(decisions, dict):
        return {"enforced": False, "paused": []}

    pool = build_pool_from_packages(packages)
    enforce = direction_pause_enabled() if enforce_pause is None else bool(enforce_pause)
    r_bars = direction_pause_release_bars() if release_bars is None else int(release_bars)
    store = DirectionPauseStore(resolve_pause_db_path(data_dir)) if enforce else None
    paused_out: list[tuple[str, str, str]] = []

    by_base_inst: dict[str, str] = {}
    for inst_id in decisions:
        base = canonical_base(str(inst_id))
        if base in CORE:
            by_base_inst[base] = str(inst_id)

    for symbol in CORE:
        inst_id = by_base_inst.get(symbol)
        decision = decisions.get(inst_id) if inst_id else None
        action = str(decision.get("action") or "WAIT").upper() if isinstance(decision, dict) else "WAIT"
        planned_side = SIDES.get(action)

        for side in SIDES.values():
            token = build_direction_evidence_token(
                pool, symbol, side,
                as_of_ms=as_of_ms, completed_ms=completed_ms,
                strategy_version_id=strategy_version_id,
            )
            proposed = planned_side == side
            if proposed and isinstance(decision, dict):
                decision["direction_review_evidence"] = token

            if not enforce or store is None:
                continue

            try:
                ev = classify(pool, symbol, side)
                t_issue = "future_snapshot" if as_of_ms > completed_ms else timing_issue(pool, as_of_ms, completed_ms)
                watch = _verified_watch_from_decision(decision) if (proposed and isinstance(decision, dict)) else None
                for _attempt in range(3):
                    prior, ver, _ = store.get_pause(
                        venue=venue, account_key=account_key, environment=environment,
                        strategy_version_id=strategy_version_id, symbol=symbol, side=side,
                    )
                    nxt, reason = advance(
                        prior, ev, completed_ms=completed_ms, issue=t_issue,
                        proposed=proposed, watch=watch, release_bars=r_bars,
                    )
                    if store.update_pause(
                        venue=venue, account_key=account_key, environment=environment,
                        strategy_version_id=strategy_version_id, symbol=symbol, side=side,
                        next_pause=nxt, expected_version=ver, reason=reason,
                        evidence_version=token["evidence_version"], updated_ms=completed_ms,
                    ):
                        break
                else:
                    reason = "pause_store_conflict"
            except Exception as exc:
                _logger.warning("Direction pause store error for %s/%s: %s", symbol, side, exc)
                reason = "pause_store_unreadable"

            if proposed and isinstance(decision, dict):
                token["pause_reason"] = reason
                if reason in (
                    "wait_conflict", "wait_fresh_close", "wait_second_close",
                    "released_next_decision", "unavailable",
                    "pause_store_conflict", "pause_store_unreadable",
                ):
                    paused_out.append((symbol, side, reason))
                    decision.update(
                        action="WAIT",
                        original_action=decision.get("original_action") or action,
                        gate_blocked=True,
                        gate_reason=f"direction_pause:{reason}",
                        summary_reason=f"方向复核暂停开仓({reason})",
                    )

    return {"enforced": enforce, "paused": paused_out}


def should_forbid_pullback_ioc(
    exec_style: str,
    ctx: Optional[dict[str, Any]],
    venue_ctx: Optional[dict[str, Any]],
    *,
    enabled: Optional[bool] = None,
) -> bool:
    """Return True when E switch forbids upgrading a pullback_limit order to IOC under breadth conflict."""
    is_on = pullback_breadth_no_ioc_enabled() if enabled is None else bool(enabled)
    if not is_on:
        return False
    if str(exec_style or "").strip().lower() != "pullback_limit":
        return False
    for holder in (ctx, venue_ctx):
        if not isinstance(holder, dict):
            continue
        ev = holder.get("direction_review_evidence")
        if isinstance(ev, dict):
            if ev.get("breadth_opposed") is True or ev.get("group") in ("both", "breadth"):
                return True
        if holder.get("direction_breadth_opposed") is True:
            return True
    return False


def validate_runtime_direction_guard(
    *,
    inst_id: str,
    pos_side: str,
    ctx: dict[str, Any],
    venue: str,
    account_key: str,
    environment: str,
    now_ms: int,
    data_dir: Optional[str | Path] = None,
    enabled: Optional[bool] = None,
) -> tuple[bool, str]:
    """Final pre-submission check (no bypass for first entry, scale-in, or trial orders)."""
    is_on = direction_pause_enabled() if enabled is None else bool(enabled)
    if not is_on:
        return True, ""
    base = canonical_base(inst_id)
    if base not in CORE:
        return True, ""
    side = str(pos_side or "").strip().lower()
    if side not in ("long", "short"):
        return False, "direction_pause:invalid_side"

    token = ctx.get("direction_review_evidence")
    if not isinstance(token, dict):
        return False, "direction_pause:missing_evidence"
    if token.get("symbol") != base or token.get("side") != side:
        return False, "direction_pause:evidence_scope_mismatch"
    if token.get("issue"):
        return False, f"direction_pause:evidence_issue:{token['issue']}"
    valid_until = token.get("valid_until_ms")
    if type(valid_until) is not int or now_ms >= valid_until:
        return False, "direction_pause:evidence_expired"

    strat_ver = str(token.get("strategy_version_id") or "")
    try:
        store = DirectionPauseStore(resolve_pause_db_path(data_dir))
        pause, _, reason = store.get_pause(
            venue=venue, account_key=account_key, environment=environment,
            strategy_version_id=strat_ver, symbol=base, side=side,
        )
    except Exception as exc:
        _logger.warning("Pre-submission direction pause store unreadable: %s", exc)
        return False, "direction_pause:store_unreadable"

    if pause.since_ms is not None:
        watch = _verified_watch_from_decision(ctx)
        current_bar = now_ms // BAR_MS * BAR_MS
        watch_ok = (
            watch is not None
            and token.get("group") != "both"
            and pause.since_ms <= watch.created_ms < watch.confirmed_ms == current_bar
            and now_ms < watch.valid_until_ms <= current_bar + BAR_MS
        )
        if not watch_ok:
            return False, f"direction_pause:active:{reason or 'paused'}"

    if token.get("group") == "both":
        return False, "direction_pause:both_conflict"
    return True, ""


def paused_pairs_for_cleanup(
    *,
    venue: str,
    account_key: str,
    environment: str,
    data_dir: Optional[str | Path] = None,
    enabled: Optional[bool] = None,
) -> tuple[set[tuple[str, str]], bool]:
    """Return (paused (symbol, side) set, store_ok). Store errors fail closed (store_ok=False)."""
    is_on = direction_pause_enabled() if enabled is None else bool(enabled)
    if not is_on:
        return set(), True
    try:
        store = DirectionPauseStore(resolve_pause_db_path(data_dir))
        pairs = store.list_paused_pairs(venue=venue, account_key=account_key, environment=environment)
        return pairs, True
    except Exception as exc:
        _logger.warning("Failed to read direction pauses for pending cleanup: %s", exc)
        return set(), False
