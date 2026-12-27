"""Record entry decisions and reconcile their exchange execution status."""
from __future__ import annotations

import json
from pathlib import Path
import time
import logging
_logger = logging.getLogger(__name__)


FILENAME = 'entry_outcomes.json'
MAX_CYCLES = 100
TERMINAL = {'filled', 'canceled', 'rejected'}
ORDER_OUTCOME_STATES = {
    'live': 'pending', 'partially_filled': 'partially_filled', 'filled': 'filled',
    'canceled': 'canceled', 'mmp_canceled': 'canceled', 'rejected': 'rejected',
    'accepted': 'submitted', 'unresolved': 'order_unresolved', 'ambiguous': 'submit_unverified',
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
    trace_updates = []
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
        intent_id = str(model.get('decision_intent_id') or '').strip()
        if intent_id:
            status_val = str(outcome.get('status') or '')
            if status_val == 'blocked':
                trace_updates.append((
                    intent_id,
                    'blocked',
                    'execution',
                    str(outcome.get('reason_code') or '') or None,
                    str(outcome.get('reason') or '')[:300] or None,
                ))
            elif status_val in ('submitted', 'pending', 'partially_filled', 'filled'):
                trace_updates.append((intent_id, 'submitted', None, None, None))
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
    if trace_updates:
        try:
            from astra_backend.trace_store import get_trace_store
            _store = get_trace_store()
            for _intent_id, _st, _stage, _code, _detail in trace_updates:
                _store.update_decision_item_status(
                    _intent_id,
                    _st,
                    reject_stage=_stage,
                    reject_code=_code,
                    reject_detail=_detail,
                )
        except Exception as exc:
            _logger.warning("[entry outcomes] Failed to sync decision_items trace status: %s", type(exc).__name__)
    return cycles


def reconcile_entry_outcomes(data_dir, *, cycles, env, okx_rest, write_json):
    rows = [r for c in cycles if c.get('account') == env.identity
            for r in c.get('rows', []) if r['status'] not in TERMINAL]
    watching = {(r['instId'], str(r['order_id'])): r for r in rows if r.get('order_id')}
    unverified = {(r['instId'], r['client_order_id']): r for r in rows
                  if r.get('client_order_id') and not r.get('order_id')}
    if not watching and not unverified:
        return
    from astra_backend.editions import active_venue
    from astra_backend.trace_store import get_trace_store

    try:
        traces = get_trace_store().find_order_executions(
            account_key=env.identity, venue=active_venue(), environment=env.mode,
            order_ids={key[1] for key in watching}, client_order_ids={key[1] for key in unverified},
        )
    except Exception as exc:
        from astra_backend.logging_setup import get_stdout_logger
        get_stdout_logger(__name__).warning("[entry outcomes] Could not read order traces: %s", type(exc).__name__)
        traces = []
    updated = False
    for trace in traces:
        state = ORDER_OUTCOME_STATES.get(trace["state"])
        if not state:
            continue
        qty = trace["filled_sz"]
        requested = trace["requested_sz"]
        if state == "filled" and requested and qty < requested and trace["fill_px"] is None:
            # Older builds treated any partial acknowledgment as fully filled.
            continue
        matching = (
            watching.pop((trace["inst_id"], trace["venue_order_id"]), None),
            unverified.pop((trace["inst_id"], trace["client_order_id"]), None),
        )
        for entry in matching:
            if entry is None:
                continue
            entry.update(
                status=state, checked_at=trace["updated_ms"] // 1000,
                filled_size=str(qty),
                average_price=str(trace["fill_px"]) if trace["fill_px"] is not None else None,
                order_type=trace["order_type"],
            )
            if trace["venue_order_id"]:
                entry["order_id"] = trace["venue_order_id"]
            updated = True
    if not watching and not unverified:
        if updated:
            write_json(Path(data_dir) / FILENAME, cycles)
        return

    orders = {}
    orders_by_cid = {}
    complete = True
    for endpoint, params in (
        ('orders-pending', {'instType': 'SWAP'}),
        ('orders-history', {'instType': 'SWAP', 'limit': 100}),
    ):
        try:
            for row in okx_rest.request('GET', f'/api/v5/trade/{endpoint}', params, env=env, timeout=4):
                orders[(row.get('instId'), str(row.get('ordId')))] = row
                cid = str(row.get('clOrdId') or row.get('clientOrderId') or '').strip()
                if cid:
                    orders_by_cid[cid] = row
        except Exception:
            complete = False
            from astra_backend.logging_setup import get_stdout_logger
            get_stdout_logger(__name__).warning("[entry outcomes] Could not refresh OKX %s", endpoint)

    checked_at = int(time.time())
    for key, entry in watching.items():
        order = orders.get(key, {})
        state = ORDER_OUTCOME_STATES.get(order.get('state'))
        if state:
            entry.update(status=state, checked_at=checked_at,
                         filled_size=order.get('accFillSz'), average_price=order.get('avgPx'),
                         order_type=order.get('ordType') or entry.get('order_type'))
            updated = True
        elif complete and entry['status'] in {'pending', 'partially_filled'}:
            # Disappearance from pending alone does not establish a terminal state.
            entry['status'] = 'submitted'
            updated = True
    for cid, unv_entry in unverified.items():
        order = orders_by_cid.get(cid, {})
        state = ORDER_OUTCOME_STATES.get(order.get('state'))
        if state:
            unv_entry.update(status=state, checked_at=checked_at,
                             filled_size=order.get('accFillSz'), average_price=order.get('avgPx'),
                             order_type=order.get('ordType') or unv_entry.get('order_type'))
            if order.get('ordId'):
                unv_entry['order_id'] = str(order['ordId'])
            updated = True
    if updated:
        write_json(Path(data_dir) / FILENAME, cycles)


def resolve_position_entry_plan(inst_id, pos_side, position, *, account, intents, data_dir, cache_path, okx_rest):
    """Restore the submitted plan using account, fill time, size and average price."""
    from astra_backend.math_utils import safe_float

    opened = safe_float(position.get("cTime")) or safe_float(position.get("uTime"))
    if not account or opened <= 0:
        return {}
    side = "buy" if pos_side == "long" else "sell"
    action = "BUY_LONG" if side == "buy" else "SELL_SHORT"
    entry_px = safe_float(position.get("avgPx"))
    current_size = abs(safe_float(position.get("pos")))

    def same_fill(fill_px, fill_size):
        px = safe_float(fill_px)
        return (entry_px > 0 and px > 0 and abs(px - entry_px) <= entry_px * 1e-5
                and safe_float(fill_size) + 1e-9 >= current_size > 0)

    from astra_backend.strategy_workbench import ENTRY_STRATEGY_FIELDS

    plan_keys = ("dual_engine_setup", "trail_atr_mult", "atr_4h", *ENTRY_STRATEGY_FIELDS)

    for cycle in _read(Path(data_dir) / FILENAME):
        if cycle.get("account") != account:
            continue
        for row in cycle.get("rows", []):
            checked_ms = safe_float(row.get("checked_at")) * 1000
            if (row.get("instId") != inst_id or row.get("action") != action or row.get("status") != "filled"
                    or abs(checked_ms - opened) > 120_000
                    or not same_fill(row.get("average_price"), row.get("filled_size"))):
                continue
            if any(row.get(key) for key in ("confidence_tier", "strategy_version", "dual_engine_setup", "scenario_exit")):
                return row
            # Older outcome rows did not carry the strategy. The cache must refer to this fill's decision.
            try:
                cache = json.loads(Path(cache_path).read_text(encoding="utf-8"))
                cached = cache.get(inst_id, {})
                decision = cached.get("decision", {})
                if cached.get("time_str") == cycle.get("time") and decision.get("action") == action:
                    return {**row, **{k: decision.get(k) for k in plan_keys}}
            except (OSError, ValueError, AttributeError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            for record in _read(Path(data_dir) / "ai_brain_history.json"):
                if record.get("time") != cycle.get("time") or record.get("policy_hash") != cycle.get("policy_hash"):
                    continue
                for decision in record.get("top_opportunities", []):
                    if decision.get("instId") != inst_id or decision.get("action") != action:
                        continue
                    if decision.get("dual_engine_setup"):
                        return {**row, **{k: decision.get(k) for k in plan_keys}}
                    # Pre-fix history stored the deterministic engine reason but omitted its metadata.
                    tag, _, reason = str(decision.get("reason") or "").partition("] ")
                    if tag in {"[量化通过·AI放行", "[量化通过·AI减半仓"}:
                        if reason.startswith(("4H收盘突破60柱新高", "4H收盘跌破60柱新低")):
                            return {**row, "dual_engine_setup": "S4_DONCHIAN_BREAKOUT", "trail_atr_mult": 3.5}
                        if reason.startswith(("14D多头趋势(", "14D空头趋势(")):
                            return {**row, "dual_engine_setup": "S5_TREND_PULLBACK", "trail_atr_mult": 3.0}
                break
            return row

    for intent in reversed(intents):
        plan = intent.get("entry_plan") or {}
        if (intent.get("instId") != inst_id or intent.get("side") != side or plan.get("account") != account
                or not plan.get("order_id") or not -21_600_000 <= safe_float(intent.get("ts")) - opened <= 30_000):
            continue
        try:
            orders = okx_rest.orders_history(inst_id=inst_id, limit=20)
        except Exception:
            return {}
        for row in orders:
            if (str(row.get("ordId")) == plan["order_id"]
                    and abs(safe_float(row.get("uTime")) - opened) <= 120_000
                    and same_fill(row.get("avgPx"), row.get("accFillSz"))):
                return plan
        return {}
    return {}


def _normalize_legacy_top_opportunities(cycle):
    """Infer decision_source='omitted' on legacy history records lacking the explicit field."""
    if not isinstance(cycle, dict):
        return cycle
    opps = cycle.get("top_opportunities")
    if not isinstance(opps, list) or not opps:
        return cycle
    changed = False
    normalized = []
    for item in opps:
        if (
            isinstance(item, dict)
            and not item.get("decision_source")
            and str(item.get("action") or "").upper() == "WAIT"
            and not item.get("gate_blocked")
            and "全市场矩阵综合评估中" in str(item.get("reason") or "")
        ):
            try:
                conf = float(item.get("confidence") or 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            if conf <= 0.0:
                normalized.append({**item, "decision_source": "omitted"})
                changed = True
                continue
        normalized.append(item)
    return {**cycle, "top_opportunities": normalized} if changed else cycle


def with_entry_outcomes(history, data_dir):
    if not isinstance(history, list) or not history:
        return history
    base_history = [_normalize_legacy_top_opportunities(cycle) for cycle in history]
    records = _read(Path(data_dir) / FILENAME)
    if not records:
        return base_history
    from scripts.okx_runtime import current_environment
    try:
        account = current_environment().identity
    except ValueError:
        return base_history
    cycles = {(c.get('time'), c.get('policy_hash')): c.get('rows', [])
              for c in records if c.get('account') == account}
    result = []
    for cycle in base_history:
        rows = cycles.get((cycle.get('time'), cycle.get('policy_hash'))) if isinstance(cycle, dict) else None
        if rows:
            public_rows = [dict(row) for row in rows]
            for row in public_rows:
                for key in ("account", "client_order_id", "entry_watch_guard"):
                    row.pop(key, None)
                cancel_reason = row.pop('cancel_reason', None)
                if row['status'] == 'canceled' and cancel_reason:
                    row['reason'] = cancel_reason
            cycle = {**cycle, 'entry_execution': public_rows}
        result.append(cycle)
    return result
