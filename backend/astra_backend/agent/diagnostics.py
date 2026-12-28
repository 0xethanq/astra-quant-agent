"""Bounded, local-only evidence for the operations console."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
import json
from heapq import nlargest
from decimal import Decimal, InvalidOperation
import time

from .tools_read import _read_data_json
from astra_backend.editions import active_venue
from astra_backend.version import __version__
from astra_backend.time_utils import parse_instant


def _backup_runs():
    from scripts.backup_runtime import MANIFEST_DIR

    results = {}
    if not MANIFEST_DIR.is_dir() or MANIFEST_DIR.is_symlink():
        return results
    recent = nlargest(30, MANIFEST_DIR.glob("*.json"), key=lambda p: p.stem[-15:])
    for path in recent:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 262144:
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or record.get("status") not in (
                "success",
                "partial",
                "failed",
            ):
                continue
            finished = datetime.fromisoformat(str(record.get("finished_at")))
            if finished.tzinfo is None:
                continue
            key = str(record.get("job_id"))
            finished_at = finished.astimezone(UTC).isoformat()
            if key not in results or results[key]["finished_at"] < finished_at:
                results[key] = dict(finished_at=finished_at, status=record["status"])
        except OSError, ValueError, RecursionError:
            results.setdefault(
                path.stem[:-16], dict(status="unreadable", finished_at="")
            )
    return results


def stable_release():
    from astra_backend.deployment_updates import stable_update_status

    data = stable_update_status(active_venue(), __version__)
    result = {
        key: data.get(key)
        for key in ("edition", "current_version", "checked_at", "check_ok")
    }
    for key in ("latest_version", "update_available", "current_withdrawn"):
        result[key] = data.get(key) if result["check_ok"] else None
    return result


def route_health(cfg):
    from astra_backend.llm.model_health import audit_llm_config
    from astra_backend.llm.policy import SUPPORTED_API_FORMATS

    report = audit_llm_config(cfg, tuple(f["id"] for f in SUPPORTED_API_FORMATS))
    return {k: v["status"] for k, v in report["models"].items()}


def validate_route(cfg, payload):
    if not {"active_model_id", "fallback_model_ids"}.intersection(payload):
        return
    proposed = {**cfg, **payload}
    health = route_health(proposed)
    order = [
        proposed.get("active_model_id"),
        *(proposed.get("fallback_model_ids") or []),
    ]
    if len(order) != len(set(order)):
        raise ValueError("交易主模型和回退模型不能重复")
    if any(health.get(mid) not in ("ok", "warn") for mid in order):
        raise ValueError("模型未登记或配置不可用，请先检查模型连接")


def model_routing(hours=24):
    from astra_backend.agent.config import load_agent_config
    from astra_backend.config import env_path
    from astra_backend.llm_manager import load_llm_config
    from astra_gateway.publisher import DB_PATH
    from astra_gateway.store import GatewayStore

    cfg = load_llm_config(mask_keys=True)
    agent = load_agent_config()
    health = route_health(cfg)
    order = [cfg.get("active_model_id"), *(cfg.get("fallback_model_ids") or [])]
    db = env_path("ASTRA_GATEWAY_DB", DB_PATH)
    stats = GatewayStore(db).model_stats_breakdown(hours=hours) if db.is_file() else {}
    rows = stats.get("by_model", [])
    costs = [
        dict(
            model=row["model"],
            calls=row["total_calls"],
            failed=row["failed_calls"],
            tokens=row["total_tokens"],
            cached=row["cached_tokens"],
            estimated_usd=str(_number(row["estimated_cost_usd"])),
        )
        for row in rows[:20]
    ]
    return dict(
        hours=hours,
        trading_route=[
            dict(id=mid, status=health.get(mid, "unknown")) for mid in order
        ],
        request_attempts=cfg.get("request_attempts"),
        agent_primary=agent.get("effective_model_id"),
        agent_fallback=agent.get("fallback_model_id"),
        usage=costs,
        omitted_models=max(0, len(rows) - 20),
        estimated_usd=str(_number(stats["total_estimated_cost_usd"])) if rows else None,
        note="Site-wide estimates by model name, not invoices. Configuration only, no live probe. "
        "Trading changes require approval and do not change the dedicated agent fallback.",
    )


def operations():
    from astra_backend import (
        backup_store,
        job_runner,
        notifications,
        strategy_workbench,
    )
    from scripts.copilot_patrol import load_latest_patrol
    from astra_backend.agent.config import _safe_available_models
    from astra_backend.config import settings
    from scripts.instrument_pool import default_instruments_for, load_instruments, pool_state
    from scripts.okx_runtime import current_environment

    markets = [x["instId"] for x in load_instruments()]
    pool_status = pool_state()["status"]
    watchdog = _read_data_json("protection_watchdog_state.json", {}) or {}
    env = current_environment()
    patrol = load_latest_patrol() or {}
    backups = _backup_runs()
    jobs = []
    for job in backup_store.list_jobs():
        check = backup_store.validate_backup_job(job)
        jobs.append(
            {
                "id": job.get("id"),
                "latest": backups.get(str(job.get("id"))),
                "enabled": bool(job.get("enabled")),
                "valid": check["valid"],
                "warnings": len(check["warnings"]),
                "errors": len(check["errors"]),
            }
        )
    return {
        "version": __version__,
        "edition": active_venue(),
        "environment": env.mode,
        "active_strategy": strategy_workbench.list_versions(env.identity).get(
            "active_version"
        ),
        "notifications": {
            c: notifications.diagnose_channel(c)["status"]
            for c in notifications.enabled_channels()
        },
        "patrol": {
            k: patrol.get(k) for k in ("status", "health_score", "generated_at")
        },
        "note": "Only pool_status=ok is trusted for entries. Other states show fallback defaults. Pool proposals affect this site only. Notification configuration only. Latest 30 backup manifests, no restore or delivery test.",
        "entry_paused": settings.trading_paused,
        "markets": markets,
        "pool_status": pool_status,
        "default_markets": [x["instId"] for x in default_instruments_for(active_venue())],
        "models": [
            {"id": m["id"], "status": m["status"]}
            for m in _safe_available_models()[:20]
        ],
        "jobs": [
            {
                "id": j["id"],
                "running": j["running"],
                "last_status": (j["latest_run"] or {}).get("status"),
            }
            for j in job_runner.job_catalog()
        ],
        "backup_configuration": jobs,
        "protection": {
            "observed_s": watchdog.get("ts"),
            "positions": watchdog.get("checked_positions"),
            "errors": len(watchdog["errors"])
            if isinstance(watchdog.get("errors"), list)
            else None,
        },
        "as_of_s": int(time.time()),
    }


def _number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and abs(n) < Decimal("1e25") else None
    except InvalidOperation, ValueError:
        return None


def matches_symbol(inst, symbol):
    inst = str(inst or "").upper()
    return not symbol or symbol.upper() in {
        inst,
        inst.removesuffix("USDT").split("-")[0].split("_")[0],
    }


def _leg_evidence(legs, guard, net):
    from astra_backend.execution.profit_guard import peak_to_exit_seconds

    gross = [_number(r.get("gross_pnl")) for r in legs]
    total = sum(gross, Decimal(0)) if None not in gross else None
    last = max(legs, key=lambda x: str(x.get("close_time") or ""))

    def amount(key):
        n = _number(last.get(key))
        return str(n) if n is not None else None

    return dict(
        gross_pnl=str(total) if total is not None else None,
        cost_drag=str(total - net) if total is not None else None,
        costs_flipped=total >= 0 if total is not None else None,
        open_cycle_id=last.get("open_cycle_id"),
        strategy_version=last.get("strategy_version"),
        close_px=amount("close_px"),
        open_px=amount("open_px"),
        exit_slippage_bps=amount("exit_slippage_bps"),
        stop_px=guard.get("requested_stop"),
        stop_status=guard.get("stop_status"),
        stop_checked_s=guard.get("stop_checked_s"),
        peak_to_exit_s=peak_to_exit_seconds(last) if last.get("profit_guard") is guard else None,
    )


def exit_losses(symbol="", limit=30, days=0):
    from scripts.okx_runtime import current_environment

    env = current_environment()
    ledger = _read_data_json("trading_ledger.json", None)
    if isinstance(ledger, dict):
        ledger = ledger.get("trades") or ledger.get("records")
    if not isinstance(ledger, list):
        return {"available": False}
    groups = {}
    missing_uid = 0
    venue = active_venue()
    seen_ids = set()
    untagged = 0
    owned = None
    for row in ledger:
        if not isinstance(row, dict) or str(row.get("status")).lower() != "closed":
            continue
        if str(row.get("venue") or venue).lower() != venue:
            continue
        if (
            str(row.get("environment") or row.get("account_mode") or env.mode).lower()
            != env.mode.lower()
        ):
            continue
        account = (
            row.get("account_key") or row.get("account_scope") or row.get("account")
        )
        if account and account != env.identity:
            continue
        inst = str(
            row.get("instId") or row.get("inst") or row.get("name") or ""
        ).upper()
        if not matches_symbol(inst, symbol):
            continue
        uid = row.get("position_uid")
        if not uid:
            missing_uid += 1
            continue
        if row.get("id"):
            leg_id = (inst, str(uid), str(row["id"]))
            if leg_id in seen_ids:
                continue
            seen_ids.add(leg_id)
        if not account:
            if owned is None:
                from astra_backend.trace_store import get_trace_store

                positions = get_trace_store().query_closed_positions(
                    account_key=env.identity,
                    venue=venue,
                    environment=env.mode,
                    limit=2000,
                )
                owned = {
                    str(r["position_uid"]) for r in positions if r.get("position_uid")
                }
            if str(uid) not in owned:
                untagged += 1
                continue
        groups.setdefault((inst, str(uid)), []).append(row)
    cases = []
    counts = Counter()
    missing_dates = cost_flips = sampled = 0
    now = int(time.time())
    for inst, uid in sorted(
        groups,
        key=lambda key: max(str(r.get("close_time") or "") for r in groups[key]),
        reverse=True,
    ):
        if sampled >= limit:
            break
        legs = groups[inst, uid]
        if days:
            closed = parse_instant(max(str(r.get("close_time") or "") for r in legs))
            if not closed:
                missing_dates += 1
                continue
            if closed.timestamp() < now - days * 86400:
                continue
        sampled += 1
        values = [_number(r.get("net_pnl")) for r in legs]
        if None in values:
            counts["missing_net"] += 1
            continue
        net = sum(values, Decimal(0))
        if net >= 0:
            counts["non_loss"] += 1
            continue
        guard = max(
            (
                r["profit_guard"]
                for r in legs
                if isinstance(r.get("profit_guard"), dict)
            ),
            key=lambda g: _number(g.get("observed_s")) or 0,
            default={},
        )
        peak = _number(guard.get("peak_r"))
        mark_peak = peak is not None
        if peak is None:
            peak = max(
                (v for r in legs if (v := _number(r.get("mfe_r"))) is not None),
                default=None,
            )
        label = (
            "missing_peak"
            if peak is None
            else "favorable_then_loss"
            if peak > 0
            else "no_favorable_move"
        )
        counts[label] += 1
        evidence = _leg_evidence(legs, guard, net)
        cost_flips += int(evidence["costs_flipped"] is True)
        if len(cases) < 12:
            cases.append(
                dict(
                    **evidence,
                    peak_source="mark"
                    if mark_peak
                    else "mfe"
                    if peak is not None
                    else None,
                    position_uid=uid,
                    market=inst,
                    legs=len(legs),
                    net_pnl=str(net),
                    category=label,
                    peak_r=str(peak) if peak is not None else None,
                    observed_s=guard.get("observed_s"),
                    idle_s=guard.get("idle_s"),
                    exit_causes=sorted(
                        {str(r.get("exit_cause")) for r in legs if r.get("exit_cause")}
                    ),
                )
            )
    return dict(
        available=True,
        edition=active_venue(),
        environment=env.mode,
        counts=dict(counts),
        cases=cases,
        sampled=sampled,
        days=days,
        costs_flipped=cost_flips,
        excluded_missing_dates=missing_dates,
        excluded_rows_without_uid=missing_uid,
        excluded_unverified_account_rows=untagged,
        as_of_s=int(time.time()),
        note="Closed ledger legs only. A favorable price does not prove net profit or verified stop coverage.",
    )
