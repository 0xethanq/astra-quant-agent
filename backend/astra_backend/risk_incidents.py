"""Record cycle verdicts independently of trading authorization and expose scoped reviews."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time

from astra_backend.execution.risk_tiers import CYCLE_MAX_AGE_SECONDS, LEVELS, RiskLevel
from astra_backend.trace import risk_incident_repo as repo
from astra_backend.trace.schema import default_trace_db_path

_logger = logging.getLogger(__name__)
_BLOCKS = frozenset({"health_quote", "health_market", "health_account", "health_protection",
                     "health_budget", "breaker", "breaker_error", "reconcile_failed"})
_SYMBOL = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_ACTIONS = {"BUY_LONG", "SELL_SHORT"}


def _evidence(decisions, outcomes, factors) -> list[dict]:
    """The gate may mark every instrument blocked. Only count actual entry decisions."""
    held = {f["instId"] for f in factors if isinstance(f, dict) and f.get("position") and f.get("instId")}
    rows = []
    for symbol, outcome in outcomes.items():
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) or not isinstance(outcome, dict):
            continue
        code = outcome.get("reason_code")
        if outcome.get("status") != "blocked" or code not in _BLOCKS:
            continue
        item = decisions.get(symbol)
        decision = item.get("decision") if isinstance(item, dict) else None
        if not isinstance(decision, dict) or decision.get("gate_blocked") or decision.get("decision_source") == "omitted":
            continue
        action = str(decision.get("action")).upper()
        if action in _ACTIONS:
            rows.append(dict(symbol=symbol, action=action, scale_in=symbol in held, reason=code))
    return rows


def record_cycle(env, disclosure: dict, *, at_ms: int, assessed=True, decisions=None, outcomes=None, factors=()) -> None:
    """Logging failure cannot turn a veto into permission or abort protective work."""
    try:
        if not env.configured or not getattr(env, "venue", None) or not env.identity:
            return
        reason = disclosure["risk_reason"]
        level = LEVELS[reason]
        suspended = reason in {"paused", "session_restricted"} or (
            level == RiskLevel.NORMAL and (not assessed or not disclosure["clean"]))
        accepted = repo.append(
            default_trace_db_path(), (env.identity, env.venue, env.mode), at_ms, reason,
            level.value, level.budget_pct, _evidence(decisions or {}, outcomes or {}, factors),
            suspended=suspended,
        )
        if not accepted:
            _logger.warning("Ignored duplicate or out-of-order risk observation", extra={"at_ms": at_ms})
    except Exception as exc:
        _logger.error("Risk history write failed (%s)", type(exc).__name__, extra={"at_ms": at_ms})


def _event(row) -> dict:
    reason, prior = row["reason"], row["prior_reason"]
    level = LEVELS[reason]
    transition = row["transition"]
    if transition == "suspended" and reason == "cycle_clean":
        reason = "not_assessed"
    if transition == "observed":
        if level > LEVELS[prior]:
            transition = "escalated"
        elif level < LEVELS[prior]:
            transition = "eased"
        elif prior != reason:
            transition = "changed"
        else:
            transition = "continued"
    blocked = []
    for item in json.loads(row["blocked_json"]):
        if (item["reason"] not in _BLOCKS or item["action"] not in _ACTIONS
                or not _SYMBOL.fullmatch(item["symbol"]) or type(item["scale_in"]) is not bool):
            raise ValueError("Invalid block evidence")
        blocked.append({k: item[k] for k in ("symbol", "action", "scale_in", "reason")})
    return dict(at_ms=row["at_ms"], reason=reason, level=level.name.lower(), transition=transition,
                budget_pct=row["budget_pct"], blocked=blocked)


def _summary(row, now: int) -> dict:
    recovered = row["recovered_ms"]
    gap = CYCLE_MAX_AGE_SECONDS * 1000
    stale = recovered is None and not 0 <= now-row["last_ms"] <= gap
    return dict(id=row["started_ms"], started_ms=row["started_ms"], last_ms=row["last_ms"],
                recovered_ms=recovered, duration_ms=row["last_ms"]-row["started_ms"],
                stale=stale, has_gap=row["max_gap_ms"] > gap,
                initial_reason=row["initial_reason"], last_reason=row["last_reason"],
                peak=RiskLevel(row["peak_level"]).name.lower(), cycles=row["cycles"],
                blocked_count=row["blocked_count"])


class HistoryUnavailable(Exception):
    """No trustworthy read is possible."""


def review(*, before=None, status="all", peak=None, limit=12, incident_id=None, before_event=None) -> dict:
    from scripts.okx_runtime import current_environment

    event_limit = 20
    try:
        env = current_environment()
        if not env.configured or not env.identity:
            raise HistoryUnavailable
        result = repo.history(
            default_trace_db_path(), (env.identity, env.venue, env.mode), before=before, status=status,
            peak=RiskLevel[peak.upper()].value if peak else None, limit=limit, incident_id=incident_id,
            before_event=before_event, event_limit=event_limit,
        )
        latest, items, selected, events = result or (None, [], None, [])
        now = time.time_ns() // 1_000_000
        if incident_id and not events:
            raise LookupError("Incident not found")
        return dict(venue=env.venue, environment=env.mode, latest_ms=latest, generated_ms=now,
                    stale=latest is not None and not 0 <= now-latest <= CYCLE_MAX_AGE_SECONDS*1000,
                    items=[_summary(row, now) for row in items[:limit]],
                    next_before=items[limit-1]["started_ms"] if len(items) > limit else None,
                    selected=selected, events=[_event(row) for row in events[:event_limit]],
                    next_event=events[event_limit-1]["at_ms"] if len(events) > event_limit else None)
    except (sqlite3.Error, OSError, TypeError, KeyError, ValueError, RuntimeError) as exc:
        _logger.warning("Risk history unavailable (%s)", type(exc).__name__)
        raise HistoryUnavailable from exc
