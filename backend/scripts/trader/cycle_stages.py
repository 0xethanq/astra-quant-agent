"""`execute_portfolio` 的周期阶段函数。

封装预检对账、持仓核验与预留对账、并行因子扫描与退出追踪、风控闸门与主脑批量扫描，
以及状态持久化与台账同步；所有外部依赖通过 kw-only 参数注入（OKX 单所执行口径）。
"""
from __future__ import annotations

import logging

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.time_utils import EPOCH_MS_THRESHOLD
from scripts.trader.cycle_helpers import (
    build_refreshed_pos_dict as _build_refreshed_pos_dict,
    infer_order_pos_side as _infer_order_pos_side,
    is_reduce_only_order as _is_reduce_only_order,
)

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def fetch_universe_and_manage_positions(*,
        all_positions,
        real_pos_dict,
        timestamp_full,
        usdt_available,
        TARGET_INSTRUMENTS,
        ThreadPoolExecutor,
        build_close_evidence,
        append_close_evidence,
        fetch_single_instrument_data,
        load_trackers,
        manage_position_tp_and_trailing,
        prune_trackers,
        save_trackers):
    with ThreadPoolExecutor(max_workers=max(1, len(TARGET_INSTRUMENTS))) as executor:
        all_factors = list(executor.map(lambda item: fetch_single_instrument_data(item, all_positions, usdt_available), TARGET_INSTRUMENTS))

    # 3. Process Positions & Dynamic Trailing Exits
    executed_actions = []
    trackers = load_trackers()
    _trackers_snapshot = {k: dict(v) for k, v in trackers.items() if isinstance(v, dict)} if isinstance(trackers, dict) else {}
    stale_tracker_count = prune_trackers(trackers, real_pos_dict)
    if stale_tracker_count:
        # 为在两轮巡检之间由交易所云端 OCO（移动止损/止盈）平仓的持仓补记平仓证据，
        # 若判定为云端止损出局（现价位于入场价亏损侧），补记止损冷却以防反手打脸。
        _px_by_inst = {
            str(item.get("instId") or ""): float(item.get("price") or 0.0)
            for item in (all_factors or [])
            if isinstance(item, dict) and item.get("instId")
        }
        for k, tr in _trackers_snapshot.items():
            if k not in trackers:
                _tr_inst = str(tr.get("instId") or k.rsplit("_", 1)[0])
                _tr_side = str(tr.get("side") or (k.rsplit("_", 1)[1] if "_" in k else "")).lower()
                _matched_hist = None
                if _tr_inst:
                    try:
                        from scripts.trader.cycle_orchestrator import resolve_trader_facade
                        _aft_mod = resolve_trader_facade()
                        _okx = getattr(_aft_mod, "okx_rest", None) if _aft_mod is not None else None
                        _hist_fn = getattr(_okx, "positions_history", None) if _okx is not None else None
                        if callable(_hist_fn):
                            _hist_rows = _hist_fn(inst_id=_tr_inst, limit=5) or []
                            for _hr in _hist_rows:
                                if not isinstance(_hr, dict):
                                    continue
                                _hr_side = str(_hr.get("posSide") or _hr.get("direction") or _tr_side).lower()
                                if _hr_side not in (_tr_side, "net", ""):
                                    continue
                                _matched_hist = _hr
                                break
                    except Exception as hist_exc:
                        _logger.warning("Failed to inspect positions_history for stale tracker %s: %s", _tr_inst, hist_exc)
                        _matched_hist = None
                _resolved_closed_at = timestamp_full
                _resolved_close_px = _px_by_inst.get(_tr_inst) or None
                _resolved_close_ts_ms = None
                if isinstance(_matched_hist, dict):
                    try:
                        import datetime as _dt
                        _u_raw = float(_matched_hist.get("uTime") or 0)
                        if _u_raw > 0:
                            _u_ms = int(_u_raw) if _u_raw > EPOCH_MS_THRESHOLD else int(_u_raw * 1000)
                            _entry_ts_raw = float(tr.get("entryTs") or 0)
                            _entry_ms = int(_entry_ts_raw * 1000) if 0 < _entry_ts_raw < EPOCH_MS_THRESHOLD else int(_entry_ts_raw)
                            if _entry_ms <= 0 or _u_ms >= _entry_ms - 60_000:
                                from astra_backend.time_utils import get_business_timezone
                                _biz_tz = get_business_timezone()
                                _resolved_closed_at = _dt.datetime.fromtimestamp(_u_ms / 1000.0, tz=_biz_tz).isoformat(timespec="seconds")
                                _resolved_close_ts_ms = _u_ms
                        _h_cpx = float(_matched_hist.get("closeAvgPx") or 0)
                        if _h_cpx > 0:
                            _resolved_close_px = _h_cpx
                    except Exception as ts_exc:
                        _logger.warning("Failed to parse closed timestamp for %s: %s", _tr_inst, ts_exc)
                try:
                    _ev_stale = build_close_evidence(
                        tracker=tr,
                        position_key=k,
                        exit_cause="exchange_closed",
                        closed_at=_resolved_closed_at,
                        exit_px=_resolved_close_px,
                    )
                    append_close_evidence(_ev_stale)
                    if isinstance(tr, dict) and tr.get("position_uid"):
                        try:
                            from astra_backend.trace_store import get_trace_store
                            _ev_sd = _ev_stale if isinstance(_ev_stale, dict) else {}
                            _close_kwargs = {
                                "close_cause": str(_ev_sd.get("exit_cause") or "exchange_closed"),
                                "close_reason": str(_ev_sd.get("exit_cause_raw") or "exchange_closed"),
                                "close_px": _resolved_close_px,
                                "mfe_r": _ev_sd.get("mfe_r"),
                                "mae_r": _ev_sd.get("mae_r"),
                                "hwm": tr.get("highWaterMark"),
                                "lwm": tr.get("lowWaterMark"),
                            }
                            if _resolved_close_ts_ms is not None:
                                _close_kwargs["close_ts_ms"] = _resolved_close_ts_ms
                            get_trace_store().close_position_lifecycle(
                                tr["position_uid"],
                                **_close_kwargs,
                            )
                        except Exception as trace_exc:
                            _logger.warning("Failed to close stale trace lifecycle for %s: %s", _tr_inst, trace_exc)
                except Exception as ev_exc:
                    _logger.warning("Failed to append stale close evidence for %s: %s", _tr_inst, ev_exc)
                try:
                    _tr_ep = float(tr.get("entryPx") or 0.0)
                    _tr_cur = _px_by_inst.get(_tr_inst, 0.0)
                    _hist_pnl = None
                    if isinstance(_matched_hist, dict) and (_matched_hist.get("realizedPnl") is not None or _matched_hist.get("pnl") is not None):
                        _hist_pnl = float(_matched_hist.get("realizedPnl") if _matched_hist.get("realizedPnl") is not None else _matched_hist.get("pnl") or 0.0)
                    if _hist_pnl is not None:
                        # Trust exchange realized PnL first so winning cloud take-profits never trigger stop cooldown after price retraces.
                        _tr_stop_loss = _hist_pnl < 0
                    else:
                        _tr_stop_loss = (
                            _tr_ep > 0 and _tr_cur > 0 and (
                                ("long" in _tr_side and _tr_cur < _tr_ep)
                                or ("short" in _tr_side and _tr_cur > _tr_ep)
                            )
                        )
                    if _tr_stop_loss and _tr_inst and _tr_side in ("long", "short"):
                        from scripts.trader.cycle_orchestrator import resolve_trader_facade
                        _aft_mod = resolve_trader_facade()
                        _add_cd = getattr(_aft_mod, "add_stop_cooldown", None) if _aft_mod is not None else None
                        if callable(_add_cd):
                            _add_cd(_tr_inst, _tr_side, "云端止损冷却")
                except Exception as cd_exc:
                    _logger.warning("Failed to record cloud stop cooldown for %s: %s", _tr_inst, cd_exc)
        executed_actions.append(f"清理 {stale_tracker_count} 条已失效持仓追踪记录")
    for f in all_factors:
        curr_pos = f["position"]
        if curr_pos:
            # 通过调用前后 trackers 键差集定位本轮平仓条目，并保存平仓前快照用于机制级离场归档
            _keys_before = set(trackers)
            # Keep the tracker through pop() so evidence includes this cycle's latest price sample.
            _trackers_before = {k: trackers[k] for k in _keys_before if isinstance(trackers.get(k), dict)}
            # 返回值契约是 `(是否已平, 离场原因)`；但**旧调用方一直丢弃它**，
            # 故桩/替身很可能返回 None。宽容解包：认不出就按"未平仓"处理
            # （宁可不留证据，也不把"没平"错记成"已平"）。
            _outcome = manage_position_tp_and_trailing(f, curr_pos, trackers, timestamp_full, executed_actions)
            _closed, _exit_cause = (_outcome if isinstance(_outcome, tuple) and len(_outcome) == 2
                                    else (False, ""))
            _removed = [k for k in _keys_before if k not in trackers]
            if _closed and len(_removed) == 1:
                _tr_closed = _trackers_before.get(_removed[0]) or {}
                _ev_closed = build_close_evidence(
                    tracker=_tr_closed,
                    position_key=_removed[0],
                    exit_cause=_exit_cause,
                    closed_at=timestamp_full,
                )
                append_close_evidence(_ev_closed)
                if isinstance(_tr_closed, dict) and _tr_closed.get("position_uid"):
                    try:
                        from astra_backend.trace_store import get_trace_store
                        _ev_cd = _ev_closed if isinstance(_ev_closed, dict) else {}
                        get_trace_store().close_position_lifecycle(
                            _tr_closed["position_uid"],
                            close_cause=str(_ev_cd.get("exit_cause") or _exit_cause or "closed"),
                            close_reason=str(_exit_cause or _ev_cd.get("exit_cause_raw") or ""),
                            close_px=float(f.get("price") or 0.0) or None,
                            net_pnl=(float(curr_pos.get("upl"))
                                     if isinstance(curr_pos, dict) and curr_pos.get("upl") is not None
                                     else None),
                            mfe_r=_ev_cd.get("mfe_r"),
                            mae_r=_ev_cd.get("mae_r"),
                            hwm=_tr_closed.get("highWaterMark"),
                            lwm=_tr_closed.get("lowWaterMark"),
                            exit_slippage_bps=_ev_cd.get("exit_slippage_bps"),
                        )
                    except Exception as trace_exc:
                        _logger.warning("Failed to close trace lifecycle on position exit: %s", trace_exc)
    save_trackers(trackers)
    # ⚠️ 不返回 `f`：原文段后对 `f` 的那次读（`f.write(log_entry)`）是
    # `with open(LOG_FILE) as f` **自己绑定的文件句柄**，与标的字典无关
    # （首版误判为外围输出，冒烟例当场抓出 UnboundLocalError）。
    return (all_factors, executed_actions, trackers)


def persist_state_and_sync_ledger(*,
        venue_position_span,
        active_pos_count,
        all_factors,
        cb_active,
        cb_reason,
        executed_actions,
        long_count,
        short_count,
        timestamp_full,
        DATA_DIR,
        LEDGER_AUTOSYNC_ENABLED,
        LOG_FILE,
        MAX_CONCURRENT_POSITIONS,
        WORKSPACE_DIR,
        __version__,
        _atomic_write_json,
        _run_captured,
        build_state_payload,
        evaluate_asset_signal,
        os):
    state_payload = build_state_payload(
        timestamp_full=timestamp_full, active_pos_count=active_pos_count,
        max_positions=MAX_CONCURRENT_POSITIONS, long_count=long_count,
        short_count=short_count, cb_active=cb_active, cb_reason=cb_reason,
        executed_actions=executed_actions, all_factors=all_factors,
        evaluate_asset_signal=evaluate_asset_signal)

    # 原子替换（读者=面板/巡检；旧直写有撕裂窗）。异常语义不变：照旧上抛。
    _atomic_write_json(os.path.join(DATA_DIR, "trading_state.json"), state_payload)

    # 6. Always Sync Full Lifecycle Ledger and SQLite DB in Realtime
    # 测试封闭闸：这两条 spawn 会重写生产台账/数据库。
    # 测试若在进程内跑一轮交易员巡检（多处如此），就会连带改写 data/trading_ledger.json
    # 与 SQLite——违反「测试不触生产文件」。tests/__init__.py 在任何测试模块导入前置位
    # ASTRA_LEDGER_SYNC_DISABLED=1，下面的模块级快照即 False；生产不设 → 行为不变。
    if LEDGER_AUTOSYNC_ENABLED:
        try:
            sync_script = os.path.join(WORKSPACE_DIR, "scripts", "sync_full_ledger.py")
            if os.path.exists(sync_script):
                _run_captured(sync_script)
            db_script = os.path.join(WORKSPACE_DIR, "scripts", "db_manager.py")
            if os.path.exists(db_script):
                _run_captured(db_script)
        except Exception as e:
            _out_log.warning("[Ledger Sync Warning] %s", e)

    position_span = venue_position_span(okx_count=active_pos_count, okx_long=long_count,
                                        okx_short=short_count,
                                        max_positions=MAX_CONCURRENT_POSITIONS)
    log_entry = f"[{timestamp_full}] ⚡ AstraQuant v{__version__} 巡检完成 | {position_span} | 动作: {', '.join(executed_actions) if executed_actions else '无开平仓操作'}\n"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(log_entry)
    _out_log.info("%s", log_entry.strip())


def preflight_reconcile_and_housekeeping(*,
        WORKSPACE_DIR,
        _run_captured,
        clean_stale_open_orders,
        current_environment,
        datetime,
        load_trackers,
        os,
        reconcile_pending_orders):
    """相位 0/0a：引擎就绪闸 + 挂单对账 + 陈旧单回收 + 舆情采集。

    段内 `return None` 语义 = **本周期中止** ⇒ 调用点据此提前 `return None`。
    """
    _engine_env = current_environment()
    if not _engine_env.configured:
        _out_log.warning("[Engine NOT READY] OKX %s API Key 未配置：V5 直签是唯一交易通道，本周期拒绝交易。", _engine_env.mode.upper())
        return None
    from astra_backend.time_utils import get_business_timezone
    tz_biz = get_business_timezone()
    now_dt = datetime.datetime.now(tz_biz)
    timestamp_full = now_dt.isoformat(timespec="seconds")

    # 0a. 周期级挂单对账：接管或撤销存量挂单（在新增下单之前）
    reconcile_ok, reconciled_kept_ord_ids = reconcile_pending_orders(trackers=load_trackers())
    if not reconcile_ok:
        # fail-closed：仅禁止本周期新增下单（不是清库），持仓管理照常执行
        _out_log.warning("[挂单对账] fail-closed：本周期禁止新增下单（对账失败，不清库）")
    entries_blocked = not reconcile_ok

    # 0. Clean Stale Open Orders & Harvest Real-time News Sentiment
    # P0-9: honor fail-closed reconcile promise — when intents/pending orders cannot be reconciled,
    # do NOT sweep open orders with an empty keep_ord_ids set.
    if reconcile_ok:
        orders_ok, orders_error = clean_stale_open_orders(keep_ord_ids=reconciled_kept_ord_ids)
        if not orders_ok:
            _out_log.error("[Trader] Abort: unable to verify/cancel stale open orders: %s", orders_error)
            return None
    else:
        _out_log.warning("[挂单生命周期] 对账失败，跳过本轮陈旧挂单自动清理以防误撤在途单")
    try:
        harvester_script = os.path.join(WORKSPACE_DIR, "scripts", "news_sentiment_harvester.py")
        if os.path.exists(harvester_script):
            import time as _time
            from scripts.risk_constants import trading_parameter

            news_cache = os.path.join(WORKSPACE_DIR, "data", "news_sentiment.json")
            news_fresh_ttl = trading_parameter("ASTRA_NEWS_FRESH_TTL_SECONDS")
            _skip_harvester = False
            if news_fresh_ttl > 0 and os.path.exists(news_cache):
                try:
                    if os.path.getsize(news_cache) > 20:
                        _news_age = _time.time() - os.path.getmtime(news_cache)
                        if 0 <= _news_age < news_fresh_ttl:
                            _skip_harvester = True
                            _out_log.info("[News Harvester] 复用新鲜新闻快照（age=%.0fs < %.0fs），跳过重复抓取", _news_age, news_fresh_ttl)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            if not _skip_harvester:
                _run_captured(harvester_script, label="news_harvester", timeout=25)
    except Exception as e:
        _out_log.warning("News Harvester sync warning: %s", e)
    return (entries_blocked, timestamp_full)


def fetch_positions_and_reconcile(*,
        entries_blocked,
        current_environment,
        okx_rest,
        query_positions,
        reconcile_reservation_ledger,
        pending_order_sides=None):
    """相位 1：取真实持仓、统计在途挂单并执行预留对账（4 处 `return None` 表示本周期中止）。

    输入失败语义表：

    | 输入 | 读失败时的行为 | 决策方是否被告知 |
    |---|---|---|
    | OKX 持仓 `query_positions` | **整周期 abort**（`return None`） | 日志 |
    | OKX 挂单 `pending_orders` | **整周期 abort** | 日志 |
    | OKX 余额 `balances` | **整周期 abort** | 日志 |
    | 清理存量挂单 `clean_stale_open_orders` | **整周期 abort** | 日志 |
    | OKX 挂单对账（preflight `reconcile_pending_orders`） | `entries_blocked=True`（禁新开仓） | 日志 |
    """
    positions_ok, all_positions, positions_error = query_positions()
    if not positions_ok:
        _out_log.error("[Trader] Abort: unable to verify exchange positions: %s", positions_error)
        return None
    real_pos_dict = {}
    real_long_count = 0
    real_short_count = 0

    if isinstance(all_positions, list):
        for p in all_positions:
            pos_sz = float(p.get("pos", 0) or 0)
            if abs(pos_sz) > 1e-12:
                raw_ps = str(p.get("posSide") or "").strip().lower()
                raw_side = str(p.get("side") or "").strip().lower()
                if raw_ps in ("long", "short"):
                    side = raw_ps
                elif raw_side in ("long", "short"):
                    side = raw_side
                else:
                    side = "long" if pos_sz > 0 else "short"
                inst_id = p.get("instId")
                if inst_id in real_pos_dict:
                    _out_log.error("[Trader] Abort: simultaneous long/short positions for %s are not supported", inst_id)
                    return None
                real_pos_dict[inst_id] = p
                if "long" in side:
                    real_long_count += 1
                elif "short" in side:
                    real_short_count += 1

    active_pos_count = len(real_pos_dict)
    long_count = real_long_count
    short_count = real_short_count

    try:
        pending_orders = okx_rest.pending_orders()
    except Exception as pending_exc:
        _out_log.error("[Trader] Abort: unable to verify pending orders: %s", pending_exc)
        return None
    pending_inst_ids = set()
    pending_long_count = 0
    pending_short_count = 0
    if isinstance(pending_order_sides, dict):
        pending_order_sides.clear()
    if isinstance(pending_orders, list):
        for order in pending_orders:
            if not isinstance(order, dict):
                continue
            if str(order.get("state", "live")).lower() not in {"live", "partially_filled"}:
                continue
            if _is_reduce_only_order(order):
                continue
            inst_id = str(order.get("instId", ""))
            if inst_id:
                pending_inst_ids.add(inst_id)
            pos_side = _infer_order_pos_side(order)
            if pos_side == "long":
                pending_long_count += 1
            elif pos_side == "short":
                pending_short_count += 1
            if inst_id and pos_side and isinstance(pending_order_sides, dict):
                pending_order_sides[inst_id] = pos_side
    try:
        _env_mode = str(current_environment().mode or "")
    except Exception as _env_exc:
        _env_mode = ""
        _out_log.warning("[周期环境] warn 周期冻结环境不可得（%s），按不可信环境处理", _env_exc)
    reserved_slot_count = len(set(real_pos_dict) | pending_inst_ids)
    reserved_long_count = long_count + pending_long_count
    reserved_short_count = short_count + pending_short_count

    # 1b. 预留对账：基于本周期核验的持仓/挂单实况清理超 TTL 的陈旧占用
    try:
        reconcile_reservation_ledger(real_pos_dict, pending_inst_ids, _env_mode)
    except Exception as _rc_exc:
        _out_log.warning("[预留对账] warn 对账器异常（不影响本周期交易）: %s", _rc_exc)

    try:
        bal_res = okx_rest.balances()
    except Exception as bal_exc:
        _out_log.error("[Trader] Abort: unable to verify account balance: %s", bal_exc)
        return None
    usdt_available = 0.0
    if bal_res:
        for d in bal_res[0].get("details", []):
            if d.get("ccy") == "USDT":
                usdt_available = float(d.get("availBal", 0.0))
                break
    return (active_pos_count, all_positions, entries_blocked, long_count, pending_inst_ids, real_pos_dict, reserved_long_count, reserved_short_count, reserved_slot_count, short_count, usdt_available)


def scan_risk_gates_and_ai_brain(*,
        venue_position_span,
        active_pos_count,
        all_factors,
        executed_actions,
        long_count,
        short_count,
        timestamp_full,
        trackers,
        usdt_available,
        MAX_CONCURRENT_POSITIONS,
        _collect_okx_position_payloads,
        effective_single_asset_margin,
        execute_ai_position_management,
        execute_batch_ai_brain_cycle,
        is_circuit_breaker_active,
        pool_is_trustworthy,
        pool_state,
        query_positions,
        read_cycle_health,
        real_pos_dict,
        save_trackers,
        session_restricted=False,
        restriction_label="非交易时段",
        strategy=None,
        execution_lock_factory=None):
    """相位 4 前段：熔断判定、单标的保证金上限计算、主脑批量扫描与池可信校验。

    `session_restricted` 为真时跳过主脑 LLM 调用以在非交易时段节省开销。
    """
    import inspect as _inspect
    from astra_gateway.decision_outcome import emit_decision_outcome, model_failure_reason

    _cb_pos = list(real_pos_dict.values()) if isinstance(real_pos_dict, dict) else None
    _cb_accepts_pos = False
    try:
        _cb_sig = _inspect.signature(is_circuit_breaker_active)
        _cb_accepts_pos = "open_positions" in _cb_sig.parameters or any(
            _p.kind == _inspect.Parameter.VAR_KEYWORD for _p in _cb_sig.parameters.values()
        )
    except (TypeError, ValueError):
        _cb_accepts_pos = False
    if _cb_accepts_pos:
        cb_active, cb_reason = is_circuit_breaker_active(usdt_available, open_positions=_cb_pos)
    else:
        cb_active, cb_reason = is_circuit_breaker_active(usdt_available)
    # 单标的累计保证金上限按可用余额自适应，与提示词 {{risk_budget}} 同口径
    ASSET_MARGIN_CAP = effective_single_asset_margin(usdt_available)

    brain_cache = {}
    outcome = ("skipped", "circuit_breaker" if cb_active else restriction_label if session_restricted else "model_disabled")
    # One LLM call covers the full instrument universe and all active positions.
    if not cb_active and execute_batch_ai_brain_cycle and not session_restricted:
        before_health = read_cycle_health() if read_cycle_health else {}
        try:
            pos_desc = "当前系统总" + venue_position_span(
                okx_count=active_pos_count, okx_long=long_count, okx_short=short_count,
                max_positions=MAX_CONCURRENT_POSITIONS)
            # 持仓全景装配
            active_pos_list = _collect_okx_position_payloads(all_factors, trackers)
            if strategy and isinstance(active_pos_list, list):
                _strat_id = strategy.get("id")
                _handoff = str(strategy.get("position_handoff") or "isolate_legacy").strip().lower()
                if _strat_id and _handoff != "adopt_existing":
                    for _ap in active_pos_list:
                        if not isinstance(_ap, dict):
                            continue
                        _ap_iid = str(_ap.get("instId") or "")
                        _ap_side = str(_ap.get("side") or _ap.get("posSide") or "").strip().lower()
                        _tr = (trackers or {}).get(f"{_ap_iid}_{_ap_side}") or {}
                        if isinstance(_tr, dict) and _tr.get("strategy_version") != _strat_id:
                            _ap["legacy_isolated"] = True
            _brain_kwargs = {"usdt_available": usdt_available}
            if strategy:
                _brain_kwargs["strategy"] = strategy
            try:
                _sig = _inspect.signature(execute_batch_ai_brain_cycle)
                _accepts_prefetched = "prefetched_factors" in _sig.parameters
                if not _accepts_prefetched:
                    for _param in _sig.parameters.values():
                        if _param.kind == _inspect.Parameter.VAR_KEYWORD:
                            _accepts_prefetched = True
                            break
                if _accepts_prefetched:
                    _brain_kwargs["prefetched_factors"] = all_factors
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            brain_cache = execute_batch_ai_brain_cycle(pos_desc, active_pos_list, **_brain_kwargs) or {}
            if brain_cache:
                actionable = any(
                    row.get("decision", {}).get("action") in ("BUY_LONG", "SELL_SHORT")
                    for row in brain_cache.values() if isinstance(row, dict)
                )
                quality = [row["data_quality"] for row in brain_cache.values()
                           if isinstance(row, dict) and "data_quality" in row]
                outcome = (("skipped", "market_data_unavailable") if quality and "valid" not in quality
                           else ("plan" if actionable else "wait", ""))
                from contextlib import nullcontext as _nullcontext

                _lock_ctx = execution_lock_factory if callable(execution_lock_factory) else _nullcontext
                with _lock_ctx():
                    refreshed_ok, refreshed_positions, refreshed_error = query_positions()
                    if not refreshed_ok:
                        executed_actions.append(f"AI持仓管理跳过：无法刷新真实仓位 ({refreshed_error})")
                    else:
                        from scripts.trader.cycle_helpers import merge_disk_tracker_protection_state
                        from scripts.trader.cycle_orchestrator import resolve_trader_facade
                        _aft_tr = resolve_trader_facade()
                        merge_disk_tracker_protection_state(trackers, getattr(_aft_tr, "load_trackers", None) if _aft_tr is not None else None)
                        refreshed_pos_dict = _build_refreshed_pos_dict(
                            refreshed_positions, all_factors, trackers
                        )
                        # 刷新的是 OKX 直签链的权威持仓（`query_positions` 只读 OKX）；
                        # OKX 专用化后它就是全部持仓，无需再并回任何外所记录。
                        execute_ai_position_management(refreshed_pos_dict, trackers, timestamp_full, executed_actions)
                        save_trackers(trackers)
            else:
                _hf = read_cycle_health() if read_cycle_health else {}
                outcome = (
                    ("failed", model_failure_reason(_hf.get("last_error", "")))
                    if _hf.get("last_at") and _hf.get("last_at") != before_health.get("last_at")
                    and _hf.get("last_status") == "failed" else ("skipped", "no_new_decision")
                )
                if _hf.get("last_status") == "failed":
                    _cf = int(_hf.get("consecutive_failures", 0) or 0)
                    _warn = f"本轮AI推理失败（连续{_cf}轮｜{_hf.get('last_error') or '未知原因'}），禁止复用旧持仓指令"
                    if _cf >= 3:
                        _warn = "[告警] AI决策链连续" + str(_cf) + "轮失败——非并发跳过，模型/密钥/额度需人工核查！" + _warn
                    executed_actions.append(_warn)
                    if _cf >= 3:
                        _out_log.warning("[AI Health] [告警] 连续 %s 轮批次决策失败，最近错误: %s", _cf, _hf.get("last_error"))
                else:
                    executed_actions.append("本轮AI推理并发跳过（旧指令不违规复用），禁止复用旧持仓指令")
        except Exception as e:
            if outcome[0] not in ("plan", "wait"):
                outcome = ("failed", "decision_exception")
            _out_log.warning("[AI Brain Batch Scan Warning] %s", e)
    elif not cb_active and session_restricted:
        executed_actions.append(f"[{restriction_label}] 跳过 AI 大模型决策与新开仓（机械风控照常）")

    # 标的池不可信时强制 fail-closed：仅保留持仓风控接管，禁止开新仓
    if not cb_active and not pool_is_trustworthy():
        _ps = pool_state()
        _pool_warn = (f"⛔ 标的池不可信（{_ps.get('status')}: {_ps.get('detail')}）"
                      f"——本轮只做持仓风控接管，禁止开新仓")
        _out_log.warning("[交易池闸门] %s", _pool_warn)
        executed_actions.append(_pool_warn)
    emit_decision_outcome(*outcome)
    return (ASSET_MARGIN_CAP, brain_cache, cb_active, cb_reason)


def refresh_cycle_account_state(*, query_balance, query_positions, pending_orders_fn=None, all_factors=None):
    """Re-read balance, positions, and pending orders after mid-cycle closes/cancels.

    Best-effort fail-soft helper: returns ``{"ok": False}`` if account queries
    cannot be verified so callers keep prior cycle state intact.
    """
    try:
        pos_ok, all_positions, _pos_err = query_positions()
        if not pos_ok or not isinstance(all_positions, list):
            return {"ok": False}
    except Exception:
        return {"ok": False}

    real_pos_dict = {}
    long_count = 0
    short_count = 0
    for p in all_positions:
        if not isinstance(p, dict):
            continue
        pos_sz = float(p.get("pos", 0) or 0)
        if abs(pos_sz) <= 1e-12:
            continue
        raw_ps = str(p.get("posSide") or "").strip().lower()
        raw_side = str(p.get("side") or "").strip().lower()
        if raw_ps in ("long", "short"):
            side = raw_ps
        elif raw_side in ("long", "short"):
            side = raw_side
        else:
            side = "long" if pos_sz > 0 else "short"
        inst_id = p.get("instId")
        if not inst_id or inst_id in real_pos_dict:
            return {"ok": False}
        real_pos_dict[inst_id] = p
        if side == "long":
            long_count += 1
        elif side == "short":
            short_count += 1

    try:
        bal_res = query_balance()
    except Exception:
        return {"ok": False}

    usdt_available = None
    if isinstance(bal_res, list) and bal_res:
        for d in (bal_res[0] or {}).get("details", []):
            if d.get("ccy") == "USDT":
                usdt_available = float(d.get("availBal", 0.0) or 0.0)
                break
    elif isinstance(bal_res, dict) and bal_res.get("availBal") is not None:
        usdt_available = float(bal_res.get("availBal") or 0.0)
    if usdt_available is None:
        return {"ok": False}

    pending_inst_ids = None
    pending_order_sides = {}
    pending_long_count = 0
    pending_short_count = 0
    if callable(pending_orders_fn):
        try:
            pending_orders = pending_orders_fn()
            if isinstance(pending_orders, list):
                pending_inst_ids = set()
                for order in pending_orders:
                    if not isinstance(order, dict):
                        continue
                    if str(order.get("state", "live")).lower() not in {"live", "partially_filled"}:
                        continue
                    if _is_reduce_only_order(order):
                        continue
                    iid = str(order.get("instId", ""))
                    if iid:
                        pending_inst_ids.add(iid)
                    pos_side = _infer_order_pos_side(order)
                    if pos_side == "long":
                        pending_long_count += 1
                    elif pos_side == "short":
                        pending_short_count += 1
                    if iid and pos_side:
                        pending_order_sides[iid] = pos_side
        except Exception:
            pending_inst_ids = None

    if isinstance(all_factors, list):
        for f in all_factors:
            if not isinstance(f, dict):
                continue
            iid = f.get("instId")
            if not iid:
                continue
            p_now = real_pos_dict.get(iid)
            if p_now is None:
                f["position"] = None
            elif isinstance(f.get("position"), dict):
                f["position"]["pos"] = abs(float(p_now.get("pos", f["position"].get("pos", 0)) or 0))
                for _pk in ("avgPx", "margin", "upl", "uplRatio"):
                    if p_now.get(_pk) is not None:
                        f["position"][_pk] = float(p_now.get(_pk) or 0.0)
            else:
                _raw_ps = str(p_now.get("posSide") or p_now.get("side") or "net").lower()
                _pos_num = float(p_now.get("pos", 0) or 0)
                _side = _raw_ps if _raw_ps in ("long", "short") else ("long" if _pos_num > 0 else "short")
                f["position"] = {
                    "instId": iid, "side": _side, "posSide": _side, "pos": abs(_pos_num),
                    "avgPx": float(p_now.get("avgPx") or 0.0), "upl": float(p_now.get("upl") or 0.0),
                    "uplRatio": float(p_now.get("uplRatio") or 0.0),
                    "margin": float(p_now.get("margin") or p_now.get("imr") or 0.0),
                    "lever": float(p_now.get("lever") or 1.0), "venue": str(p_now.get("venue") or "okx"),
                }

    active_pos_count = len(real_pos_dict)
    out = {
        "ok": True,
        "all_positions": all_positions,
        "real_pos_dict": real_pos_dict,
        "active_pos_count": active_pos_count,
        "long_count": long_count,
        "short_count": short_count,
        "usdt_available": usdt_available,
    }
    if pending_inst_ids is not None:
        out["pending_inst_ids"] = pending_inst_ids
        out["pending_order_sides"] = pending_order_sides
        out["reserved_slot_count"] = len(set(real_pos_dict) | pending_inst_ids)
        out["reserved_long_count"] = long_count + pending_long_count
        out["reserved_short_count"] = short_count + pending_short_count
    return out


def data_shape_preflight_stage(*, intents_path, trackers_path,
                               validate_intents_file, validate_trackers_file) -> list:
    """周期开跑前的只读形状预检：打印并汇总意图与追踪器文件的结构违规条目。"""
    violations = []
    for label, path, checker in (("意图", intents_path, validate_intents_file),
                                 ("追踪器", trackers_path, validate_trackers_file)):
        for line in checker(path):
            violations.append(f"[数据形状预检] {label}: {line}")
    for line in violations:
        _out_log.warning("%s", line)
    if not violations:
        _out_log.info("[数据形状预检] 意图/追踪器形状合规")
    return violations

def cycle_disclosure_payload(*, broken_venues=(), entries_blocked=False,
                            shape_violations=(), session=None) -> dict:
    """构造周期披露结构化载荷，供日志行渲染与 `/metrics` 快照落盘共用。"""
    # ⚠️ `str(None)` 是 `"None"`（真值！）—— 旧写法会把列表里的 `None` 渲染成
    # "一所名叫 None 的坏所"，披露行里就多出一条假场所（"UI 不说谎"的反面）。
    # 空串/纯空白同理：不是场所名，不该进披露。
    venues = sorted({str(v).strip() for v in (broken_venues or [])
                     if v is not None and str(v).strip()})
    bad = [str(b) for b in (shape_violations or [])]
    restricted = bool(isinstance(session, dict) and session.get("restricted"))
    payload = {
        "broken_venues": venues,
        "broken_venue_count": len(venues),
        "entries_blocked": bool(entries_blocked),
        "shape_violation_count": len(bad),
        "shape_violation_head": bad[:3],
        "clean": not (venues or entries_blocked or bad or restricted),
    }
    if restricted:
        payload["session_mode"] = str(session.get("mode") or "")
        payload["session_reason"] = str(session.get("reason") or "")
        payload["session_restricted"] = True
    return payload


def cycle_disclosure_summary(payload: dict) -> str:
    """把披露载荷渲染成**一条可检索**的行（渲染器；判定/落盘见 payload 与快照写入）。

        [周期披露] 本轮无跳过/未核验项
        [周期披露] 本轮跳过/未核验：凭证坏所=2(...); 对账失败（禁本轮新开仓）

    判据很朴素但有效：**这条行必须每轮都出现**（门禁钉调用点）⇒ 有人删掉某处披露时，
    汇总行里的数字会随之变化，评审看日志就能发现"怎么不报了"。
    """
    payload = payload if isinstance(payload, dict) else {}
    parts = []
    n_ven = int(payload.get("broken_venue_count") or 0)
    if n_ven:
        parts.append(f"凭证坏所={n_ven}({','.join(payload.get('broken_venues') or [])})")
    if payload.get("entries_blocked"):
        parts.append("对账失败（禁本轮新开仓）")
    if payload.get("session_restricted"):
        # 在常驻周期披露行输出交易时段降级原因
        mode = str(payload.get("session_mode") or "")
        parts.append("时段限制=" + ("完全停跑" if mode == "off" else "只做机械风控"))
    n_bad = int(payload.get("shape_violation_count") or 0)
    if n_bad:
        head = "; ".join(payload.get("shape_violation_head") or [])
        more = f" …共{n_bad}条" if n_bad > 3 else ""
        parts.append(f"数据形状违规={n_bad}（{head}{more}）")
    return ("[周期披露] 本轮跳过/未核验：" + "; ".join(parts)) if parts \
        else "[周期披露] 本轮无跳过/未核验项"


def write_cycle_disclosure_snapshot(*, path, payload, _atomic_write_json) -> bool:
    """将披露载荷原子落盘供后端 `/metrics` 读取（附带 `written_at_ms` 时间戳，失败返回 False）。"""
    import time as _time
    body = dict(payload or {})
    body["written_at_ms"] = int(_time.time() * 1000)
    try:
        _atomic_write_json(path, body)
        return True
    except Exception as exc:      # noqa: BLE001 - 可观测性失败绝不拖垮周期
        _out_log.warning("[周期披露] warn 快照写入失败（不影响交易）: %r", exc)
        return False
