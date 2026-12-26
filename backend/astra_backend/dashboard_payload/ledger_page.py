"""Consistent snapshots for the public ledger and its paged dashboard view."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path

from astra_backend.config import load_trading_env
from astra_backend.execution.ledger_amounts import (
    CENT, account_mode, amount, identity, lifecycle_rows, net_pnl, outcome, pending_close, sync_health,
)
from astra_backend.time_utils import get_business_timezone, get_business_timezone_name, parse_instant
from scripts.ledger.canonical import canonicalize_ledger_rows, infer_side_code
from .ledger_view import enrich_trades, period_reviews
from .readers import count_sqlite_trades

PAGE_SIZE = 20
EPOCH = "1970-01-01 00:00:00"


def _reset(folder):
    path = folder / "account_initial_state.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(state, dict):
        raise ValueError("invalid reset state")
    reset = state.get("reset_time") or EPOCH
    floor = parse_instant("2026-01-01 00:00:00")
    if parse_instant(reset) is None:
        raise ValueError("invalid reset time")
    if parse_instant(reset) <= floor:
        fallback = state.get("evolution_start_time") or load_trading_env()["evolution_start_time"]
        if fallback and parse_instant(fallback) and parse_instant(fallback) > floor:
            reset = fallback
    return reset


def _summary(rows):
    wins = losses = closed = 0
    net = floating = fees = income = expense = profit = loss = Decimal(0)
    for row in rows:
        value = net_pnl(row)
        if row["status"] == "holding":
            floating += value
            continue
        closed += 1
        result = outcome(row, value)
        wins += result == "win"
        losses += result == "loss"
        net += value
        profit += max(0, value)
        loss += max(0, -value)
        fees += abs(amount(row.get("fee") or 0))
        funding = amount(row.get("funding_fee") or 0)
        income += max(0, funding)
        expense += max(0, -funding)

    def rounded(value):
        return value.quantize(CENT, rounding=ROUND_HALF_UP)

    return dict(closed_count=closed, wins=wins, losses=losses, scratch=closed-wins-losses,
                net_pnl=rounded(net), unrealized=rounded(floating), fees=rounded(fees),
                funding_fee=rounded(income-expense), income=rounded(income), expense=rounded(expense),
                profit_factor=rounded(profit/loss) if loss else None)


def _version(path):
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_size, info.st_ino
    except FileNotFoundError:
        return None


def ledger_page(folder: Path, *, all_time, page, mode, status, side, result, inst, revision):
    from scripts.okx_runtime import current_environment

    if mode == "current":
        mode = str(current_environment().mode).lower()
        if mode not in ("live", "demo"):
            raise ValueError("unknown account mode")
    path = folder / "trading_ledger.json"
    era = _reset(folder)
    reset = EPOCH if all_time else era
    clock = datetime.now(timezone.utc)
    tz = get_business_timezone()
    zone = get_business_timezone_name()
    version = _version(path)
    health = sync_health(path, mode if mode != "all" else "") if version else "missing"
    key = (version, era, mode, all_time, status, side, result, inst, page, health,
           zone, clock.astimezone(tz).date(), _version(folder / "signal_journal.json"),
           _version(folder / "position_trackers.json"), _version(folder / "ledger_sync_status.json"))
    token = sha256(repr(key).encode()).hexdigest()
    generation = sha256(repr((version, era, mode, all_time, health)).encode()).hexdigest()
    if version and revision == token and version == _version(path):
        return {"unchanged": True, "revision": token}
    if not version and page:
        raise FileNotFoundError("ledger not initialized")
    raw = json.loads(path.read_text(encoding="utf-8")) if version else []
    if version != _version(path):
        raise ValueError("invalid or changing ledger")
    cutoff = parse_instant(era)
    scope, prior, history = [], [], []
    seen = set()
    unknown = 0
    for row in lifecycle_rows(raw):
        if pending_close(row):
            health = "pending"
            continue
        state = str(row.get("status") or "").strip().lower()
        if state in ("cancelled", "canceled"):
            continue
        if state not in ("closed", "holding"):
            raise ValueError("invalid trade status")
        row["status"] = state
        axis = account_mode(row)
        if axis not in ("live", "demo"):
            unknown += 1
        if mode != "all" and mode != axis:
            continue
        if row.get("id"):
            trade_id = identity(row)
            if trade_id in seen:
                raise ValueError("duplicate trade")
            seen.add(trade_id)
        value = net_pnl(row)
        if row.get("net_pnl") is None:
            row["net_pnl"] = str(value)
        history.append(row)
        if state == "closed":
            closed = parse_instant(row.get("close_time") or row.get("time"))
            if closed is None:
                raise ValueError("invalid close time")
            if closed < cutoff:
                prior.append(row)
                if not all_time:
                    continue
        scope.append(row)

    if page and not history and health in {"failed", "invalid", "pending", "stale", "mismatch", "partial"}:
        raise ValueError("unverified empty ledger")
    filtered = [r for r in scope if (status == "all" or r["status"] == status)
                and (side == "all" or infer_side_code(r) == side)
                and (inst == "all" or r.get("inst") == inst)
                and (result == "all" or outcome(r, net_pnl(r)) == result)]
    number = min(page or 1, max(1, (len(filtered)+PAGE_SIZE-1)//PAGE_SIZE))
    rows = filtered[(number-1)*PAGE_SIZE:number*PAGE_SIZE] if page else filtered
    reviews = period_reviews(scope, now=clock, tz=tz)
    canonicalize_ledger_rows(rows)
    enrich_trades(rows, str(folder))
    summary = _summary(filtered)
    data = dict(trades=rows, total=len(filtered), scope_total=len(scope), page=number,
                instruments=sorted({str(r["inst"]) for r in scope if r.get("inst")}),
                closed_count=summary["closed_count"], holding_count=len(filtered)-summary["closed_count"],
                mode=mode, revision=token, health=health, unlabeled=unknown,
                updated_at=datetime.fromtimestamp(version[0] // 10**9, timezone.utc).isoformat() if version else None,
                reset_time=reset, era_reset_time=era, timezone=zone,
                summary=summary, all_time_summary=_summary(history), prior_era_summary=_summary(prior),
                reviews=reviews, generation=generation)
    if not page:
        from scripts.db_manager import DB_PATH
        data["db_total"] = count_sqlite_trades(DB_PATH)
    if not version:
        for name in ("summary", "all_time_summary", "prior_era_summary"):
            data[name] = {key: None for key in data[name]}
    return data
