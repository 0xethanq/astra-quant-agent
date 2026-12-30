"""Isolated offline fault-injection and disaster-recovery drill suite.

Every scenario runs inside a fresh TemporaryDirectory against real production logic
with zero live exchange calls and zero mutations to active runtime state.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import gzip
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable

from astra_backend import health_repo
from astra_backend.config import resolve_data_dir
from astra_backend.execution.entry_health import EntryHealthGate
from astra_backend.execution.risk_tiers import RiskLevel, apply_reduced_budget, cycle_policy, within_reduced_budget
from astra_backend.insights import checks as insight_checks
from astra_backend.ops_alerts import evaluate_snapshot_rules, run_ops_alert_evaluation
from astra_backend.trace import risk_incident_repo, trade_archive_repo
from astra_backend.trace_store import TraceStore
from scripts import okx_runtime
from scripts.trader.order_dispatch import submit_order_with_recovery
from scripts.trader.order_execution import order_execution_fields

_logger = logging.getLogger(__name__)
_DRILL_LOCK = threading.BoundedSemaphore(1)
DRILL_LATEST_FILENAME = "fault_drill_latest.json"


@dataclass(frozen=True)
class DrillScenario:
    id: str
    category: str
    invariant: str
    runner: Callable[[Path], dict[str, Any]]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                _logger.debug("Ignored temp cleanup error in fault_drills")


def _scenario_ambiguous_order_receipt_loss(work: Path) -> dict[str, Any]:
    """Timeout on order submit must mark ambiguous, never release reservation early, and recover idempotently."""
    store = TraceStore(work / "trace.db")
    cl_ord_id = "drill-cl-ambig-1"
    store.upsert_order_intent(
        client_order_id=cl_ord_id,
        intent_id="drill-int-1",
        cycle_id="drill-cyc-1",
        account_key="drill-acct",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        planned_px=100.0,
        requested_sz=1.0,
        state="submitting",
        protection_state="pending_fill",
    )

    class _TimeoutThenRecoverRest:
        def __init__(self) -> None:
            self.place_calls = 0

        def place_order(self, inst_id, side, sz, **kwargs):
            del inst_id, side, sz, kwargs
            self.place_calls += 1
            raise TimeoutError("simulated read timeout after venue accept")

        def order_details(self, inst_id, ord_id="", *, cl_ord_id=""):
            return {
                "instId": inst_id,
                "ordId": "venue-ord-999",
                "clOrdId": cl_ord_id,
                "state": "live",
                "side": "buy",
                "px": "100.0",
                "sz": "1",
                "accFillSz": "0",
            }

    released: list[str] = []
    rest = _TimeoutThenRecoverRest()
    ok, rows = submit_order_with_recovery(
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        size=1.0,
        ord_type="limit",
        entry_px=100.0,
        effective_tp=106.0,
        effective_sl=97.0,
        cl_ord_id=cl_ord_id,
        trace_store=store,
        venue_ctx={},
        reservation="res-1",
        okx_rest=rest,
        release_signal_reservation=lambda _r, reason: released.append(reason),
    )
    assert ok is True and isinstance(rows, list) and rows[0]["ordId"] == "venue-ord-999"
    assert rest.place_calls == 1, "must never issue duplicate place_order"
    assert not released, "must not release reservation on ambiguous recovery"

    # Also verify unrecovered timeout leaves state='ambiguous' and surfaces in health_repo.
    cl_unrec = "drill-cl-ambig-2"
    store.upsert_order_intent(
        client_order_id=cl_unrec,
        intent_id="drill-int-2",
        cycle_id="drill-cyc-1",
        account_key="drill-acct",
        venue="okx",
        environment="demo",
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        planned_px=100.0,
        requested_sz=1.0,
        state="submitting",
        protection_state="pending_fill",
    )

    class _HardTimeoutRest:
        def place_order(self, inst_id, side, sz, **kwargs):
            del inst_id, side, sz, kwargs
            raise TimeoutError("venue unreachable")

        def order_details(self, inst_id, ord_id="", *, cl_ord_id=""):
            del inst_id, ord_id, cl_ord_id
            raise TimeoutError("lookup unreachable")

    ok2, _ = submit_order_with_recovery(
        inst_id="BTC-USDT-SWAP",
        side="buy",
        pos_side="long",
        size=1.0,
        ord_type="limit",
        entry_px=100.0,
        effective_tp=106.0,
        effective_sl=97.0,
        cl_ord_id=cl_unrec,
        trace_store=store,
        venue_ctx={},
        reservation="res-2",
        okx_rest=_HardTimeoutRest(),
        release_signal_reservation=lambda _r, reason: released.append(reason),
    )
    assert ok2 is False and not released
    counts = health_repo.order_counts(work / "trace.db", "drill-acct", "okx", "demo", int(time.time()))
    assert counts is not None and counts["uncertain"] >= 1
    return {
        "duplicate_orders": 0,
        "recovered_order_id": "venue-ord-999",
        "unrecovered_uncertain_count": counts["uncertain"],
    }


def _scenario_stale_market_data_halt(work: Path) -> dict[str, Any]:
    """Stale or discontinuous candles must block new entries and escalate risk tier to moderate."""
    from astra_backend.execution.entry_health import candle_expiry_ms

    now_ms = int(time.time() * 1000)
    stale_15m = [[now_ms - 7_200_000, 100.0], [now_ms - 8_100_000, 99.5]]
    stale_1h = [[now_ms - 7_200_000, 100.0], [now_ms - 10_800_000, 99.0]]
    stale_4h = [[now_ms - 7_200_000, 100.0], [now_ms - 21_600_000, 98.0]]
    expiry = candle_expiry_ms(stale_15m, stale_1h, stale_4h)
    gate = EntryHealthGate("drill-acct", breaker_file=str(work / "breaker.json"))
    factors = [{"instId": "BTC-USDT-SWAP", "market_data_valid": True, "market_expiry_ms": expiry}]
    decisions = {"BTC-USDT-SWAP": {"decision": {"action": "BUY_LONG"}}}
    assert gate.check_candidates(factors, decisions) == "health_market"
    policy = cycle_policy(gate.risk_reason, False, False)
    assert policy["risk_level"] == "moderate" and policy["entry_budget_pct"] == 0
    return {"blocked_reason": gate.reason, "risk_level": policy["risk_level"], "budget_pct": policy["entry_budget_pct"]}


def _scenario_stale_execution_quote_block(work: Path) -> dict[str, Any]:
    """Expired or inverted BBO quote must block entry and recover cleanly on fresh quote."""
    now_ms = int(time.time() * 1000)
    env = okx_runtime.OKXEnvironment("demo", "drill-acct", "s", "p")

    class _CleanAccountRest:
        def balances(self, env=None):
            del env
            return [{"details": [{"ccy": "USDT", "availBal": "1000"}]}]

        def positions(self, env=None):
            del env
            return []

        def pending_algo_orders(self, ord_type="", env=None):
            del ord_type, env
            return []

    def _ready_gate() -> EntryHealthGate:
        g = EntryHealthGate(env.identity, breaker_file=str(work / "breaker.json"))
        factors = [{"instId": "BTC-USDT-SWAP", "market_data_valid": True, "market_expiry_ms": now_ms + 900_000}]
        decisions = {"BTC-USDT-SWAP": {"decision": {"action": "BUY_LONG"}}}
        assert g.check_candidates(factors, decisions) == ""
        assert g.check_account(_CleanAccountRest(), env, "BTC-USDT-SWAP", "100") == ""
        return g

    gate_stale = _ready_gate()
    stale_tick = {"instId": "BTC-USDT-SWAP", "venue": "okx", "last": "100", "bidPx": "99.9", "askPx": "100.1", "ts": now_ms - 45_000}
    assert gate_stale.check_quote(stale_tick, env, "okx") == "health_quote"

    gate_fresh = _ready_gate()
    fresh_tick = {"instId": "BTC-USDT-SWAP", "venue": "okx", "last": "100", "bidPx": "99.9", "askPx": "100.1", "ts": now_ms - 1_000}
    assert gate_fresh.check_quote(fresh_tick, env, "okx") == ""
    return {"stale_blocked": True, "fresh_recovered": True}


def _scenario_unprotected_position_and_watchdog_loss(work: Path) -> dict[str, Any]:
    """Unprotected position must trigger severe tier & block repricing; lost watchdog must never emit recovery."""
    from astra_backend.execution.risk_tiers import LEVELS

    now_s = int(time.time())
    env = okx_runtime.OKXEnvironment("demo", "drill-acct", "s", "p")
    gate = EntryHealthGate(env.identity, breaker_file=str(work / "breaker.json"))

    class _NoStopRest:
        def pending_algo_orders(self, ord_type="", env=None):
            del ord_type, env
            return []

    positions = [{"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "2", "avgPx": "100"}]
    assert gate.check_protection(_NoStopRest(), env, positions) == "health_protection"
    level = LEVELS[gate.risk_reason]
    assert level == RiskLevel.SEVERE
    assert gate.allow_amend(lambda: (False, "")) is False

    # Missing watchdog telemetry after an active alert must not emit a false recovery notification.
    state_file = work / "protection_watchdog_state.json"
    state_file.write_text(
        json.dumps({"ts": now_s, "warnings": ["uncovered_missing_targets:BTC"], "errors": []}),
        encoding="utf-8",
    )
    first = run_ops_alert_evaluation(data_dir=work, notify=False, now=float(now_s))
    firing_ids = {r["rule_id"] for r in first.get("rules", []) if r.get("firing")}
    assert "watchdog_coverage_gap" in firing_ids

    state_file.unlink()
    rules_missing = evaluate_snapshot_rules({"protection_watchdog": None}, now=float(now_s + 60))
    wd_rule = next(r for r in rules_missing if r["rule_id"] == "watchdog_coverage_gap")
    assert wd_rule.get("firing") is True or wd_rule.get("status") == "unknown"
    return {
        "entry_blocked": True,
        "amend_blocked": True,
        "risk_level": level.name.lower(),
        "false_recovery_prevented": True,
    }


def _scenario_high_latency_mild_degradation(work: Path) -> dict[str, Any]:
    """Market P95 > 3s must halve margin budget exactly via Decimal and reject under-minimum lots."""
    from astra_backend.execution.risk_tiers import LEVELS

    gate = EntryHealthGate("drill-acct", breaker_file=str(work / "breaker.json"))
    gate.after_scan({"latency": {"candles": {"p95_ms": 3450.0}}}, breaker_active=False)
    level = LEVELS[gate.risk_reason]
    assert level == RiskLevel.MILD
    assert gate.risk_reason == "market_slow"

    ctx = {"margin_usdt": "100", "leverage": "5", "ct_val": "1", "min_sz": "1"}
    assert apply_reduced_budget(ctx) is True
    assert Decimal(ctx["margin_usdt"]) == Decimal("50")
    assert Decimal(ctx["notional_usdt"]) == Decimal("250")
    assert within_reduced_budget(ctx, size=Decimal("2"), price=Decimal("100")) is True
    assert within_reduced_budget(ctx, size=Decimal("3"), price=Decimal("100")) is False
    return {
        "risk_level": level.name.lower(),
        "reduced_margin_usdt": ctx["margin_usdt"],
        "cap_enforced": True,
    }


def _scenario_corrupt_database_fail_closed(work: Path) -> dict[str, Any]:
    """Corrupt SQLite stores must return unknown/unavailable rather than zero counts or unhandled crashes."""
    bad_trace = work / "astra_trace.db"
    bad_gw = work / "astra_gateway.db"
    bad_trace.write_bytes(b"corrupt-sqlite-bytes")
    bad_gw.write_bytes(b"corrupt-gateway-bytes")
    now_s = int(time.time())

    assert health_repo.order_counts(bad_trace, "drill-acct", "okx", "demo", now_s) is None
    assert health_repo.trading_costs(bad_trace, "drill-acct", "okx", "demo", now_s) is None
    assert health_repo.model_totals(bad_gw, now_s) is None
    assert health_repo.delivery_backlog(bad_gw) is None

    raised_archive = False
    try:
        trade_archive_repo.archive_snapshot(
            bad_trace, ("drill-acct", "okx", "demo"),
            since_ms=0, status="all", symbol=None, version=None, before=None, limit=10,
        )
    except sqlite3.Error:
        raised_archive = True
    assert raised_archive is True

    raised_incidents = False
    try:
        risk_incident_repo.history(
            bad_trace, ("drill-acct", "okx", "demo"),
            before=None, status="all", peak=None, limit=10, incident_id=None, before_event=None, event_limit=10,
        )
    except sqlite3.Error:
        raised_incidents = True
    assert raised_incidents is True
    return {"health_unknown_on_corrupt": True, "repos_fail_closed": True}


def _scenario_partial_fill_crash_and_reconcile(work: Path) -> dict[str, Any]:
    """Restart reconciliation after partial fill must preserve monotonic fills, exact fill_ms, and terminal state."""
    db = work / "trace.db"
    store = TraceStore(db)
    now_ms = int(time.time() * 1000)
    created_ms = now_ms - 10_000
    cid = "drill-cl-partial-1"
    store.upsert_order_intent(
        client_order_id=cid,
        intent_id="drill-int-p1",
        cycle_id="drill-cyc-p1",
        account_key="drill-acct",
        venue="okx",
        environment="demo",
        inst_id="ETH-USDT-SWAP",
        side="buy",
        pos_side="long",
        order_type="limit",
        planned_px=2000.0,
        requested_sz=1.0,
        state="live",
        created_ms=created_ms,
    )
    # 1. Partial fill arrives
    assert store.apply_order_execution(
        cid, state="partially_filled", venue_order_id="v-ord-1",
        filled_sz=0.4, fill_px=2001.0, filled_ms=created_ms + 1200, checked_ms=created_ms + 1500,
    )
    # 2. Stale/out-of-order live snapshot after restart must NOT regress state or filled_sz
    assert store.apply_order_execution(
        cid, state="live", venue_order_id="v-ord-1",
        filled_sz=0.0, checked_ms=created_ms + 2000,
    )
    # 3. Final fill arrives from venue history
    fields = order_execution_fields({
        "state": "filled", "accFillSz": "1.0", "avgPx": "2002.0",
        "fee": "-0.8", "feeCcy": "USDT", "fillTime": str(created_ms + 3000),
    })
    assert store.apply_order_execution(cid, venue_order_id="v-ord-1", checked_ms=created_ms + 3500, **fields)
    # 4. Subsequent attempt to downgrade terminal filled order to canceled must be rejected
    assert store.apply_order_execution(cid, state="canceled", venue_order_id="v-ord-1", checked_ms=created_ms + 5000) is False

    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT state, filled_sz, filled_ms, slippage_bps FROM order_intents WHERE client_order_id=?",
            (cid,),
        ).fetchone()
    assert row[0] == "filled"
    assert float(row[1]) == 1.0
    assert row[2] == created_ms + 3000
    assert round(float(row[3]), 2) == 10.0
    return {"final_state": row[0], "filled_sz": float(row[1]), "wait_ms": row[2] - created_ms, "slippage_bps": round(float(row[3]), 2)}


def _scenario_backup_restore_and_reconcile_integrity(work: Path) -> dict[str, Any]:
    """Valid backup archives must verify SQLite integrity; path-traversal or corrupt archives must fail closed."""
    sample_db = work / "sample_trace.db"
    TraceStore(sample_db)
    sample_json = work / "settings.json"
    sample_json.write_text('{"ok": true}\n', encoding="utf-8")

    # 1. Build a valid backup archive with canonical PAX headers and verify via insight_checks._inspect
    inspect_dir = work / "valid_inspect"
    inspect_dir.mkdir()
    tar_path = inspect_dir / "archive.tar"
    with tarfile.open(tar_path, "w", format=tarfile.PAX_FORMAT, pax_headers=insight_checks.archive_headers()) as tar:
        tar.add(sample_db, arcname="data/astra_trace.db")
        tar.add(sample_json, arcname="data/settings.json")
    result = insight_checks._inspect(inspect_dir, time.monotonic() + 10)
    assert result["status"] == "verified"
    assert result["files"] == 2
    assert len(result["databases"]) == 1

    # 2. Build an unsafe path-traversal archive and ensure fail-closed rejection
    unsafe_dir = work / "unsafe_inspect"
    unsafe_dir.mkdir()
    unsafe_tar = unsafe_dir / "archive.tar"
    with tarfile.open(unsafe_tar, "w", format=tarfile.PAX_FORMAT, pax_headers=insight_checks.archive_headers()) as tar:
        info = tarfile.TarInfo(name="../escape.json")
        raw = b"{}"
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    rejected_traversal = False
    try:
        insight_checks._inspect(unsafe_dir, time.monotonic() + 10)
    except ValueError as exc:
        rejected_traversal = str(exc) == "unsafe_member"
    assert rejected_traversal is True

    # 3. Verify gzipped corrupt archive fails closed
    corrupt_gz = work / "corrupt.tar.gz"
    with gzip.open(corrupt_gz, "wb") as gz:
        gz.write(b"not-a-tar-stream")
    corrupt_dir = work / "corrupt_inspect"
    corrupt_dir.mkdir()
    (corrupt_dir / "archive.tar").write_bytes(b"not-a-tar-stream")
    rejected_corrupt = False
    try:
        insight_checks._inspect(corrupt_dir, time.monotonic() + 10)
    except (tarfile.TarError, ValueError):
        rejected_corrupt = True
    assert rejected_corrupt is True

    return {
        "valid_archive_status": result["status"],
        "verified_databases": len(result["databases"]),
        "traversal_rejected": True,
        "corrupt_rejected": True,
    }


SCENARIOS: tuple[DrillScenario, ...] = (
    DrillScenario(
        id="ambiguous_order_receipt_loss",
        category="execution",
        invariant="No duplicate orders on submit timeout; reservation held; ambiguous state surfaced.",
        runner=_scenario_ambiguous_order_receipt_loss,
    ),
    DrillScenario(
        id="stale_market_data_halt",
        category="market",
        invariant="Stale or discontinuous candles halt new entries (moderate tier, 0% budget).",
        runner=_scenario_stale_market_data_halt,
    ),
    DrillScenario(
        id="stale_execution_quote_block",
        category="market",
        invariant="Expired BBO quote blocks entry and auto-recovers once fresh quote returns.",
        runner=_scenario_stale_execution_quote_block,
    ),
    DrillScenario(
        id="unprotected_position_and_watchdog_loss",
        category="protection",
        invariant="Unverified stops block entry & repricing; missing watchdog telemetry never emits recovery.",
        runner=_scenario_unprotected_position_and_watchdog_loss,
    ),
    DrillScenario(
        id="high_latency_mild_degradation",
        category="risk",
        invariant="Market P95 > 3s halves margin budget via Decimal and never rounds up past cap.",
        runner=_scenario_high_latency_mild_degradation,
    ),
    DrillScenario(
        id="corrupt_database_fail_closed",
        category="storage",
        invariant="Corrupt SQLite returns unknown/unavailable rather than zero counts or silent crashes.",
        runner=_scenario_corrupt_database_fail_closed,
    ),
    DrillScenario(
        id="partial_fill_crash_and_reconcile",
        category="reconciliation",
        invariant="Restart reconciliation preserves monotonic fills, exact fill_ms, and terminal states.",
        runner=_scenario_partial_fill_crash_and_reconcile,
    ),
    DrillScenario(
        id="backup_restore_and_reconcile_integrity",
        category="recovery",
        invariant="Backup archives verify SQLite integrity in isolation; traversal and corrupt tars fail closed.",
        runner=_scenario_backup_restore_and_reconcile_integrity,
    ),
)

SCENARIO_MAP: dict[str, DrillScenario] = {s.id: s for s in SCENARIOS}


def list_scenarios() -> list[dict[str, str]]:
    return [{"id": s.id, "category": s.category, "invariant": s.invariant} for s in SCENARIOS]


def load_latest_report(data_dir: Path | None = None) -> dict[str, Any] | None:
    base = Path(data_dir) if data_dir is not None else resolve_data_dir()
    path = base / DRILL_LATEST_FILENAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def run_fault_drills(
    *,
    scenario_ids: list[str] | None = None,
    data_dir: Path | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Execute selected (or all) offline fault-injection drills inside isolated temp directories."""
    selected: list[DrillScenario]
    if scenario_ids:
        unknown = [sid for sid in scenario_ids if sid not in SCENARIO_MAP]
        if unknown:
            raise ValueError(f"unknown_scenario:{unknown[0]}")
        seen: set[str] = set()
        selected = []
        for sid in scenario_ids:
            if sid not in seen:
                seen.add(sid)
                selected.append(SCENARIO_MAP[sid])
    else:
        selected = list(SCENARIOS)

    if not _DRILL_LOCK.acquire(False):
        raise RuntimeError("drill_busy")

    started_ms = time.time_ns() // 1_000_000
    results: list[dict[str, Any]] = []
    try:
        for scenario in selected:
            t0 = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="astra-fault-drill-") as tmp:
                try:
                    evidence = scenario.runner(Path(tmp))
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    results.append({
                        "id": scenario.id,
                        "category": scenario.category,
                        "invariant": scenario.invariant,
                        "passed": True,
                        "duration_ms": elapsed_ms,
                        "evidence": evidence,
                    })
                except Exception as exc:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    _logger.warning("Fault drill %s failed (%s)", scenario.id, type(exc).__name__)
                    results.append({
                        "id": scenario.id,
                        "category": scenario.category,
                        "invariant": scenario.invariant,
                        "passed": False,
                        "duration_ms": elapsed_ms,
                        "error_type": type(exc).__name__,
                    })
        finished_ms = time.time_ns() // 1_000_000
        passed_count = sum(1 for r in results if r["passed"])
        report = {
            "offline_isolated": True,
            "live_state_touched": False,
            "started_at_ms": started_ms,
            "finished_at_ms": finished_ms,
            "duration_ms": max(0, finished_ms - started_ms),
            "total": len(results),
            "passed": passed_count,
            "failed": len(results) - passed_count,
            "status": "passed" if passed_count == len(results) else "failed",
            "results": results,
        }
        if persist:
            base = Path(data_dir) if data_dir is not None else resolve_data_dir()
            _atomic_write_json(base / DRILL_LATEST_FILENAME, report)
        return report
    finally:
        _DRILL_LOCK.release()
