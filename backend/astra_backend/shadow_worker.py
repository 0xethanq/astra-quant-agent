"""Bounded, account-scoped handoff from the trader to the control-plane worker."""
from __future__ import annotations

import json
import logging
import threading
import time

from astra_backend.file_locks import file_lock, try_file_lock
from astra_backend.policy.io import _atomic_write_json
from astra_backend.shadow_evaluation import decision_summary
from astra_backend.shadow_runner import _account_arms_dir, _account_state_path, _read_session, step_shadow_for_account
from astra_backend.strategy_workbench import _path, _read, account_key

_log = logging.getLogger(__name__)
_MAX_AGE_MS = 15 * 60_000


def _identity(account):
    state = _read(_path())
    history = state["activation_history"].get(account) or []
    return [state["active"].get(account), history[-1]["at"] if history else None]


def _count(directory, key):
    path = directory / "delivery.json"
    with file_lock(path):
        data = _read_session(path) or {}
        data[key] = data.get(key, 0) + 1
        _atomic_write_json(path, data)


def _attach_market(payload, primary):
    """Use the recorded instrument inputs only. Positions and orders stay virtual."""
    from astra_backend.trace_store import get_trace_store

    decisions = payload["live_brain_cache"]
    ids = {item["cycle_id"] for item in decisions.values() if item.get("cycle_id")}
    if len(ids) != 1:
        payload["live_brain_cache"] = {}
        return
    cycle_id = ids.pop()
    cycle = get_trace_store().get_cycle(cycle_id)
    if (not cycle or cycle["account_key"] != payload["account"]
            or cycle["strategy_version_id"] != primary
            or not 0 <= payload["as_of_ms"] - cycle["as_of_ms"] < _MAX_AGE_MS):
        payload["live_brain_cache"] = {}
        return
    snapshot = cycle.get("snapshot") or {}
    by_id = {row["instId"]: row for row in snapshot.get("instruments", [])}
    decisions = {iid: entry for iid, entry in decisions.items()
                 if iid in by_id and entry.get("cycle_id") == cycle_id}
    payload["live_brain_cache"] = decisions
    source = "shared" if (cycle.get("plan") or {}).get("shared_signal") is not None else "local"
    for factor in payload["all_factors"]:
        iid = factor.get("instId")
        if iid in by_id:
            factor["_primary_market"] = by_id[iid]
            factor["_primary_fingerprint"] = snapshot.get("market_fingerprint")
            factor["_primary_as_of_ms"] = cycle["as_of_ms"]
            if iid in decisions:
                decisions[iid].update(source=source, trigger=cycle["trigger_type"], as_of_ms=cycle["as_of_ms"])
            rate = by_id[iid].get("funding_rate_fraction")
            if rate is not None:
                factor.update(fundingRate=rate, funding_rate_available=True, funding_rate_unit="fraction")


def enqueue_snapshot(account, *, all_factors, live_brain_cache, live_equity_usdt, as_of_ms):
    """Keep the most recent snapshot only. Never queue a backlog of stale AI calls."""
    directory = _account_arms_dir(account).parent
    cfg = _read_session(directory / "portfolio.json")
    if cfg and (not cfg.get("enabled") or not cfg.get("selected_version_ids")):
        return False
    if not cfg and not (_account_state_path(account).exists() or (directory / "arms").is_dir()):
        return False
    from astra_backend.direction_review.guard import direction_pause_enabled, direction_pause_release_bars

    release = direction_pause_release_bars() if direction_pause_enabled() else 0
    all_factors = [{**row, "_direction_bars": release} for row in all_factors]
    decisions = {}
    for symbol, entry in (live_brain_cache or {}).items():
        if isinstance(entry, dict):
            decision = entry["decision"] if isinstance(entry.get("decision"), dict) else entry
            decisions[symbol] = {"action": decision.get("action"), "reason": decision_summary(decision),
                                 "cycle_id": decision.get("cycle_id") or entry.get("cycle_id"), "entry_price": decision.get("entry_price")}
    payload = dict(account=account, primary=_identity(account), revision=(cfg or {}).get("revision", 0),
                   all_factors=all_factors, live_brain_cache=decisions,
                   live_equity_usdt=live_equity_usdt, as_of_ms=as_of_ms)
    if len(json.dumps(payload, allow_nan=False).encode()) > 8 * 1024 * 1024:
        raise ValueError("Shadow snapshot exceeds 8 MiB")
    path = directory / "pending.json"
    with file_lock(path):
        previous = _read_session(path)
        if previous and previous.get("as_of_ms", 0) >= as_of_ms:
            _count(directory, "discarded")
            return False
        if previous:
            _count(directory, "replaced")
        _atomic_write_json(path, payload)
    return True


def consume_snapshot(account, now_ms):
    directory = _account_arms_dir(account).parent
    path = directory / "pending.json"
    if not path.exists():
        return
    with try_file_lock(directory / ".worker.lock") as lease:
        if lease is None:
            return
        with file_lock(path):
            if not path.exists():
                return
            payload = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
        cfg = _read_session(directory / "portfolio.json") or {}
        primary = payload.pop("primary")
        if (payload["account"] != account or account != account_key()
                or not 0 <= now_ms - payload["as_of_ms"] < _MAX_AGE_MS
                or primary != _identity(account)
                or payload.pop("revision") != cfg.get("revision", 0)):
            _count(directory, "discarded")
            _log.info("Discarded stale shadow snapshot")
            return
        if now_ms - payload["as_of_ms"] > 60_000:
            _count(directory, "delayed")
        _attach_market(payload, primary[0])
        step_shadow_for_account(**payload, expected_primary=primary, expected_revision=cfg.get("revision", 0))


def start_shadow_worker():
    stop = threading.Event()

    def run():
        while not stop.wait(2):
            try:
                consume_snapshot(account_key(), int(time.time() * 1000))
            except Exception as exc:
                _log.warning("Shadow snapshot failed", extra={"reason": type(exc).__name__})

    threading.Thread(target=run, name="shadow-portfolio", daemon=True).start()
    return stop
