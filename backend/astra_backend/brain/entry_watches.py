"""Evaluate cross-cycle entry conditions against confirmed 15-minute closes."""
from __future__ import annotations

import json
import math
from pathlib import Path

from scripts.factors.range_repricing import BAR_MS

ENTRY_ACTIONS = ("BUY_LONG", "SELL_SHORT")
ENTRY_SIDES = {"BUY_LONG": "long", "SELL_SHORT": "short"}
ENTRY_WATCHES_SCHEMA = {
    "type": "array",
    "maxItems": 2,
    "items": {
        "type": "object",
        "required": ["action", "trigger_price", "invalidation_price", "entry_limit", "ttl_bars"],
        "properties": {
            "action": {"type": "string", "enum": list(ENTRY_ACTIONS)},
            "trigger_price": {"type": "number"},
            "invalidation_price": {"type": "number"},
            "entry_limit": {"type": "number"},
            "ttl_bars": {"type": "integer", "enum": [1, 2, 3, 4]},
        },
    },
}

ENTRY_WATCH_PROMPT = (
    "\n\n【跨周期入场观察】在 decisions 中选 WAIT 时，可输出 entry_watches，"
    "多空各一条。字段 action、trigger_price、invalidation_price、entry_limit、ttl_bars。"
    "多头要求失效价 < 现价 < 确认价 <= 最高入场价，等新收盘15m >= 确认价；"
    "空头要求最低入场价 <= 确认价 < 现价 < 失效价，等新收盘15m <= 确认价。"
    "ttl_bars 取1至4，为允许检查的后续收盘次数。从下一轮起，已有观察只可按程序标记 ready 的方向申请入场；"
    "仍要重新给出入场、止损和目标。等待时省略该字段可保留观察，空数组明确撤销。"
    "确认过期或失效后须重新评估。近期止损同向重入须先用 WAIT 设立止损后的新观察，"
    "等新收盘确认，不能用止损前已经存在的观察重入。"
)


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if not isinstance(value, bool) and math.isfinite(number) and number > 0 else 0.0


def _normalize(raw, quote, now_ms):
    watches = {}
    for item in raw[:2]:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        trigger, invalidation, limit = (
            _positive(item.get(key)) for key in ("trigger_price", "invalidation_price", "entry_limit")
        )
        ttl = item.get("ttl_bars")
        if type(ttl) is not int or not 1 <= ttl <= 4:
            continue
        long_ok = action == "BUY_LONG" and 0 < invalidation < quote < trigger <= limit
        short_ok = action == "SELL_SHORT" and 0 < limit <= trigger < quote < invalidation
        if not (long_ok or short_ok):
            continue
        watches.setdefault(action, {
            "action": action, "trigger_price": trigger, "invalidation_price": invalidation,
            "entry_limit": limit, "created_ms": now_ms,
            "expires_ms": (now_ms // BAR_MS + ttl + 1) * BAR_MS,
        })
    return list(watches.values())


def watch_price_ok(watch, price):
    price = _positive(price)
    low, high = (_positive(watch.get(key)) for key in ("invalidation_price", "entry_limit"))
    if watch.get("action") == "BUY_LONG":
        return 0 < low < price <= high
    return watch.get("action") == "SELL_SHORT" and 0 < high <= price < low


def _status(watch, package, now_ms):
    if now_ms >= watch["expires_ms"]:
        return "expired"
    if package.get("data_quality") != "valid":
        return "data_unavailable"
    close = 0.0
    expected_ms = (watch["created_ms"] // BAR_MS + 1) * BAR_MS
    is_long = watch["action"] == "BUY_LONG"
    for open_ms, value in package.get("entry_watch_closes", ()):
        close_ms = open_ms + BAR_MS
        if close_ms < expected_ms or close_ms > now_ms:
            continue
        if close_ms != expected_ms or not _positive(value):
            return "data_unavailable"
        close = float(value)
        expected_ms += BAR_MS
        if (close <= watch["invalidation_price"] if is_long else close >= watch["invalidation_price"]):
            return "invalidated"
    if expected_ms <= now_ms:
        return "data_unavailable"
    if not close:
        return "waiting"
    reached = close >= watch["trigger_price"] if is_long else close <= watch["trigger_price"]
    if not reached:
        return "waiting"
    return "ready" if watch_price_ok(watch, close) and watch_price_ok(watch, package.get("price")) else "outside_entry_band"


def load_entry_watches(cache_file, scope, packages, *, now_ms, reentry_stops=None):
    try:
        cached = json.loads(Path(cache_file).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        import logging

        logging.getLogger(__name__).warning("load_entry_watches skipped unreadable cache %s: %s", cache_file, exc)
        return {}
    if not isinstance(cached, dict):
        return {}
    result = {}
    stops = reentry_stops or {}
    for package in packages:
        inst_id = package["instId"]
        entry_row = cached.get(inst_id)
        if not isinstance(entry_row, dict):
            continue
        state = entry_row.get("entry_watches")
        if not isinstance(state, dict) or state.get("scope") != scope:
            continue
        raw_plans = state.get("plans")
        if not isinstance(raw_plans, list):
            continue
        plans = [
            {**watch, "status": _status(watch, package, now_ms)}
            for watch in raw_plans
            if isinstance(watch, dict)
            and watch.get("action") in ENTRY_SIDES
            and (_positive(watch.get("created_ms")) or 0.0)
            > stops.get(f"{inst_id}_{ENTRY_SIDES[watch['action']]}", {}).get("stopped_ms", 0)
        ]
        if plans:
            result[inst_id] = plans
    return result


def reconcile_entry_watches(plan, prior, packages, *, active_inst_ids, now_ms, completed_ms, reentry_stops=None, reentry_corrupt=False):
    """Return cache rows to persist while applying conditions to the current plan."""
    try:
        from astra_backend.exchanges.base import canonical_base as _canonical_base
    except Exception:
        def _canonical_base(sym: str) -> str:
            return str(sym or "").upper().split("-")[0].split("_")[0].replace("USDT", "")

    stops = reentry_stops or {}
    decisions_map = plan.get("decisions") if isinstance(plan, dict) and isinstance(plan.get("decisions"), dict) else {}
    alias_by_base = {}
    for k, v in decisions_map.items():
        if isinstance(v, dict):
            b = _canonical_base(str(k))
            if b:
                alias_by_base.setdefault(b, v)

    states = {}
    for package in packages:
        inst_id = package["instId"]
        if inst_id in active_inst_ids:
            continue
        decision = decisions_map.get(inst_id)
        if not isinstance(decision, dict):
            decision = alias_by_base.get(_canonical_base(inst_id), {})
        stopped_at = {
            action: stops.get(f"{inst_id}_{side}", {}).get("stopped_ms", 0)
            for action, side in ENTRY_SIDES.items()
        }
        previous = [
            watch for watch in prior.get(inst_id, ())
            if watch["status"] not in ("expired", "invalidated")
            and watch["created_ms"] > stopped_at[watch["action"]]
        ]
        action = decision.get("action")
        proposal = decision.get("entry_watches")
        if reentry_corrupt and action in ENTRY_ACTIONS:
            decision.update(
                action="WAIT", original_action=action, gate_blocked=True,
                gate_reason="entry_watch_reentry_cooldown_corrupt",
                summary_reason="止损冷却文件损坏，按 fail-closed 暂停直接开仓",
            )
            action = "WAIT"
        same_dir_active = [watch for watch in previous if watch["action"] == action]
        if action in ENTRY_ACTIONS and (same_dir_active or stopped_at[action]):
            eligible = next((
                watch for watch in previous
                if watch["action"] == action and watch["status"] == "ready"
                and completed_ms < watch["expires_ms"]
                and watch_price_ok(watch, decision.get("entry_price") or decision.get("limit_price"))
            ), None)
            if eligible is None:
                reentry = bool(stopped_at[action])
                decision.update(
                    action="WAIT", original_action=action, gate_blocked=True,
                    gate_reason="entry_watch_reentry_needs_fresh_close" if reentry else "entry_watch_unconfirmed_or_outside_band",
                    summary_reason=("同向重入需要止损后新设观察并取得15m收盘确认" if reentry
                                    else "跨周期观察条件未确认、已过期或超出入场价格范围"),
                )
            else:
                valid_until_ms = min(eligible["expires_ms"], (now_ms // BAR_MS + 1) * BAR_MS)
                if completed_ms < valid_until_ms:
                    decision.update(
                        entry_watch_guard={
                            **eligible, "valid_until_ms": valid_until_ms,
                            "confirmed_ms": now_ms // BAR_MS * BAR_MS,
                        },
                        execution_style="post_only_maker",
                    )
                else:
                    decision.update(
                        action="WAIT", original_action=action, gate_blocked=True,
                        gate_reason="entry_watch_snapshot_expired",
                        summary_reason="模型响应期间已有更新的15m收盘，等待重新确认",
                    )
        elif action == "WAIT" and not decision.get("gate_blocked") and isinstance(proposal, list):
            if not proposal:
                previous = []
            elif package.get("data_quality") == "valid":
                proposed = _normalize(proposal, _positive(package.get("price")), completed_ms)
                # An identical re-proposal cannot move the deadline of an existing condition.
                by_action = {watch["action"]: watch for watch in previous}
                for watch in proposed:
                    by_action.setdefault(watch["action"], watch)
                previous = list(by_action.values())
        states[inst_id] = [watch for watch in previous if completed_ms < watch["expires_ms"]]
    return states
