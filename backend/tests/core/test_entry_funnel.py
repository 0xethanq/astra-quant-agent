from decimal import Decimal

from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
from astra_backend.trace.entry_funnel import _replay, entry_funnel
from astra_backend.trace_store import TraceStore

T = 1_800_000_000_000
M = 60_000


def test_entry_funnel_real_archives_scope_retries_and_wait(tmp_path):
    store = TraceStore(tmp_path / "trace.db")
    scope = dict(account_key="a", venue="okx", environment="demo", strategy_version_id="v1")
    for account, version in [("a", "v1"), ("a", "v2"), ("b", "v1")]:
        cid = store.record_cycle(**dict(scope, account_key=account, strategy_version_id=version),
                                 trigger_type="scheduled", as_of_ms=T, created_ms=T,
                                 plan={"decisions": {"BTC": {"original_action": "BUY_LONG"}}, "shared_signal": {}})
        ids = store.upsert_decision_items(cid, [
            dict(item_kind="entry", inst_id="BTC", status="blocked", action="WAIT", reject_stage="gate",
                 reject_detail="direction_pause:wait_conflict", execution_style="pullback_limit",
                 planned_entry_px=100, planned_sl_px=95, planned_tp_px=110, created_ms=T),
            dict(item_kind="entry", inst_id="ETH", action="WAIT", status="wait", created_ms=T),
            dict(item_kind="entry", inst_id="SOL", action="SELL_SHORT", status="submitted", created_ms=T),
            dict(item_kind="entry", inst_id="BNB", action="BUY_LONG", status="blocked", reject_stage="execution",
                 created_ms=T),
            dict(item_kind="position", inst_id="ETH", action="HOLD", status="wait", created_ms=T),
        ])
        if (account, version) == ("a", "v1"):
            for state in ("rejected", "filled"):
                store.upsert_order_intent(**scope, intent_id=ids[2], cycle_id=cid, client_order_id=state,
                                          state=state, inst_id="SOL", side="sell", order_type="limit")
    warehouse = MarketReplayWarehouse(tmp_path / "candle_warehouse.db")
    warehouse.ingest_candles("okx", "BTC", "1m", [[T, 101, 112, 90, 95], [T+M, 101, 103, 99, 102],
                                                 [T+2*M, 102, 111, 101, 110]])
    report = entry_funnel(store, "a", "v1", now_ms=T+60*M)
    assert report["entries"] == report["shared_entries"] == 4
    assert report["counts"] == dict(wait=1, filled=1, execution_failed=1, gate_blocked=1)
    assert report["gate_reasons"] == {"direction": 1}
    assert report["shadow"]["counts"] == {"missed": 1, "unsupported": 1}
    assert report["shadow"]["mean_bps"] == {"missed": "990.00"}
    assert entry_funnel(store, "a", now_ms=T+60*M)["entries"] == 8
    assert entry_funnel(store, "a", now_ms=T+1441*M)["entries"] == 0


def test_shadow_short_fill_gaps_ties_and_no_lookahead():
    row = dict(original_action="SELL_SHORT", action="WAIT", execution_style="pullback_limit",
               entry="100", sl="104", tp="95", completed_ms=T+1)
    end = T+61*M
    tape = {T+M: (99, 106, 94, 100)}
    assert _replay(row, tape, T+M+1) == ("pending", None)
    assert _replay(row, tape, end) == ("avoided", Decimal("-410"))
    tape[T+M] = (99, 102, 94, 100)
    assert _replay(row, tape, end) == ("missing", None)
    tape[T+2*M] = (106, 107, 98, 100)
    assert _replay(row, tape, end) == ("avoided", Decimal("-610"))
    touches = {T+i*M: (99, 100, 95, 98) for i in range(1, 16)}
    assert _replay(row, touches, end) == ("unfilled", None)
    assert _replay(dict(row, entry="0"), tape, end) == ("unsupported", None)
