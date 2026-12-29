"""Cycle lock/slot orchestration, pause/cadence throttling, state refresh, and Stage 5 helpers."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Tuple

from astra_backend.config import load_trading_env
from astra_backend.file_locks import NonBlockingFileLock
from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def resolve_trader_facade() -> Any:
    """Resolve the active ai_factor_trader facade even when executed directly as ``__main__``."""
    for name in ("scripts.ai_factor_trader", "ai_factor_trader"):
        mod = sys.modules.get(name)
        if mod is not None:
            return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and hasattr(main_mod, "DATA_DIR") and hasattr(main_mod, "TRADER_LOCK_FILE"):
        return main_mod
    return None


def _facade() -> Any:
    return resolve_trader_facade()


def slot_guard_should_skip(now_slot: int, *, slot_file: str, write_json: Callable[[Any, Any], None]) -> bool:
    """同槽重复触发守卫：原子记录并在同 15m 槽短时重复时返回 True。"""
    if os.path.exists(slot_file):
        try:
            with open(slot_file, "r", encoding="utf-8") as f:
                slot_state = json.load(f)
            same_slot = int(slot_state.get("slot", -1)) == now_slot
            recently_started = int(time.time()) - int(slot_state.get("started_at", 0) or 0) < 120
            if same_slot and recently_started:
                _out_log.info("[Trader] Skip: duplicate trigger detected in this 15-minute slot")
                return True
        except Exception as slot_exc:
            _out_log.warning(
                "[Trader] warn 同槽去重状态不可读（%r）——本轮**无法判定**是否同槽重复触发，仍按正常流程执行（请检查 %s）",
                slot_exc,
                os.path.basename(slot_file),
            )
    write_json(slot_file, {"slot": now_slot, "started_at": int(time.time()), "pid": os.getpid()})
    return False


def resolve_exec_lock_file(
    *,
    exec_lock_file: str,
    default_exec_lock_file: str,
    trader_lock_file: str,
    default_trader_lock_file: str,
    data_dir: str,
) -> str:
    """Resolve the short-lived execution critical-section lock path (respecting test patches)."""
    if exec_lock_file != default_exec_lock_file:
        return exec_lock_file
    if trader_lock_file != default_trader_lock_file:
        return os.path.join(os.path.dirname(os.path.abspath(trader_lock_file)), ".ai_trade_exec.lock")
    return os.path.join(data_dir, ".ai_trade_exec.lock")


_EXEC_LOCK_LOCAL = threading.local()


@contextmanager
def execution_lock(lock_path: str, timeout_s: float = 20.0):
    """Acquire the short-lived execution lock (reentrant per thread) so watchdog runs freely during LLM waits."""
    norm_path = os.path.abspath(lock_path)
    held: dict[str, int] = getattr(_EXEC_LOCK_LOCAL, "held", None)
    if held is None:
        held = {}
        _EXEC_LOCK_LOCAL.held = held
    if held.get(norm_path, 0) > 0:
        held[norm_path] += 1
        try:
            yield True
        finally:
            held[norm_path] -= 1
            if held[norm_path] <= 0:
                held.pop(norm_path, None)
        return

    os.makedirs(os.path.dirname(norm_path), exist_ok=True)
    guard = NonBlockingFileLock(norm_path, mode=0o644)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    acquired = guard.try_acquire()
    while not acquired and time.monotonic() < deadline:
        time.sleep(0.2)
        acquired = guard.try_acquire()
    if acquired:
        held[norm_path] = 1
        try:
            guard.write_text(str(os.getpid()))
        except OSError as exc:
            _logger.debug("Skipped writing pid into exec lock %s: %s", norm_path, exc)
    else:
        _out_log.warning("[Trader] warn 执行锁等待超时，按 fail-closed 跳过并发写操作（请检查 protection_watchdog 是否卡滞）")
    try:
        yield acquired
    finally:
        if acquired:
            held.pop(norm_path, None)
            guard.release()


def run_single_trader_cycle(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Execute `func` under the cycle file lock, 15m slot guard, and frozen OKX environment."""
    mod = _facade()
    if mod is None:
        raise RuntimeError("ai_factor_trader facade module could not be resolved from sys.modules")
    data_dir = str(mod.DATA_DIR)
    lock_file = str(mod.TRADER_LOCK_FILE)
    slot_file = str(mod.TRADER_SLOT_FILE)
    write_json = mod._atomic_write_json
    slot_skip = mod._slot_guard_should_skip
    freeze_fn = mod.freeze_okx_environment
    unfreeze_fn = mod.unfreeze_okx_environment

    os.makedirs(data_dir, exist_ok=True)
    lock_guard = NonBlockingFileLock(lock_file, mode=0o644)
    if not lock_guard.try_acquire():
        _out_log.info("[Trader] Skip: another portfolio cycle is still running")
        return None
    try:
        now_slot = int(time.time()) // 900
        if load_trading_env()["session_force"]:
            write_json(slot_file, {"slot": now_slot, "started_at": int(time.time()), "pid": os.getpid()})
        elif slot_skip(now_slot):
            return None
        lock_guard.write_text(str(os.getpid()))
        cycle_environment = freeze_fn()
        _out_log.info(
            "[Trader] OKX environment frozen for cycle: %s / %s",
            cycle_environment.mode.upper(),
            cycle_environment.identity,
        )
        return func(*args, **kwargs)
    finally:
        unfreeze_fn()
        lock_guard.release()


def evaluate_pause_and_cadence_throttle(
    *,
    session_restricted: bool,
    restriction_label: str,
    strategy: Any,
    throttle_fn: Callable[..., Tuple[bool, str]],
) -> Tuple[Dict[str, Any], bool, bool, str, bool]:
    """Evaluate `ASTRA_TRADING_PAUSED` and cadence throttle flags for the cycle."""
    t_env = load_trading_env()
    is_event_wakeup = bool(t_env["event_wakeup_reason"])
    trading_paused = bool(t_env["trading_paused"]) and (not t_env["session_force"] or is_event_wakeup)
    if trading_paused:
        _out_log.info("[TRADING_PAUSED] ASTRA_TRADING_PAUSED=1 -> manage_only（已有持仓止损止盈照常维护，暂停新开仓）")
        session_restricted = True
        restriction_label = "开仓总闸暂停"
    cadence_throttled = False
    if not session_restricted:
        from scripts.risk_constants import trading_parameter
        from scripts.trader.confidence_sizing import confidence_tier_plan

        cadence = (
            int(trading_parameter("ASTRA_AI_DECISION_INTERVAL_MINUTES"))
            if confidence_tier_plan()
            else (strategy["cadence_minutes"] if strategy else None)
        )
        cadence_skip, cadence_msg = throttle_fn(**({"cadence_minutes": cadence} if cadence is not None else {}))
        if cadence_skip:
            _out_log.info("%s", cadence_msg)
            session_restricted = True
            restriction_label = "决策周期节流"
            cadence_throttled = True
    return t_env, trading_paused, session_restricted, restriction_label, cadence_throttled


def apply_refreshed_account_state(
    refreshed: Dict[str, Any],
    *,
    all_positions: Any,
    real_pos_dict: Any,
    active_pos_count: Any,
    long_count: Any,
    short_count: Any,
    usdt_available: Any,
    pending_inst_ids: Any,
    reserved_slot_count: Any,
    reserved_long_count: Any,
    reserved_short_count: Any,
    pending_order_sides_out: Dict[str, str] | None = None,
) -> tuple[Any, Any, Any, Any, Any, Any, Any, Any, Any, Any]:
    """Unpack refreshed balances/positions/pending counts when `refresh_cycle_account_state` succeeds."""
    if not refreshed.get("ok"):
        return (
            all_positions, real_pos_dict, active_pos_count, long_count, short_count,
            usdt_available, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count,
        )
    all_positions = refreshed["all_positions"]
    real_pos_dict = refreshed["real_pos_dict"]
    active_pos_count = refreshed["active_pos_count"]
    long_count = refreshed["long_count"]
    short_count = refreshed["short_count"]
    usdt_available = refreshed["usdt_available"]
    if "pending_inst_ids" in refreshed:
        pending_inst_ids = refreshed["pending_inst_ids"]
        reserved_slot_count = refreshed["reserved_slot_count"]
        reserved_long_count = refreshed["reserved_long_count"]
        reserved_short_count = refreshed["reserved_short_count"]
        if isinstance(pending_order_sides_out, dict) and isinstance(refreshed.get("pending_order_sides"), dict):
            pending_order_sides_out.clear()
            pending_order_sides_out.update(refreshed["pending_order_sides"])
    return (
        all_positions, real_pos_dict, active_pos_count, long_count, short_count,
        usdt_available, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count,
    )


def cancel_pending_limits_stage(
    *,
    entries_blocked: bool,
    pending_inst_ids: Any,
    all_factors: Any,
    executed_actions: List[str],
    reserved_slot_count: int,
    reserved_long_count: int,
    reserved_short_count: int,
    okx_rest: Any,
    account: str,
    load_intents_fn: Callable[[], List[Dict[str, Any]]],
    cancel_fn: Callable[..., List[Dict[str, Any]]],
    order_pos_side_fn: Callable[[str], str],
) -> Tuple[List[Dict[str, Any]], Any, int, int, int]:
    """Cancel expired/drifted pending limit orders and update reserved slot counts."""
    cancelled_limits: List[Dict[str, Any]] = []
    from astra_backend.direction_review.guard import direction_pause_enabled, paused_pairs_for_cleanup

    dir_pause_on = direction_pause_enabled()
    paused_pairs: set = set()
    if dir_pause_on and pending_inst_ids:
        _venue_name = ""
        _env_mode = ""
        try:
            from astra_backend.editions import active_venue as _dr_venue
            from scripts.okx_runtime import current_environment as _dr_env

            _venue_name = str(_dr_venue() or "")
            _env_mode = str(getattr(_dr_env(), "mode", "") or "")
        except Exception as _scope_exc:
            _logger.debug("Direction pause cleanup scope fallback: %s", _scope_exc)
        paused_pairs, store_ok = paused_pairs_for_cleanup(
            venue=_venue_name, account_key=account, environment=_env_mode,
        )
        if not store_ok:
            _out_log.warning("[方向复核] 方向暂停状态不可读，跳过方向撤单并保留预留")
            paused_pairs = set()

    has_factors = any(isinstance(x, dict) for x in (all_factors or []))
    if not pending_inst_ids or (entries_blocked and not paused_pairs) or (not entries_blocked and not has_factors and not paused_pairs):
        return cancelled_limits, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count

    try:
        open_intents = load_intents_fn()
    except Exception as exc:
        _out_log.warning("[限价单生命周期] 读取箱体入场意图失败: %s", exc)
        return cancelled_limits, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count

    cancel_kwargs: Dict[str, Any] = {
        "all_factors": all_factors,
        "okx_rest": okx_rest,
        "executed_actions": executed_actions,
        "open_intents": open_intents,
        "account": account,
    }
    if paused_pairs:
        cancel_kwargs["direction_paused_pairs"] = paused_pairs
        cancel_kwargs["direction_pause_only"] = bool(entries_blocked)
    cancelled_limits = cancel_fn(**cancel_kwargs)
    if cancelled_limits:
        held_insts = {
            str(f.get("instId") or "")
            for f in (all_factors or [])
            if isinstance(f, dict) and f.get("instId") and f.get("position")
        }
        held_longs = set()
        held_shorts = set()
        for f in (all_factors or []):
            if not isinstance(f, dict) or not f.get("instId") or not isinstance(f.get("position"), dict):
                continue
            p_obj = f["position"]
            p_side_raw = str(p_obj.get("side") or "").lower()
            if p_side_raw in ("long", "short"):
                p_dir = p_side_raw
            else:
                try:
                    p_dir = "short" if float(p_obj.get("pos") or 0.0) < 0 else "long"
                except (TypeError, ValueError):
                    p_dir = "long"
            if p_dir == "long":
                held_longs.add(str(f["instId"]))
            else:
                held_shorts.add(str(f["instId"]))
        try:
            fresh_pending = [
                o for o in (okx_rest.pending_orders() or [])
                if isinstance(o, dict) and o.get("instId")
                and str(o.get("reduceOnly", "false")).lower() not in {"true", "1", "yes"}
            ]
            still_pending = {str(o.get("instId") or "") for o in fresh_pending}
            pending_inst_ids = {iid for iid in pending_inst_ids if iid in still_pending}
            # Recompute from set union so canceling a scale-in order on an already-held symbol never under-counts slots.
            reserved_slot_count = len(held_insts | pending_inst_ids)
            pend_long = sum(1 for o in fresh_pending if order_pos_side_fn(o.get("side", "")) == "long" and str(o.get("instId") or "") not in held_longs)
            pend_short = sum(1 for o in fresh_pending if order_pos_side_fn(o.get("side", "")) == "short" and str(o.get("instId") or "") not in held_shorts)
            reserved_long_count = len(held_longs) + pend_long
            reserved_short_count = len(held_shorts) + pend_short
        except Exception as exc:
            _logger.warning("[限价单生命周期] 刷新挂单列表失败: %s", exc)
            for order_row in cancelled_limits:
                iid_c = str(order_row.get("instId") or "")
                if iid_c not in held_insts:
                    reserved_slot_count = max(len(held_insts), reserved_slot_count - 1)
                if order_pos_side_fn(order_row.get("side", "")) == "long":
                    reserved_long_count = max(len(held_longs), reserved_long_count - 1)
                else:
                    reserved_short_count = max(len(held_shorts), reserved_short_count - 1)
    return cancelled_limits, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count


def run_stage5_reversal_step(
    *,
    data_dir: str,
    real_pos_dict: Dict[str, Any],
    pending_inst_ids: Any,
    pending_order_sides: Dict[str, str] | None = None,
    brain_cache: Any,
    all_factors: list[dict[str, Any]],
    all_positions: list[dict[str, Any]],
    usdt_available: float,
    strategy: Any,
    executed_actions: List[str],
) -> Any:
    """Run fail-soft Stage 5 post-close reversal re-evaluation and merge into `brain_cache`."""
    try:
        from scripts.brain.stage5_reeval import load_fresh_reversal_watches, run_stage5_reversal_reeval

        watch_file = os.path.join(data_dir, "reversal_watch.json")
        fresh_watches = load_fresh_reversal_watches(
            watch_file, real_pos_dict=real_pos_dict, pending_inst_ids=pending_inst_ids,
        )
        if fresh_watches and isinstance(brain_cache, dict):
            conditional_insts = {
                iid for iid, row in brain_cache.items()
                if isinstance(row, dict) and (
                    row.get("entry_watches")
                    or (row.get("decision") or {}).get("entry_watch_guard")
                    or str((row.get("decision") or {}).get("gate_reason") or "").startswith("entry_watch_")
                )
            }
            fresh_watches = [watch for watch in fresh_watches if watch["instId"] not in conditional_insts]
        if fresh_watches:
            s5_cycle_id = ""
            if isinstance(brain_cache, dict):
                for row in brain_cache.values():
                    if isinstance(row, dict) and isinstance(row.get("decision"), dict):
                        s5_cycle_id = str(row["decision"].get("cycle_id") or "")
                        if s5_cycle_id:
                            break
            s5_updates = run_stage5_reversal_reeval(
                watched_items=fresh_watches,
                all_factors=all_factors,
                active_positions=all_positions,
                pending_orders=[
                    {"instId": iid, "side": (pending_order_sides or {}).get(iid)}
                    for iid in (pending_inst_ids or ())
                ],
                usdt_available=usdt_available,
                strategy=strategy,
                cycle_id=s5_cycle_id,
                watch_path=watch_file,
            )
            if s5_updates:
                brain_cache = dict(brain_cache or {})
                brain_cache.update(s5_updates)
                s5_summary = ", ".join(f"{k}:{v['decision']['action']}" for k, v in s5_updates.items())
                executed_actions.append(f"[Stage5重评] 平仓确认空仓后重评候选: {s5_summary}")
    except Exception as s5_exc:
        _out_log.warning("[Stage 5 Re-eval] warn: %s", s5_exc)
    return brain_cache


def run_event_wakeup_gate(
    *,
    cadence_throttled: bool,
    session_restricted: bool,
    trading_paused: bool,
    session: Dict[str, Any],
    all_factors: Any,
    all_positions: Any,
    trackers: Any,
    strategy: Any,
    executed_actions: List[str],
    evaluate_wakeup_fn: Callable[..., Tuple[bool, list]],
) -> Tuple[bool, str]:
    """Evaluate intraday deterministic wakeup triggers when cadence throttling restricted the brain."""
    if cadence_throttled and session_restricted and not trading_paused and session.get("mode") == "full":
        wake_ok, wake_triggers = evaluate_wakeup_fn(all_factors, all_positions, trackers, strategy=strategy)
        if wake_ok:
            trig_summary = "; ".join(
                f"{t.get('instId', '?')}:{t.get('type', '?')}({t.get('detail', '')})"
                for t in wake_triggers[:3]
            )
            _out_log.info("[事件唤醒] ⚡ 命中盘中事件触发器 (%s) -> 突破节流立即唤醒 AI 主脑", trig_summary)
            executed_actions.append(f"[事件唤醒] {trig_summary}")
            return False, "事件唤醒"
    return session_restricted, ""


def refresh_locked_account_state(
    *,
    lock_factory: Callable[[], Any],
    okx_rest: Any,
    query_positions: Callable[..., Any],
    all_factors: Any,
    refresh_fn: Callable[..., Any],
    all_positions: Any,
    real_pos_dict: Dict[str, Any],
    active_pos_count: int,
    long_count: int,
    short_count: int,
    usdt_available: float,
    pending_inst_ids: Any,
    reserved_slot_count: int,
    reserved_long_count: int,
    reserved_short_count: int,
    pending_order_sides_out: Dict[str, str] | None = None,
) -> tuple:
    """Refresh balance, positions, and pending orders under the short execution lock."""
    with lock_factory():
        refreshed = refresh_fn(
            query_balance=okx_rest.balances,
            query_positions=query_positions,
            pending_orders_fn=okx_rest.pending_orders,
            all_factors=all_factors,
        )
    return apply_refreshed_account_state(
        refreshed,
        all_positions=all_positions,
        real_pos_dict=real_pos_dict,
        active_pos_count=active_pos_count,
        long_count=long_count,
        short_count=short_count,
        usdt_available=usdt_available,
        pending_inst_ids=pending_inst_ids,
        reserved_slot_count=reserved_slot_count,
        reserved_long_count=reserved_long_count,
        reserved_short_count=reserved_short_count,
        pending_order_sides_out=pending_order_sides_out,
    )


def maybe_cleanup_flat_protection(
    *,
    editions_map: Dict[str, Any],
    active_venue_name: str,
    entries_blocked: bool,
    all_positions: Any,
    pending_inst_ids: Any,
    okx_rest: Any,
) -> None:
    """Clean up orphaned protective orders on editions that do not attach TP/SL to entry orders."""
    venue_spec = editions_map.get(active_venue_name)
    if venue_spec is not None and not venue_spec.supports_attached_tp_sl and not entries_blocked:
        from scripts.trader.cloud_protection import cleanup_flat_protection_orders

        cleanup_flat_protection_orders(all_positions, pending_inst_ids, okx_rest=okx_rest)


def reconcile_outcomes_safe(
    *,
    reconcile_fn: Callable[..., Any],
    data_dir: str,
    cycles: Any,
    env: Any,
    okx_rest: Any,
    write_json: Callable[[Any, Any], None],
) -> None:
    """Fail-soft wrapper around post-cycle entry outcome reconciliation."""
    try:
        reconcile_fn(data_dir, cycles=cycles, env=env, okx_rest=okx_rest, write_json=write_json)
    except Exception as exc:
        _out_log.warning("[entry outcomes] Could not reconcile orders: %s", type(exc).__name__)


def run_execute_portfolio(
    *,
    trading_session_state_fn: Callable[[], Dict[str, Any]],
    session_summary_fn: Callable[[Dict[str, Any]], str],
    current_environment_fn: Callable[[], Any],
    body_fn: Callable[..., Any],
) -> Any:
    """Resolve session state and strategy risk scope before invoking ``body_fn``."""
    from contextlib import ExitStack
    from astra_backend.strategy_workbench import applied_strategy_risk, online_strategy
    from astra_gateway.decision_outcome import emit_decision_outcome

    session = trading_session_state_fn()
    _out_log.info("%s", session_summary_fn(session))
    session_restricted = session["mode"] == "manage_only"
    restriction_label = "非交易时段"
    strategy = None
    try:
        from astra_backend.strategy_workbench_risk import resolved_suite_version

        identity = current_environment_fn().identity
        strategy = online_strategy(identity)
        if strategy and strategy.get("suite"):
            strategy = resolved_suite_version(strategy, identity)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        session_restricted = True
        restriction_label = "策略配置读取失败"
        _out_log.warning("[Strategy] %s: %s", restriction_label, exc)
    with ExitStack() as strategy_risk_stack:
        try:
            applied_risk = strategy_risk_stack.enter_context(
                applied_strategy_risk(current_environment_fn().identity, strategy)
            )
            if applied_risk:
                _out_log.info("[Strategy] 已注入策略/账户级风控覆盖 (%s 项): %s", len(applied_risk), ", ".join(sorted(applied_risk)))
        except Exception as risk_ov_exc:
            if strategy and strategy.get("suite"):
                session_restricted = True
                restriction_label = "套件风控加载失败"
            _out_log.warning("[Strategy] warn 策略风控覆盖加载失败（沿用基础风控）: %s", risk_ov_exc)
        return body_fn(
            _session=session,
            session_restricted=session_restricted,
            restriction_label=restriction_label,
            strategy=strategy,
            emit_decision_outcome=emit_decision_outcome,
        )


def collect_phase2_alerts_and_maybe_refresh(
    *,
    trackers: Any,
    entries_blocked: bool,
    t_env: Dict[str, Any],
    executed_actions: List[str],
    active_pos_count: int,
    UnreadableTrackers_cls: type,
    lock_factory: Callable[[], Any],
    okx_rest: Any,
    query_positions: Callable[..., Any],
    all_factors: Any,
    refresh_fn: Callable[..., Any],
    all_positions: Any,
    real_pos_dict: Dict[str, Any],
    long_count: int,
    short_count: int,
    usdt_available: float,
    pending_inst_ids: Any,
    reserved_slot_count: int,
    reserved_long_count: int,
    reserved_short_count: int,
    pending_order_sides_out: Dict[str, str] | None = None,
) -> tuple:
    """Process unreadable-tracker / sentinel alerts and refresh account state if needed."""
    if isinstance(trackers, UnreadableTrackers_cls):
        entries_blocked = True
        unreadable_msg = "[告警] position_trackers.json 不可读（权限或损坏），本周期已 fail-closed 禁止新开仓并暂停追踪器覆盖"
        _out_log.warning("[Trader] %s", unreadable_msg)
        executed_actions.append(unreadable_msg)
    sentinel_wake_reason = str(t_env["event_wakeup_reason"])
    if sentinel_wake_reason:
        executed_actions.append(f"[事件哨兵唤醒] {sentinel_wake_reason}")
    if executed_actions or len(trackers) != active_pos_count:
        state_tuple = refresh_locked_account_state(
            lock_factory=lock_factory,
            okx_rest=okx_rest,
            query_positions=query_positions,
            all_factors=all_factors,
            refresh_fn=refresh_fn,
            all_positions=all_positions,
            real_pos_dict=real_pos_dict,
            active_pos_count=active_pos_count,
            long_count=long_count,
            short_count=short_count,
            usdt_available=usdt_available,
            pending_inst_ids=pending_inst_ids,
            reserved_slot_count=reserved_slot_count,
            reserved_long_count=reserved_long_count,
            reserved_short_count=reserved_short_count,
            pending_order_sides_out=pending_order_sides_out,
        )
        return (entries_blocked, *state_tuple)
    return (
        entries_blocked, all_positions, real_pos_dict, active_pos_count, long_count, short_count,
        usdt_available, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count,
    )
