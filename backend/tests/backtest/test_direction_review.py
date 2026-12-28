"""Direction evidence, timing, isolation and observed-PnL regression tests."""
from dataclasses import asdict
from decimal import Decimal
import json
import os
import sqlite3
import time

import pytest

from astra_backend.direction_review.__main__ import _timestamp
from astra_backend.direction_review.evidence import (
    BAR_MS, CORE, FOUR_HOURS, Evidence, Pause, advance, classify, clock_status,
    VerifiedWatch, timing_issue, trace_clock,
)
from astra_backend.direction_review.report import review
from astra_backend.trace_store import TraceStore

T = _timestamp("2026-12-21T08:00:00+08:00")
SCOPE = {"venue": "okx", "environment": "demo", "account_key": "demo-owner"}
ENTRY = {"action": "BUY_LONG", "execution_style": "pullback_limit"}


def pool(n=3, direction="long", swing="BEAR", stamp=T):
    def instrument(i, name):
        above = (direction == "short") == (i < n)
        position = "ABOVE_VWAP" if above else "BELOW_VWAP"
        return {
            "instId": name + "-USDT-SWAP", "data_quality": "valid",
            "structure_1h": "1H_SWING_" + swing,
            "quant_factors": {"volume_profile": {"value_area_position": position}},
            "closed_15m_evidence": [[stamp - BAR_MS, 100]],
            "features_4h": {"close_4h": 101},
        }
    return {name: instrument(i, name) for i, name in enumerate(CORE)}


@pytest.mark.parametrize("direction,against", [("long", "BEAR"), ("short", "BULL")])
@pytest.mark.parametrize("n,conflict,group", [
    (2, False, "none"), (2, True, "1h"), (3, False, "breadth"), (4, True, "both"),
])
def test_groups(direction, against, n, conflict, group):
    data = pool(n, direction, against if conflict else "CHOP")
    assert classify(data, "SOL", direction) == Evidence(group, n)


def test_incomplete_data_never_shrinks_breadth_denominator():
    data = pool()
    data["BTC"]["structure_1h"] = "HH_HL"
    assert classify(data, "BTC", "long").issue == "unknown_1h_label"
    data["ETH"]["quant_factors"] = None
    assert classify(data, "SOL", "long").issue == "unavailable_vwap"
    del data["BTC"]
    assert classify(data, "SOL", "long").group == "unknown"


@pytest.mark.parametrize("bars,issue", [
    ([], "missing_15m"), ([[T, 1]], "future_15m"),
    ([[T - 2 * BAR_MS, 1]], "stale_15m"),
    ([[T - BAR_MS, 1], [T - BAR_MS, 1]], "discontinuous_15m"),
    ([[T - BAR_MS, 0]], "invalid_15m"),
])
def test_bad_closes(bars, issue):
    data = pool()
    data["BNB"]["closed_15m_evidence"] = bars
    assert timing_issue(data, T, T + 1) == issue
    assert timing_issue(data, T, T + BAR_MS) == "new_close_during_decision"


def test_pause_survives_restart_skipped_bars_and_duplicates():
    def step(pause, now, group="none", issue=None, watch=None):
        return advance(pause, Evidence(group, 3), completed_ms=now, proposed=True,
                       issue=issue, watch=watch)

    blocked, reason = step(Pause(), T + 10, "both")
    assert reason == "wait_conflict"
    assert step(blocked, T + 9)[0] == blocked
    first, reason = step(blocked, T + BAR_MS)
    assert reason == "wait_second_close"
    assert step(first, T + BAR_MS)[0] == first
    restored = Pause(**json.loads(json.dumps(asdict(first))))
    repeated, reason = step(restored, T + BAR_MS + 2)
    assert reason == "wait_second_close"
    assert step(repeated, T + BAR_MS * 3)[1] == "wait_second_close"
    for reset in (step(first, T + BAR_MS + 1, "both"), step(first, T + BAR_MS + 1, issue="stale_15m")):
        assert step(reset[0], T + 2 * BAR_MS)[1] == "wait_second_close"
    clear, reason = step(repeated, T + 2 * BAR_MS)
    assert reason == "released_next_decision"
    assert step(clear, T + 2 * BAR_MS + 1)[1] == "baseline"
    now = T + BAR_MS
    valid = VerifiedWatch(T + 11, now, now + BAR_MS)
    assert step(blocked, now, watch=valid)[1] == "confirmed_recheck"
    assert step(blocked, now, "both", watch=valid)[1] == "wait_conflict"
    for invalid in (
        VerifiedWatch(T, now, now + BAR_MS), VerifiedWatch(now, now, now + BAR_MS),
        VerifiedWatch(T + 11, now, now), VerifiedWatch(T + 11, now, now + BAR_MS + 1),
        VerifiedWatch(T + 11, now + BAR_MS, now + 2 * BAR_MS),
    ):
        assert step(blocked, now, watch=invalid)[1] == "wait_second_close"


def record(store, cid, *, stamp=T, owner=SCOPE, shared=False, clock=None, snapshot_owner=None, missing=None):
    data = pool(stamp=stamp)
    if missing:
        del data[missing]
    snapshot = {
        "as_of_ms": stamp, "account": snapshot_owner or owner, "instruments": list(data.values()),
        "context": {"direction_clock": clock} if clock is not None else {},
    }
    plan = {"decisions": {"SOL-USDT-SWAP": ENTRY}}
    if shared:
        plan["shared_signal"] = {"publisher_venue": "source"}
    store.record_cycle(
        **owner, cycle_id=cid, trigger_type="scheduled", as_of_ms=stamp, created_ms=stamp + 1,
        strategy_schema="llm_portfolio_v2", snapshot=snapshot, plan=plan,
    )


def leg(cid, amount):
    return {
        "id": cid, "venue": "okx", "environment": "demo", "status_code": "closed",
        "open_cycle_id": cid, "inst": "SOL", "side_code": "long", "net_pnl": amount,
        "close_time": "2026-12-21 08:05:00",
    }


def test_readonly_attribution_and_decision_day(tmp_path):
    db = tmp_path / "astra_trace.db"
    store = TraceStore(db)
    record(store, "local")
    record(store, "shared", shared=True)
    record(store, "live", owner={**SCOPE, "environment": "live"})
    store.upsert_order_intent(
        **SCOPE, client_order_id="cl1", intent_id="i1", cycle_id="local", inst_id="SOL-USDT-SWAP",
        side="buy", pos_side="long", order_type="ioc", state="filled", created_ms=T + 2,
    )
    rows = [
        leg("local", "0.11"), {**leg("local", "-0.12"), "id": "second"},
        leg("shared", 40), {**leg("live", 10), "environment": "live"},
        {**leg("local", 30), "close_time": "2026-12-21T00:15:00Z", "id": "later"},
    ]
    path = tmp_path / "trading_ledger.json"
    path.write_text(json.dumps(rows))
    candles = sqlite3.connect(tmp_path / "candle_warehouse.db")
    with candles:
        candles.execute("CREATE TABLE candles (venue, symbol, bar, ts_ms, close)")
        candles.executemany(
            "INSERT INTO candles VALUES ('okx','SOL-USDT-SWAP','4h',?,?)",
            [(T - 2 * FOUR_HOURS, 101), (T - FOUR_HOURS, 102), (T, 101)],
        )
    candles.close()
    before = db.read_bytes(), path.read_bytes()
    data = review(tmp_path, "okx", T, T + BAR_MS)
    assert data["cycles"] == {"local_cycles": 1, "subscriber_cycles": 1}
    assert data["outcomes"]["both"]["net"] == Decimal("-0.01")
    assert data["daily_by_decision_shanghai"]["2026-12-21"]["both"]["groups"] == 1
    assert data["matched"][0]["four_hour_check"] == "price_matches_previous"
    assert data["matched"][0]["source_clock"] == "legacy_unverified"
    assert data["matched"][0]["e_ioc_conflict"]
    assert data["flagged_observed_outcomes"]["g_wait"]["wins"] == 0
    assert "demo-owner" not in json.dumps(data, default=str)
    assert before == (db.read_bytes(), path.read_bytes())
    assert review(tmp_path, "okx", T, T + BAR_MS) == data
    path.write_text(json.dumps(rows + [rows[0]]))
    with pytest.raises(ValueError, match="duplicate ledger"):
        review(tmp_path, "okx", T, T + BAR_MS)


@pytest.mark.parametrize("missing,issue", [
    ("SOL", "missing_or_invalid_market"), (None, "missing_input_clock"),
])
def test_missing_evidence_preserves_outcome_but_cannot_confirm(tmp_path, missing, issue):
    store = TraceStore(tmp_path / "astra_trace.db")
    record(store, "local", missing=missing, clock={})
    (tmp_path / "trading_ledger.json").write_text(json.dumps([leg("local", 10)]))
    report = review(tmp_path, "okx", T, T + BAR_MS)
    row, = report["matched"]
    assert row["issue"] == issue
    assert row["group"] == ("unknown" if missing else "both")
    assert row["g_diagnostic"] == "unavailable"
    assert not report["flagged_observed_outcomes"]


def test_refuse_ambiguous_scope(tmp_path):
    store = TraceStore(tmp_path / "astra_trace.db")
    (tmp_path / "trading_ledger.json").write_text("[]")
    other = {**SCOPE, "account_key": "another"}
    record(store, "one", snapshot_owner=other)
    with pytest.raises(ValueError, match="scope"):
        review(tmp_path, "okx", T, T + BAR_MS)
    record(store, "two", owner=other)
    with pytest.raises(ValueError, match="one demo account"):
        review(tmp_path, "okx", T, T + BAR_MS)


def test_trace_clock_and_crossed_close(tmp_path):
    package = {
        "instId": "SOL-USDT-SWAP", "source": "cached_prefetched_and_snapshot",
        "bars_1h": [[str(T - 4 * BAR_MS)]], "trend_4h_bar_open_ms": T - FOUR_HOURS,
    }
    clock = trace_clock([package], T - 1)
    source = clock["instruments"]["SOL-USDT-SWAP"]
    assert source["prefetched"] and clock_status(source, T) == "aligned"
    assert clock_status(source, T - 1).startswith("future")
    assert clock_status(source, T + 4 * BAR_MS).startswith("stale")
    store = TraceStore(tmp_path / "astra_trace.db")
    record(store, "one", clock=clock)
    (tmp_path / "trading_ledger.json").write_text(json.dumps([leg("one", 10)]))
    report = review(tmp_path, "okx", T, T + BAR_MS)
    assert report["matched"][0]["issue"] == "new_close_during_decision"
    assert report["g_plan_diagnostics"] == {"unavailable": 1}
    assert not report["flagged_observed_outcomes"]


@pytest.mark.parametrize("environment", ["live", "demo"])
def test_dispatch_records_clock_for_demo_only(tmp_path, monkeypatch, environment):
    from astra_backend import trace_store
    from scripts.brain.dispatch_trace import _record_dispatch_trace

    store = TraceStore(tmp_path / "astra_trace.db")
    monkeypatch.setattr(trace_store, "get_trace_store", lambda: store)
    packages = list(pool().values())
    cid = _record_dispatch_trace(
        runtime_context={**SCOPE, "environment": environment, "as_of_ms": T}, packages=packages,
        strategy={}, brain_output={"decisions": {}}, standard_cache={}, pos_mgmt_list=[],
        macro_summary="", full_prompt_text="", raw_res={}, t0=T // 1000, time_mod=time, os_mod=os,
    )
    assert cid
    ctx = store.get_cycle(cid)["snapshot"]["context"]
    if environment == "demo":
        assert ctx["direction_clock"] == trace_clock(packages, T)
    else:
        assert "direction_clock" not in ctx
