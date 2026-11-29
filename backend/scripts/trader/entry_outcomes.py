"""Record entry decisions and reconcile their orders using OKX order IDs."""
from __future__ import annotations

import json
from pathlib import Path
import time


FILENAME = 'entry_outcomes.json'
MAX_CYCLES = 100
TERMINAL = {'filled', 'canceled'}
OKX_STATES = {
    'live': 'pending', 'partially_filled': 'partially_filled', 'filled': 'filled',
    'canceled': 'canceled', 'mmp_canceled': 'canceled',
}


def _read(path):
    try:
        value = path.read_text(encoding='utf-8')
        data = json.loads(value)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def record_entry_outcomes(data_dir, *, decisions, outcomes, cancellations, env, write_json):
    path = Path(data_dir) / FILENAME
    cycles = _read(path)
    by_cycle = {}
    for inst_id, decision in decisions.items():
        model = decision.get('decision', {})
        action = model.get('action')
        if action not in {'BUY_LONG', 'SELL_SHORT'} and not model.get('gate_blocked'):
            continue
        decision_time = decision.get('time_str')
        policy_hash = decision.get('policy_hash')
        if not decision_time or not policy_hash:
            continue
        outcome = outcomes.get(inst_id, {'status': 'unknown'})
        if model.get('gate_blocked') and action not in {'BUY_LONG', 'SELL_SHORT'}:
            outcome = {'status': 'model_blocked', 'reason': model.get('gate_reason')}
        by_cycle.setdefault((decision_time, policy_hash), []).append({
            **outcome, 'instId': inst_id, 'inst': decision.get('name') or inst_id,
            'action': action, 'confidence': model.get('confidence'),
        })
    for (decision_time, policy_hash), rows in by_cycle.items():
        key = (env.identity, decision_time, policy_hash)
        for index, cycle in enumerate(cycles):
            if (cycle.get('account'), cycle.get('time'), cycle.get('policy_hash')) == key:
                previous = {row['instId']: row for row in cycles.pop(index)['rows']}
                for row in rows:
                    old = previous.get(row['instId'], {})
                    if old.get('order_id') and row.get('order_id') in {None, old['order_id']}:
                        row.update(old)
                    previous[row['instId']] = row
                rows = list(previous.values())
                break
        cycles.insert(0, {'account': env.identity, 'time': decision_time, 'policy_hash': policy_hash,
                          'rows': rows})
    if not cycles:
        return []

    cancel_reasons = {(order['instId'], order['ordId']): order['reason'] for order in cancellations}
    for cycle in cycles:
        if cycle.get('account') == env.identity:
            for row in cycle.get('rows', []):
                if (reason := cancel_reasons.get((row['instId'], row.get('order_id')))):
                    row['cancel_reason'] = reason
    cycles = cycles[:MAX_CYCLES]
    if by_cycle or cancel_reasons:
        # Persist the exchange acknowledgement before any reconciliation request.
        write_json(path, cycles)
    return cycles


def reconcile_entry_outcomes(data_dir, *, cycles, env, okx_rest, write_json):
    watching = {(r['instId'], r['order_id']): r for c in cycles if c.get('account') == env.identity
                for r in c.get('rows', []) if r.get('order_id') and r['status'] not in TERMINAL}
    if not watching:
        return
    orders = {}
    complete = True
    for endpoint, params in (
        ('orders-pending', {'instType': 'SWAP'}),
        ('orders-history', {'instType': 'SWAP', 'limit': 100}),
    ):
        try:
            for row in okx_rest.request('GET', f'/api/v5/trade/{endpoint}', params, env=env, timeout=4):
                orders[(row.get('instId'), str(row.get('ordId')))] = row
        except Exception:
            complete = False
            print(f'[entry outcomes] Could not refresh OKX {endpoint}')

    updated = False
    checked_at = int(time.time())
    for key, entry in watching.items():
        order = orders.get(key, {})
        state = OKX_STATES.get(order.get('state'))
        if state:
            entry.update(status=state, checked_at=checked_at,
                         filled_size=order.get('accFillSz'), average_price=order.get('avgPx'),
                         order_type=order.get('ordType') or entry.get('order_type'))
            updated = True
        elif complete and entry['status'] in {'pending', 'partially_filled'}:
            # Disappearance from pending alone does not establish a terminal state.
            entry['status'] = 'submitted'
            updated = True
    if updated:
        write_json(Path(data_dir) / FILENAME, cycles)


def with_entry_outcomes(history, data_dir):
    if not isinstance(history, list) or not history:
        return history
    records = _read(Path(data_dir) / FILENAME)
    if not records:
        return history
    from scripts.okx_runtime import current_environment
    try:
        account = current_environment().identity
    except ValueError:
        return history
    cycles = {(c.get('time'), c.get('policy_hash')): c.get('rows', [])
              for c in records if c.get('account') == account}
    result = []
    for cycle in history:
        rows = cycles.get((cycle.get('time'), cycle.get('policy_hash'))) if isinstance(cycle, dict) else None
        if rows:
            public_rows = [dict(row) for row in rows]
            for row in public_rows:
                cancel_reason = row.pop('cancel_reason', None)
                if row['status'] == 'canceled' and cancel_reason:
                    row['reason'] = cancel_reason
            cycle = {**cycle, 'entry_execution': public_rows}
        result.append(cycle)
    return result
