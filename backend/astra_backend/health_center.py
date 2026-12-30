"""Read-only health projection. No live probes, order actions, or policy mutations."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
import math
from pathlib import Path
import shutil
import time
from typing import Any

from astra_backend import health_repo
from astra_backend.config import env_float, env_str, resolve_data_dir, resolve_db_path, settings
from astra_backend.execution.risk_tiers import (
    CYCLE_MAX_AGE_SECONDS, LEVELS, SLOW_MARKET_MS, RiskLevel, fresh_policy,
)
from astra_backend.llm.capabilities import estimate_spend_usd_decimal
from astra_backend.metrics_collectors import (
    collect_circuit_breaker, collect_cycle_disclosure, collect_market_data_health, collect_protection_watchdog,
)
from astra_backend.ops_alerts import (
    DEFAULT_DELIVERY_BACKLOG_LIMIT, DEFAULT_LLM_FAIL_RATE_PCT, DEFAULT_WATCHDOG_STALE_SECONDS,
)
from astra_backend.time_utils import parse_instant
from astra_backend.trace.schema import default_trace_db_path
from scripts.gateway_liveness import DEFAULT_TIMEOUT_SECONDS

_logger = logging.getLogger(__name__)
_PRIORITY = ("critical", "blocked", "degraded", "unknown", "healthy")
HIGH_SLIPPAGE_BPS = Decimal("25")
Check = dict[str, Any]


def _check(area: str, state: str, reason: str, **metrics: Any) -> Check:
    return {"area": area, "state": state, "reason": reason, "metrics": metrics}


def _age(now: int, stamp: Any, scale: int = 1) -> int | None:
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not 0 < stamp < (now + 1) * scale:
        return None
    return now - int(stamp // scale)


def _market(base: Path, now: int) -> Check:
    data = collect_market_data_health(base / "market_data_health.json") or {}
    age = _age(now, data.get("written_at_ms"), 1000)
    calls, successes = data.get("calls"), data.get("last_success_ms")
    if age is None or not isinstance(calls, dict) or not calls or not isinstance(successes, dict):
        return _check("market", "unknown", "missing", snapshot_age=age)
    if not all(type(count) is int and count > 0 for count in calls.values()):
        return _check("market", "unknown", "missing", snapshot_age=age)
    ages = [_age(now, successes.get(key), 1000) for key in calls]
    missing = ages.count(None)
    worst = max((n for n in ages if n is not None), default=None)
    metrics = dict(snapshot_age=age, feeds=len(calls), no_success=missing, oldest_success=worst)
    latency = data.get("latency")
    if isinstance(latency, dict):
        metrics["p95_ms"] = max((
            row["p95_ms"] for key, row in latency.items() if key in calls and isinstance(row, dict)
            and type(row.get("p95_ms")) in (int, float) and 0 <= row["p95_ms"] < math.inf
        ), default=None)
    if age > 2700 or (worst is not None and worst > 1800) or missing:
        return _check("market", "degraded", "market_gap", **metrics)
    if (metrics.get("p95_ms") or 0) > SLOW_MARKET_MS:
        return _check("market", "degraded", "market_slow", **metrics)
    return _check("market", "healthy", "market_fresh", **metrics)


def _account(cache: dict | None, now: int) -> Check:
    if cache is None:
        return _check("account", "unknown", "no_account")
    stamp = parse_instant(cache["timestamp"])
    metrics = dict(positions=len(cache["positions"]), account_age=now - int(stamp.timestamp()) if stamp else None)
    if cache["data_health"]["status"] == "PARTIAL":
        return _check("account", "degraded", "partial", **metrics)
    return _check("account", "healthy", "account_fresh", **metrics)


def _protection(base: Path, now: int, cache: dict | None) -> Check:
    watch = collect_protection_watchdog(base / "protection_watchdog_state.json") or {}
    age = _age(now, watch.get("ts"))
    stops = [p.get("stopCoverageVerified") for p in cache["positions"]] if cache else []
    metrics = dict(verified=sum(s is True for s in stops) if cache else None, positions=len(stops) if cache else None,
                   watchdog_age=age, gaps=watch.get("uncovered_count"), errors=watch.get("errors_count"))
    if any(s is False for s in stops) or (age is not None and age <= DEFAULT_WATCHDOG_STALE_SECONDS
                                        and (watch["uncovered_count"] or watch["errors_count"])):
        return _check("protection", "critical", "check_stops", **metrics)
    if age is None:
        return _check("protection", "unknown", "no_watchdog", **metrics)
    if age > DEFAULT_WATCHDOG_STALE_SECONDS:
        return _check("protection", "critical", "watchdog_stale", **metrics)
    if cache is None or any(s is not True for s in stops):
        return _check("protection", "unknown", "unverified", **metrics)
    return _check("protection", "healthy", "covered" if stops else "flat", **metrics)


def _risk(base: Path, now: int, paused: bool, cache: dict | None) -> Check:
    path = base / "circuit_breaker.json"
    breaker = collect_circuit_breaker(path)
    cycle = collect_cycle_disclosure(base / "cycle_disclosure.json") or {}
    age = _age(now, cycle.get("written_at_ms"), 1000)
    active = False
    if breaker:
        expiry = breaker["expires_at_ts"]
        active = breaker["active"] and (expiry <= 0 or expiry > now)
    damaged = breaker is None and path.exists()
    blocked = cycle.get("entries_blocked")
    metrics = dict(paused=paused, breaker=None if damaged else active, cycle_age=age,
                   entries_blocked=blocked if isinstance(blocked, bool) else None)
    if cache:
        usage = (cache.get("account") or {}).get("margin_usage_pct")
        if type(usage) in (int, float) and 0 <= usage < math.inf:
            metrics["margin_pct"] = str(usage)

    def verdict(reason: str) -> Check:
        level = LEVELS[reason]
        metrics.update(risk_level=level.name.lower(), entry_budget_pct=level.budget_pct)
        state = "blocked" if level >= RiskLevel.MODERATE else "degraded" if level == RiskLevel.MILD else "healthy"
        if level == RiskLevel.EMERGENCY:
            metrics["breaker"] = True if reason == "breaker" else None
            if reason == "breaker_error":
                state = "critical"
        if reason == "cycle_clean" and not cycle["clean"]:
            state, reason = "degraded", "cycle_warning"
        return _check("risk", state, reason, **metrics)

    if damaged or active:
        return verdict("breaker_error" if damaged else "breaker")
    policy = fresh_policy(cycle, now)
    if paused and (not policy or LEVELS[policy["risk_reason"]] <= RiskLevel.MODERATE):
        return verdict("paused")
    if age is None or age > CYCLE_MAX_AGE_SECONDS or not isinstance(blocked, bool) or not isinstance(cycle.get("clean"), bool):
        return _check("risk", "unknown", "cycle_missing", **metrics)
    if policy:
        return verdict(policy["risk_reason"])
    if "risk_level" in cycle or "risk_reason" in cycle or "entry_budget_pct" in cycle:
        return _check("risk", "unknown", "cycle_missing", **metrics)
    # Legacy snapshots have no evidence of a numeric budget.
    if blocked:
        reason = cycle.get("health_block")
        if isinstance(reason, str) and reason in LEVELS and LEVELS[reason] >= RiskLevel.MODERATE:
            return verdict(reason)
        return verdict("reconciliation")
    if not cycle["clean"]:
        return _check("risk", "degraded", "cycle_warning", **metrics)
    return _check("risk", "healthy", "cycle_clean", **metrics)


def _execution(account: str, venue: str, mode: str, now: int) -> Check:
    counts = health_repo.order_counts(default_trace_db_path(), account, venue, mode, now)
    if counts is None:
        return _check("execution", "unknown", "missing")
    if counts["uncertain"]:
        return _check("execution", "critical", "uncertain", **counts)
    if counts["rejected"]:
        return _check("execution", "degraded", "rejected", **counts)
    avg_slip = counts.get("avg_slippage_bps")
    if avg_slip is not None:
        try:
            if Decimal(str(avg_slip)) > HIGH_SLIPPAGE_BPS:
                return _check("execution", "degraded", "high_slippage", **counts)
        except InvalidOperation:
            _logger.debug("Ignored non-decimal avg_slippage_bps in health check")
    return _check("execution", "healthy", "orders_clear", **counts)


def _models(path: Path, now: int) -> tuple[Check, Check]:
    rows = health_repo.model_totals(path, now)
    if not rows:
        reason = "missing" if rows is None else "no_calls"
        return _check("ai", "unknown", reason), _check("cost", "unknown", reason)
    calls = sum(r["calls"] for r in rows)
    successes = sum(r["successes"] for r in rows)
    latency = sum(r["duration"] or 0 for r in rows) // calls
    metrics = dict(calls=calls, successes=successes, avg_ms=latency)
    failed = calls - successes
    threshold = env_float("ASTRA_OPS_ALERT_LLM_FAIL_RATE_PCT", DEFAULT_LLM_FAIL_RATE_PCT)
    if failed and (not successes or (calls >= 4 and failed * 100 >= threshold * calls)):
        ai = _check("ai", "degraded", "model_errors", **metrics)
    else:
        ai = _check("ai", "healthy", "model_ok", **metrics)
    total = Decimal(0)
    unpriced = tokens = 0
    for row in rows:
        inputs, outputs = row["inputs"] or 0, row["outputs"] or 0
        if any(type(n) is not int or n < 0 for n in (inputs, outputs, row["cached"] or 0)):
            return ai, _check("cost", "unknown", "no_price")
        tokens += inputs + outputs
        cost, known = estimate_spend_usd_decimal(row["model"], inputs, outputs, row["cached"] or 0)
        if not known or row["missing_usage"]:
            unpriced += 1
        total += cost
    if unpriced or not tokens:
        return ai, _check("cost", "unknown", "no_price", tokens=tokens, unpriced=unpriced)
    try:
        limit = Decimal(env_str("ASTRA_OPS_ALERT_LLM_DAILY_USD", "0").strip() or "0")
    except InvalidOperation:
        return ai, _check("cost", "unknown", "invalid_limit", tokens=tokens, usd=str(total))
    if not limit.is_finite() or limit < 0:
        return ai, _check("cost", "unknown", "invalid_limit", tokens=tokens, usd=str(total))
    if limit > 0 and total >= limit:
        return ai, _check("cost", "degraded", "cost_high", tokens=tokens, usd=str(total), limit=str(limit))
    return ai, _check("cost", "healthy", "estimated", tokens=tokens, usd=str(total))


def _system(base: Path, path: Path, now: int) -> Check:
    try:
        heartbeat = int((base / ".astra_gateway_heartbeat").read_text(encoding="ascii").strip())
    except (ValueError, OSError):
        heartbeat = None
    try:
        free_mb = shutil.disk_usage(base).free // (1024 * 1024)
    except OSError:
        free_mb = None
    age = _age(now, heartbeat)
    backlog = health_repo.delivery_backlog(path)
    metrics = dict(heartbeat_age=age, backlog=backlog, free_mb=free_mb)
    if age is not None and age > DEFAULT_TIMEOUT_SECONDS:
        return _check("system", "critical", "heartbeat_stale", **metrics)
    if free_mb is not None and free_mb < 1024:
        return _check("system", "degraded", "disk_low", **metrics)
    if backlog is not None and backlog > DEFAULT_DELIVERY_BACKLOG_LIMIT:
        return _check("system", "degraded", "backlog", **metrics)
    if None in metrics.values():
        return _check("system", "unknown", "missing", **metrics)
    return _check("system", "healthy", "gateway_ok", **metrics)


def health_snapshot() -> dict[str, Any]:
    from astra_backend.dashboard_cache import account_snapshot
    from scripts.okx_runtime import current_environment

    base = resolve_data_dir()
    gateway = resolve_db_path("ASTRA_GATEWAY_DB", "astra_gateway.db")
    account = venue = mode = ""
    cache = None
    try:
        env = current_environment()
        venue, mode = env.venue, env.mode
        if env.configured:
            account = env.identity
            cache = account_snapshot(account)
    except (OSError, ValueError, RuntimeError) as exc:
        _logger.warning("Health account unavailable (%s)", type(exc).__name__)
    now = int(time.time())
    try:
        ai, cost = _models(gateway, now)
    except (ValueError, TypeError, InvalidOperation, OverflowError) as exc:
        _logger.warning("Health model statistics invalid (%s)", type(exc).__name__)
        ai, cost = _check("ai", "unknown", "missing"), _check("cost", "unknown", "missing")
    trade_costs = health_repo.trading_costs(default_trace_db_path(), account, venue, mode, now)
    if trade_costs:
        cost["metrics"].update(trade_costs)
    checks = [
        _protection(base, now, cache), _execution(account, venue, mode, now),
        _risk(base, now, settings.trading_paused, cache), _system(base, gateway, now),
        _market(base, now), _account(cache, now), ai, cost,
    ]
    checks.sort(key=lambda check: _PRIORITY.index(check["state"]))
    return {"generated_at_ms": now * 1000, "venue": venue, "environment": mode,
            "state": checks[0]["state"], "checks": checks}
