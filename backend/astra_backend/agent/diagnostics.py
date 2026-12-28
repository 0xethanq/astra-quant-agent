"""Bounded, local-only evidence for the operations console."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
import time

from .tools_read import _read_data_json
from astra_backend.editions import active_venue
from astra_backend.version import __version__


def operations():
    from astra_backend import backup_store, job_runner
    from astra_backend.agent.config import _safe_available_models
    from astra_backend.config import settings
    from scripts.instrument_pool import load_instruments
    from scripts.okx_runtime import current_environment

    watchdog = _read_data_json("protection_watchdog_state.json", {}) or {}
    jobs = []
    for job in backup_store.list_jobs():
        check = backup_store.validate_backup_job(job)
        jobs.append(
            {
                "enabled": bool(job.get("enabled")),
                "valid": check["valid"],
                "warnings": len(check["warnings"]),
                "errors": len(check["errors"]),
            }
        )
    return {
        "version": __version__,
        "edition": active_venue(),
        "environment": current_environment().mode,
        "entry_paused": settings.trading_paused,
        "markets": [x["instId"] for x in load_instruments()],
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


def exit_losses(symbol="", limit=30):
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
        if symbol and symbol.upper() not in {
            inst,
            inst.removesuffix("USDT").split("-")[0].split("_")[0],
        }:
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
    for inst, uid in sorted(
        groups,
        key=lambda key: max(str(r.get("close_time") or "") for r in groups[key]),
        reverse=True,
    )[:limit]:
        legs = groups[inst, uid]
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
        if len(cases) < 12:
            cases.append(
                dict(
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
        sampled=sum(counts.values()),
        excluded_rows_without_uid=missing_uid,
        excluded_unverified_account_rows=untagged,
        as_of_s=int(time.time()),
        note="Closed ledger legs only. A favorable price does not prove net profit or verified stop coverage.",
    )
