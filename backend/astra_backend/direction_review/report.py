"""Attribute realized outcomes to archived signals, without simulating new fills."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
import gzip
import io
import json
from pathlib import Path

from .evidence import CORE, FOUR_HOURS, SIDES, Pause, advance, classify, clock_status, timing_issue
from .repository import LOCAL, archive, closed_groups, four_hour_closes

_MAX_SNAPSHOT = 4 * 1024 * 1024


@dataclass
class Outcomes:
    groups: int = 0
    wins: int = 0
    profits: Decimal = Decimal(0)
    losses: Decimal = Decimal(0)

    def add(self, net: Decimal) -> None:
        self.groups += 1
        self.wins += int(net > 0)
        self.profits += max(net, Decimal(0))
        self.losses += min(net, Decimal(0))

    def export(self) -> dict:
        return {**asdict(self), "net": self.profits + self.losses}


def _index_instruments(names) -> dict[str, str]:
    result = {}
    for inst in names:
        for base in CORE:
            if inst in (base, base + "-USDT-SWAP", base + "_USDT", base + "USDT"):
                if base in result:
                    raise ValueError("duplicate instrument in cycle")
                result[base] = inst
    return result


def _four_hour_check(row: dict, cutoff: int, closes: dict) -> str:
    features = row.get("features_4h") or {}
    close = features.get("close_4h")
    expected = cutoff // FOUR_HOURS * FOUR_HOURS
    inst = row["instId"]
    if close is None or (inst, expected) not in closes:
        return "unverified"
    if close == closes[inst, expected]:
        return "price_matches_latest"
    if close == closes.get((inst, expected - FOUR_HOURS)):
        return "price_matches_previous"
    return "price_mismatch"


def _snapshot(record, venue: str) -> dict:
    with gzip.GzipFile(fileobj=io.BytesIO(record["snapshot_blob"])) as stream:
        data = stream.read(_MAX_SNAPSHOT + 1)
    if len(data) > _MAX_SNAPSHOT:
        raise ValueError("snapshot size limit exceeded")
    snapshot = json.loads(data, parse_float=Decimal)
    account = snapshot["account"]
    if (account["account_key"] != record["account_key"] or account["venue"] != venue
            or account["environment"] != "demo" or snapshot["as_of_ms"] != record["as_of_ms"]):
        raise ValueError("snapshot scope or timestamp mismatch")
    return snapshot


def review(root: Path, venue: str, start: int, end: int) -> dict:
    """Both decision completion and realized legs must be within [start, end)."""
    if not 0 <= start < end:
        raise ValueError("invalid review window")
    closes = four_hour_closes(root, venue, start, end)
    pauses: dict[tuple, Pause] = {}
    counts: Counter = Counter()
    timing: Counter = Counter()
    checks: Counter = Counter()
    plans: Counter = Counter()
    source_clock: Counter = Counter()
    outcomes: defaultdict[str, Outcomes] = defaultdict(Outcomes)
    daily: defaultdict[str, defaultdict[str, Outcomes]] = defaultdict(lambda: defaultdict(Outcomes))
    flagged: defaultdict[str, Outcomes] = defaultdict(Outcomes)
    observed = []
    with archive(root, venue, start, end) as (cycles, fills, account):
        ledger, unlinked = closed_groups(root, venue, start, end, account)
        for record in cycles:
            plan = json.loads(record["plan_json"], parse_float=Decimal)
            if "shared_signal" in plan:
                counts["subscriber_cycles"] += 1
                continue
            counts["local_cycles"] += 1
            snapshot = _snapshot(record, venue)
            rows = snapshot["instruments"]
            instruments = _index_instruments(row["instId"] for row in rows)
            by_id = {row["instId"]: row for row in rows}
            pool = {base: by_id[inst] for base, inst in instruments.items()}
            decisions = _index_instruments(plan["decisions"])
            context = snapshot.get("context") or {}
            clock = context.get("direction_clock") or {}
            as_of = record["as_of_ms"]
            cutoff = min(as_of, clock.get("dispatch_started_ms", as_of))
            completed = record["created_ms"]
            day = datetime.fromtimestamp(completed // 1000, LOCAL).date().isoformat()
            cycle_issue = ("future_snapshot" if as_of > completed else
                           timing_issue(pool, cutoff, completed))
            timing[cycle_issue or "aligned"] += 1
            for symbol in CORE:
                row = pool.get(symbol, {})
                inst = decisions.get(symbol, row.get("instId"))
                check = _four_hour_check(row, cutoff, closes) if row else "unverified"
                checks[check] += 1
                source = clock.get("instruments", {}).get(inst, {})
                status = clock_status(source, cutoff)
                source_clock[status] += 1
                issue = cycle_issue
                if "direction_clock" in context and status != "aligned":
                    issue = issue or (status if source else "missing_input_clock")
                decision = plan["decisions"].get(inst, {})
                side = SIDES.get(decision.get("action"))
                for direction in SIDES.values():
                    scope = (record["strategy_version_id"], symbol, direction)
                    evidence = classify(pool, symbol, direction)
                    proposed = side == direction
                    pauses[scope], reason = advance(
                        pauses.get(scope, Pause()), evidence, completed_ms=completed,
                        issue=issue, proposed=proposed,
                    )
                    if not proposed:
                        continue
                    plans[reason] += 1
                    cid = record["cycle_id"]
                    key = (cid, symbol, side)
                    if key not in ledger:
                        continue
                    net = ledger.pop(key)
                    group = evidence.group
                    outcomes[group].add(net)
                    daily[day][group].add(net)
                    style = decision.get("execution_style")
                    ioc = (cid, inst, side) in fills
                    e_conflict = group in ("both", "breadth") and style == "pullback_limit" and ioc
                    if reason in ("wait_conflict", "wait_second_close", "wait_fresh_close", "released_next_decision"):
                        flagged["g_wait"].add(net)
                    if e_conflict and not issue:
                        flagged["e_ioc_conflict"].add(net)
                    observed.append({
                        "decision_ms": completed, "as_of_ms": as_of, "symbol": symbol,
                        "cutoff_ms": cutoff, "source_clock": status,
                        "side": side, "group": group, "opposed": evidence.opposed,
                        "structure_1h": row.get("structure_1h"), "macro_4h": row.get("macro_4h"),
                        "four_hour_check": check, "issue": evidence.issue or issue,
                        "g_diagnostic": reason, "style": style, "ioc_fill": ioc,
                        "e_ioc_conflict": e_conflict,
                        "observed_net": net,
                    })
    return {
        "scope": {"venue": venue, "environment": "demo", "start_ms": start, "end_exclusive_ms": end},
        "basis": "archived_plans_observed_pnl_only",
        "cycles": dict(counts), "time_checks_15m": dict(timing), "price_checks_4h": dict(checks),
        "source_clock_checks": dict(source_clock),
        "flagged_observed_outcomes": {k: v.export() for k, v in flagged.items()},
        "unlinked_legs": unlinked, "unmatched_groups_including_subscriptions": len(ledger),
        "g_plan_diagnostics": dict(plans),
        "outcomes": {k: v.export() for k, v in outcomes.items()},
        "daily_by_decision_shanghai": {
            k: {name: value.export() for name, value in groups.items()} for k, groups in daily.items()
        },
        "matched": observed,
    }
