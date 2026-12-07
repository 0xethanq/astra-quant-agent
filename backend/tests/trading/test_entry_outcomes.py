import json
from types import SimpleNamespace

from astra_backend.trace_store import TraceStore
from scripts.trader.entry_outcomes import record_entry_outcomes, reconcile_entry_outcomes, with_entry_outcomes
from scripts.okx_runtime import OKXEnvironment


INST = 'BTC-USDT-SWAP'
HISTORY = {'time': '2026-11-29 21:45:05', 'policy_hash': 'policy'}
DEMO = OKXEnvironment('demo', 'demo-key', '', '')


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


def save(tmp_path, *, cancellations=(), outcome=None):
    decision = {'time_str': HISTORY['time'], 'policy_hash': 'policy', 'name': 'BTC',
                'decision': {'action': 'BUY_LONG', 'confidence': 80}}
    return record_entry_outcomes(
        tmp_path, decisions={INST: decision} if outcome else {},
        outcomes={INST: outcome} if outcome else {}, cancellations=cancellations,
        env=DEMO, write_json=write_json)


def poll(tmp_path, cycles, *, pending=(), history=()):
    def request(method, path, params, *, env, timeout):
        assert method == 'GET' and env is DEMO
        return pending if path.endswith('orders-pending') else history

    reconcile_entry_outcomes(tmp_path, cycles=cycles, env=DEMO,
                             okx_rest=SimpleNamespace(request=request), write_json=write_json)


def test_only_exchange_evidence_confirms_fill_and_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr('scripts.okx_runtime.current_environment', lambda: DEMO)
    cycles = save(tmp_path, outcome={'status': 'submitted', 'order_id': '101', 'stop_loss': 90})
    read = lambda: with_entry_outcomes([HISTORY], tmp_path)[0]['entry_execution'][0]
    assert read()['status'] == 'submitted'

    order = {'instId': INST, 'ordId': '101', 'state': 'partially_filled', 'accFillSz': '2'}
    poll(tmp_path, cycles, pending=[order])
    assert read()['status'] == 'partially_filled'

    cycles = save(tmp_path, cancellations=[{'instId': INST, 'ordId': '101', 'reason': 'TTL'}])
    poll(tmp_path, cycles)
    assert read()['status'] == 'submitted'
    assert 'reason' not in read()

    poll(tmp_path, cycles, history=[{**order, 'state': 'canceled'}])
    row = read()
    assert (row['status'], row['filled_size'], row['reason'], row['stop_loss']) == ('canceled', '2', 'TTL', 90)


def test_feed_join_requires_matching_cycle_policy_and_account(tmp_path, monkeypatch):
    monkeypatch.setattr('scripts.okx_runtime.current_environment', lambda: DEMO)
    cycles = save(tmp_path, outcome={'status': 'submitted', 'order_id': '102'})
    other = {'instId': 'ETH-USDT-SWAP', 'ordId': '102', 'state': 'filled'}
    target = {'instId': INST, 'ordId': '102', 'state': 'filled', 'accFillSz': '1', 'avgPx': '100'}
    poll(tmp_path, cycles, history=[other])
    assert with_entry_outcomes([HISTORY], tmp_path)[0]['entry_execution'][0]['status'] == 'submitted'
    poll(tmp_path, cycles, history=[target])
    shifted = {**HISTORY, 'time': '2026-11-29 21:45:06'}
    unrelated = {**HISTORY, 'policy_hash': 'different'}
    verified, *rest = with_entry_outcomes([HISTORY, shifted, unrelated], tmp_path)
    assert (verified['entry_execution'][0]['status'], verified['entry_execution'][0]['average_price']) == ('filled', '100')
    assert rest == [shifted, unrelated]
    save(tmp_path, outcome={'status': 'submitted', 'order_id': '102'})
    assert with_entry_outcomes([HISTORY], tmp_path)[0]['entry_execution'] == verified['entry_execution']
    monkeypatch.setattr('scripts.okx_runtime.current_environment', lambda: OKXEnvironment('live', 'live-key', '', ''))
    assert with_entry_outcomes([HISTORY], tmp_path) == [HISTORY]


def test_radar_uses_the_scoped_trace_for_unresolved_and_final_orders(tmp_path, monkeypatch):
    store = TraceStore(tmp_path / "trace.db")
    monkeypatch.setattr("astra_backend.trace_store.get_trace_store", lambda: store)
    monkeypatch.setattr("astra_backend.editions.active_venue", lambda: "okx")
    monkeypatch.setattr("scripts.okx_runtime.current_environment", lambda: DEMO)
    store.upsert_order_intent(
        client_order_id="c1", intent_id="i1", cycle_id="cycle", account_key=DEMO.identity,
        venue="okx", environment="demo", inst_id=INST, side="buy", order_type="limit",
        state="ambiguous", requested_sz=3,
    )
    cycles = save(tmp_path, outcome={"status": "submit_unverified", "client_order_id": "c1"})
    store.apply_order_execution("c1", state="unresolved")
    reconcile_entry_outcomes(tmp_path, cycles=cycles, env=DEMO, okx_rest=SimpleNamespace(), write_json=write_json)
    assert with_entry_outcomes([HISTORY], tmp_path)[0]["entry_execution"][0]["status"] == "order_unresolved"

    store.apply_order_execution("c1", state="canceled", venue_order_id="105", filled_sz=1.5, fill_px=102)
    reconcile_entry_outcomes(tmp_path, cycles=cycles, env=DEMO, okx_rest=SimpleNamespace(), write_json=write_json)
    row = with_entry_outcomes([HISTORY], tmp_path)[0]["entry_execution"][0]
    assert (row["status"], row["order_id"], row["filled_size"], row["average_price"]) == ("canceled", "105", "1.5", "102.0")
