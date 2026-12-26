"""Lifecycle amounts shared by the dashboard, daily risk gates and sync audit."""
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import time

from astra_backend.time_utils import business_day, parse_instant

CENT = Decimal("0.01")


def amount(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid ledger amount") from exc
    if not number.is_finite() or number.adjusted() > 20:
        raise ValueError("invalid ledger amount")
    return number


def net_pnl(row: dict) -> Decimal:
    values = {amount(row[k]) for k in ("net_pnl", "pnl") if row.get(k) is not None}
    if len(values) != 1:
        raise ValueError("missing or conflicting ledger PnL")
    return values.pop()


_KNOWN_MODES = frozenset({"demo", "testnet", "live"})


def account_mode(row: dict) -> str:
    env = str(row.get("environment") or "").strip().lower()
    label = str(row.get("account_mode") or "").strip().lower()
    if env and label in _KNOWN_MODES and env != label:
        raise ValueError("conflicting ledger environment")
    return env or label


def lifecycle_rows(data):
    if isinstance(data, dict):
        data = data.get("trades")
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("invalid ledger")
    return data


def pending_close(row):
    return not row.get("status") and row.get("is_trade") and row.get("action") == "平仓"


def outcome(row: dict, net: Decimal) -> str:
    if not net or (abs(net) < CENT and abs(amount(row.get("gross_pnl") or 0)) < CENT):
        return "scratch"
    return "win" if net > 0 else "loss"


def identity(row: dict) -> tuple:
    return account_mode(row), row.get("venue"), str(row.get("id") or "")


def reconcile(expected: list, actual: list) -> dict:
    """Compare translated exchange closes against the final merged ledger by identity."""
    def index(rows, keys=None):
        result = {}
        duplicates = 0
        for row in rows:
            if row.get("status") != "closed" or not row.get("id"):
                continue
            key = identity(row)
            if keys is not None and key not in keys:
                continue
            duplicates += int(key in result)
            result[key] = net_pnl(row)
        return result, duplicates

    source, repeated = index(expected)
    stored, duplicates = index(actual, source)
    return {"checked": len(source), "missing": len(source.keys() - stored.keys()),
            "duplicates": repeated + duplicates,
            "mismatches": sum(source[k] != stored[k] for k in source.keys() & stored.keys())}


def missing_after_start(path, environment) -> bool:
    try:
        if environment().mode == "live":
            return True
    except (OSError, ValueError, RuntimeError, AttributeError):
        return True
    folder = Path(path).parent
    return any((folder / name).exists() for name in
               ("ledger_sync_status.json", "account_initial_state.json", "position_trackers.json"))


def sync_health(path, mode: str) -> str:
    from astra_backend.dashboard_payload.integrity_sidecars import LEDGER_STALE_SECONDS
    file = Path(path)
    status = file.with_name("ledger_sync_status.json")
    try:
        info = file.stat()
        if time.time() - info.st_mtime > LEDGER_STALE_SECONDS:
            return "stale"
        if not status.exists():
            return "unverified"
        data = json.loads(status.read_text(encoding="utf-8"))
        generated = parse_instant(data.get("generated_at"))
        if not generated or data.get("environment") not in _KNOWN_MODES:
            return "unverified"
        if not -60 <= time.time() - generated.timestamp() <= LEDGER_STALE_SECONDS:
            return "stale"
        if mode and data["environment"] != mode:
            return "mode_changed"
        if time.time() - status.stat().st_mtime > LEDGER_STALE_SECONDS:
            return "stale"
        venues = data.get("venues") or {}
        for item in venues.values():
            if item.get("ledger_mtime_ns", info.st_mtime_ns) != info.st_mtime_ns:
                return "pending"
            audit = item.get("reconciliation") or {}
            if any(audit.get(k) for k in ("missing", "duplicates", "mismatches")):
                return "mismatch"
            if item.get("status") != "ok" or item.get("truncated_at") or item.get("truncated"):
                return "failed" if item.get("status") == "failed" else "partial"
        return "ok" if venues else "unverified"
    except (OSError, ValueError, AttributeError, TypeError):
        return "invalid"


def validate_daily(ledger, mode, day, path):
    if not isinstance(ledger, list):
        raise ValueError("invalid ledger")
    health = sync_health(path, mode)
    if health == "mismatch" or (mode == "live" and health != "ok"):
        raise ValueError("unverified ledger synchronization")
    seen = set()
    for row in ledger:
        if not isinstance(row, dict):
            raise ValueError("invalid ledger row")
        if row.get("status") in ("holding", "canceled", "cancelled"):
            continue
        if row.get("status") != "closed":
            raise ValueError("unknown ledger status")
        axis = account_mode(row)
        if mode and axis in _KNOWN_MODES and axis != mode:
            continue
        closed = business_day(row.get("close_time"))
        if not closed:
            raise ValueError("missing close time")
        if closed != day:
            continue
        net_pnl(row)
        if row.get("id"):
            key = identity(row)
            if key in seen:
                raise ValueError("duplicate ledger close")
            seen.add(key)
