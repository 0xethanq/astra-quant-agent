"""Track positions and enforce exchange protection and emergency exits."""
from __future__ import annotations

import logging
import time
from typing import Any, Optional, Tuple

_logger = logging.getLogger(__name__)


from astra_backend.editions import active_venue as _active_venue
from astra_backend.math_utils import safe_float
from scripts.trader.cloud_protection import sync_verified_protection_trace
from scripts.trader.scenario_exit import fixed_range_exit

try:                                    # 与 scale_out.py 同源；独立运行时兜底
    from scripts.risk_constants import SCALE_OUT_RATIO
except Exception:                       # pragma: no cover
    SCALE_OUT_RATIO = 0.50


def _freeze_tp1_from_entry(
    entry_px: float, atr: float, is_long: bool, prec: int,
    initial_stop_px: Any = None, tp2_px: Any = None,
) -> Optional[float]:
    """建仓瞬间冻结首批止盈价（双腿挂单与软件判定共用同一价格）。"""
    try:
        from scripts.trader.tp1 import compute_tp1
        return compute_tp1(
            entry_px, atr, is_long, prec,
            initial_stop_px=initial_stop_px, tp2_px=tp2_px,
        )
    except Exception:
        return None


def _read_live_cloud_oco_prices(
    inst_id: str, pos_side: str, is_long: bool, pos_sz: float, *, _float_or_zero
) -> Tuple[Optional[float], Optional[float]]:
    """首轮补建 tracker 时，优先读取交易所实挂且数量匹配的 OCO 止损/止盈价。"""
    if pos_sz <= 0:
        return None, None
    try:
        import scripts.okx_rest as _okx_rest
        from scripts.trader.cloud_protection import _matching_oco_orders
        rows = _okx_rest.pending_algo_orders(inst_id=inst_id) or []
        matched, matched_sz = _matching_oco_orders(rows, pos_side, _float_or_zero=_float_or_zero)
        if matched_sz <= 0 or abs(matched_sz - pos_sz) > max(1e-6, pos_sz * 0.05):
            return None, None
        sl_vals = [float(o.get("slTriggerPx") or 0.0) for o in matched if float(o.get("slTriggerPx") or 0.0) > 0]
        tp_vals = [float(o.get("tpTriggerPx") or 0.0) for o in matched if float(o.get("tpTriggerPx") or 0.0) > 0]
        sl_px = (min(sl_vals) if is_long else max(sl_vals)) if sl_vals else None
        tp_px = (max(tp_vals) if is_long else min(tp_vals)) if tp_vals else None
        return sl_px, tp_px
    except Exception:
        return None, None


def _is_simulated() -> bool:
    """OKX 是否模拟盘 —— 腿模式 `live_only` 需要它。

    fail-safe 方向：判不出来就当**模拟盘**（于是 live_only 下不挂腿）。
    宁可"本轮不新增挂腿"，也不在没确认环境时往实盘发新形态的委托。
    """
    try:
        import scripts.okx_rest as _okx_rest
        return bool(getattr(_okx_rest.current_environment(), "simulated", False))
    except Exception:
        return True


def manage_position_tp_and_trailing(f, curr_pos, trackers, timestamp_full, executed_actions,
    *,
    _float_or_zero,
    add_stop_cooldown,
    build_signal_snapshot,
    close_position_confirmed,
    ensure_cloud_position_protection,
    evaluate_asset_signal,
    record_signal_snapshot,
    record_trade,
    sync_cloud_algo_stop,
    venue_registry,
    ASSET_CLASS_PROFILES,
    TAKER_FEE_RATE,
    TIME_STOP_ATR_BAND,
    TIME_STOP_HOURS,
    _close_fee,
    _close_trade_payload,
    notify_trade_close,
    protection_signals,
    ratcheted_trailing_stop,
    resolve_decision_attribution,
    load_position_entry_plan=None,
    verify_trailing_stop=None):
    # 成交净盈亏通知统一由台账同步链路发送，此处保留 notify_trade_close 形参以兼容调用契约
    _ = notify_trade_close
    try:
        from scripts.risk_constants import trading_parameter as _trading_parameter
    except ImportError:
        from risk_constants import trading_parameter as _trading_parameter
    _chandelier_4h_flag = bool(int(_trading_parameter("ASTRA_CHANDELIER_4H_EXIT") or 0))
    _atr_4h_val = round(float(f.get("atr_4h") or 0.0), 8)
    if not f.get("market_data_valid"):
        executed_actions.append(f"[{f['name']}] 行情数据不完整，保留云端保护并跳过本地移动止盈")
        return False, "行情无效"
    inst_id = f["instId"]
    name = f["name"]
    # OKX's cloud protection is triggered by the account's mark price.
    mark_px = safe_float(curr_pos.get("markPx"))
    has_mark = mark_px > 0
    cur_px = mark_px if has_mark else f["price"]
    price_source = "mark" if has_mark else "public"
    asset_type = f.get("type", "crypto")
    profile = ASSET_CLASS_PROFILES.get(asset_type, ASSET_CLASS_PROFILES["crypto"])
    sl_atr_mult = float(f.get("sl_atr_mult") or profile["sl_atr_mult"])
    tp_atr_mult = float(f.get("tp_atr_mult") or profile["tp_atr_mult"])
    min_profit_ratio = float(f.get("min_profit_ratio") or profile["min_profit_ratio"])
    atr = max(f["atr"], cur_px * 0.005)
    atr_1h_val = round(float(f.get("atr_1h") or atr), 8)
    prec = f["precision"]
    ct_val = float(curr_pos.get("ctVal") or f["ctVal"])
    
    raw_pos = float(curr_pos["pos"])
    pos_sz = abs(raw_pos)
    raw_side = str(curr_pos.get("side") or curr_pos.get("posSide") or "").strip().lower()
    if raw_side in ("long", "short"):
        is_long = (raw_side == "long")
        norm_side = raw_side
    else:
        is_long = (raw_pos >= 0)
        norm_side = "long" if is_long else "short"
    entry_px = float(curr_pos["avgPx"])
    side_key_part = curr_pos.get("side") if str(curr_pos.get("side") or "").strip().lower() in ("long", "short") else norm_side
    pos_key = f"{inst_id}_{side_key_part}"
    active_venue = _active_venue()
    pos_venue = str(curr_pos.get("venue") or curr_pos.get("exchange") or active_venue).lower()
    # ⚠️ 只读守卫：非当前专版场所的历史持仓可能仍留在台账里。
    # 绝不能把它交给当前交易所接口，一律只读留痕跳过。
    if pos_venue != active_venue:
        if active_venue == "okx":
            executed_actions.append(
                f"[{f['name']}] 非 OKX 场所({pos_venue})历史持仓，只读跳过机械退出（不下发任何交易所指令）")
            return False, f"非 OKX 场所({pos_venue})，只读跳过"
        executed_actions.append(
            f"[{f['name']}] 非 {active_venue.upper()} 场所({pos_venue})历史持仓，只读跳过机械退出（不下发任何交易所指令）")
        return False, f"非 {active_venue.upper()} 场所({pos_venue})，只读跳过"

    now_ts = int(time.time())
    from astra_backend.strategy_workbench import ENTRY_STRATEGY_FIELDS

    _pos_side = "long" if is_long else "short"
    opened_at = safe_float(curr_pos.get("cTime")) / 1000
    _entry_plan = {}
    existing_tracker = trackers.get(pos_key) or {}
    if load_position_entry_plan and not (existing_tracker.get("strategy_version") or existing_tracker.get("dual_engine_setup")):
        _entry_plan = load_position_entry_plan(inst_id, _pos_side, curr_pos) or {}
    if pos_key not in trackers:
        score, action, reasons, strat_tag, strat_desc = evaluate_asset_signal(f)
        # 建档后首次巡检将决策归因与策略快照写入追踪器，供后续平仓证据归档使用
        _decision_source, _adopted_role = resolve_decision_attribution(inst_id)
        _policy_ver = str(f.get("policy_version") or "").strip()
        _policy_hash = str(f.get("policy_hash") or "").strip()
        _thesis_card = None
        _entry_score = None
        _dual_setup = str(_entry_plan.get("dual_engine_setup") or f.get("dual_engine_setup") or "").strip()
        entry_exit = _entry_plan.get("strategy_exit_policy")
        entry_chandelier = entry_exit == "chandelier" if entry_exit else _chandelier_4h_flag or bool(_dual_setup)
        scenario_exit = _entry_plan.get("scenario_exit")
        range_exit = fixed_range_exit(_entry_plan)
        _trail_atr_mult = safe_float(_entry_plan.get("trail_atr_mult") or f.get("trail_atr_mult"))
        _cached_atr_4h = safe_float(_entry_plan.get("atr_4h")) or _atr_4h_val
        if not _policy_ver or not _policy_hash or _thesis_card is None:
            try:
                import json as _json
                import os as _os
                from scripts.trader.cycle_orchestrator import resolve_trader_facade
                from scripts.trader.close_evidence import resolve_policy_attribution as _resolve_policy_attr
                _aft_mod = resolve_trader_facade()
                _cache_p = getattr(_aft_mod, "AI_DECISION_CACHE_FILE", None) if _aft_mod is not None else None
                if _cache_p:
                    _cv, _ch = _resolve_policy_attr(inst_id, cache_path=_cache_p)
                    _policy_ver = _policy_ver or _cv
                    _policy_hash = _policy_hash or _ch
                    if _os.path.isfile(_cache_p):
                        with open(_cache_p, "r", encoding="utf-8") as _cf:
                            _c_row = (_json.load(_cf) or {}).get(inst_id) or {}
                        if isinstance(_c_row, dict):
                            _c_dec = _c_row.get("decision") or {}
                            _c_ctx = _c_row.get("market_context") or {}
                            if isinstance(_c_dec.get("thesis_card"), dict):
                                _thesis_card = _c_dec["thesis_card"]
                            if _c_ctx.get("composite_alpha_score") is not None:
                                _entry_score = _c_ctx.get("composite_alpha_score")
            except Exception as exc:
                _logger.warning("Failed to enrich tracker from decision cache for %s: %s", inst_id, exc)
        if _dual_setup and _trail_atr_mult <= 0:
            _trail_atr_mult = 3.5 if _dual_setup == "S4_DONCHIAN_BREAKOUT" else 3.0
        _init_pos_side = "long" if is_long else "short"
        _init_atr_ref = _cached_atr_4h if (_cached_atr_4h > 0 and entry_chandelier) else atr
        _init_sl_mult = (3.0 if _dual_setup == "S4_DONCHIAN_BREAKOUT" else (2.5 if _dual_setup else sl_atr_mult))
        _default_sl = round((entry_px - _init_atr_ref * _init_sl_mult) if is_long else (entry_px + _init_atr_ref * _init_sl_mult), prec)
        _default_tp = round((entry_px + max(atr * tp_atr_mult, entry_px * min_profit_ratio)) if is_long else (entry_px - max(atr * tp_atr_mult, entry_px * min_profit_ratio)), prec)
        _cloud_sl, _cloud_tp = _read_live_cloud_oco_prices(
            inst_id, _init_pos_side, is_long, pos_sz, _float_or_zero=_float_or_zero
        )
        _plan_sl = safe_float(_entry_plan.get("stop_loss"))
        _plan_tp = safe_float(_entry_plan.get("take_profit"))
        _init_sl = _cloud_sl or _plan_sl or _default_sl
        _init_tp = (_plan_tp if range_exit and _plan_tp > 0 else _cloud_tp) or _plan_tp or _default_tp
        if _plan_sl > 0:
            _init_sl = max(_init_sl, _plan_sl) if is_long else min(_init_sl, _plan_sl)
        entry_ts = opened_at if 0 < opened_at <= now_ts else now_ts
        initial_stop = _plan_sl if (_plan_sl > 0 and (_plan_sl < entry_px if is_long else _plan_sl > entry_px)) else _init_sl
        _pos_lever = safe_float(
            curr_pos.get("lever") or curr_pos.get("leverage") or _entry_plan.get("leverage")
        )
        _init_snap = (
            _entry_plan.get("signal_snapshot")
            if isinstance(_entry_plan.get("signal_snapshot"), dict)
            else build_signal_snapshot(f)
        )
        trackers[pos_key] = {
            "instId": inst_id,
            "name": name,
            "side": side_key_part,
            **({"leverage": _pos_lever} if _pos_lever > 0 else {}),
            "policy_version": _policy_ver,
            "policy_hash": _policy_hash,
            **{key: _entry_plan[key] for key in ENTRY_STRATEGY_FIELDS if _entry_plan.get(key) is not None},
            **{key: _entry_plan[src] for key, src in (
                ("open_cycle_id", "cycle_id"), ("open_intent_id", "decision_intent_id"),
                ("open_client_order_id", "client_order_id"),
            ) if _entry_plan.get(src)},
            **({"scenario_exit": scenario_exit} if scenario_exit else {}),
            "decision_source": _decision_source,
            "adopted_role": _adopted_role,
            "strategy_tag": (
                "🚀 S4突破" if _dual_setup == "S4_DONCHIAN_BREAKOUT"
                else ("🌊 S5b回撤" if _dual_setup == "S5_TREND_PULLBACK"
                      else (strat_tag if strat_tag != "⚪ 观望" else ("🌊 顺势回踩" if is_long else "⚡ 阻力抛压")))
            ),
            "market_regime": f.get("market_regime") or "UNKNOWN",
            **({"thesis_card": _thesis_card} if _thesis_card else {}),
            **({"entry_playbook": _entry_plan.get("playbook")} if _entry_plan.get("playbook") else {}),
            **({"invalidation_rule": _entry_plan.get("invalidation_rule")} if _entry_plan.get("invalidation_rule") else {}),
            **({"candidate_id": _entry_plan.get("candidate_id")} if _entry_plan.get("candidate_id") else {}),
            **({"entry_score": _entry_score} if _entry_score is not None else {}),
            **({"dual_engine_setup": _dual_setup} if _dual_setup else {}),
            **({"trail_atr_mult": _trail_atr_mult} if _trail_atr_mult > 0 else {}),
            "atr_4h": _cached_atr_4h,
            "entryPx": entry_px,
            "entryTs": entry_ts,
            "entryTime": timestamp_full,
            "initialSz": pos_sz,
            "currentSz": pos_sz,
            # 建仓时冻结 entry_sz 与 scale_out_tp，确保 TP1 挂腿与软件判定的价格口径一致（见 scripts/trader/tp1.py）
            "entry_sz": pos_sz,
            "atr_1h": atr_1h_val,
            "scale_out_tp": None,
            "highWaterMark": entry_px,
            "lowWaterMark": entry_px,
            "waterMarkSource": price_source,
            "trailingStopPx": _init_sl,
            # 建仓时冻结初始止损价作为 1R 分母基准，避免被后续移动止损改写
            "initialStopPx": initial_stop,
            "takeProfitPx": _init_tp,
            "signal_snapshot": _init_snap,
            "stage_desc": "持有监控中"
        }
        record_signal_snapshot({
            "instId": inst_id,
            "name": name,
            "side": side_key_part,
            "entryTs": entry_ts,
            "entryTime": timestamp_full,
            "entryPx": entry_px,
            "sz": pos_sz,
            "policy_version": f.get("policy_version", ""),
            "snapshot": trackers[pos_key]["signal_snapshot"],
        })

    t = trackers[pos_key]
    _live_lever = safe_float(curr_pos.get("lever") or curr_pos.get("leverage") or _entry_plan.get("leverage"))
    if _live_lever > 0 and not safe_float(t.get("leverage")):
        t["leverage"] = _live_lever
    if 0 < opened_at <= now_ts:
        prior_open = safe_float(t.get("entryTs"))
        # Some venues expose an update time via cTime; later fills must not reset the timer.
        t["entryTs"] = min(prior_open, opened_at) if 0 < prior_open <= now_ts else opened_at
    for field in (
        "confidence_tier", "time_stop_mult", "real_entry_atr", "playbook",
        "expected_horizon_hours", "invalidation_rule", "candidate_id", "demo_trial",
    ):
        if _entry_plan.get(field) is not None:
            t.setdefault(field, _entry_plan[field])
    if not t.get("strategy_version") and _entry_plan.get("strategy_version"):
        t.update({key: _entry_plan[key] for key in ENTRY_STRATEGY_FIELDS if _entry_plan.get(key) is not None})
    if not t.get("scenario_exit") and _entry_plan.get("scenario_exit"):
        t["scenario_exit"] = _entry_plan["scenario_exit"]
        opened_at = safe_float(curr_pos.get("cTime")) / 1000
        if 0 < opened_at <= now_ts:
            t["entryTs"] = opened_at
        if fixed_range_exit(t):
            t["scale_out_tp"] = None
            target, initial_stop = safe_float(_entry_plan.get("take_profit")), safe_float(_entry_plan.get("stop_loss"))
            if target > 0:
                t["takeProfitPx"] = target
            if initial_stop > 0:
                t["initialStopPx"] = initial_stop
    range_exit = fixed_range_exit(t)
    f["_active_tracker_ref"] = (pos_key, t)
    if not t.get("position_uid") or "profit_guard" in t:
        _env_mode, _env_identity = "unknown", ""
        try:
            from scripts.okx_runtime import current_environment as _pos_cur_env
            _cur_env_obj = _pos_cur_env()
            _env_mode = str(getattr(_cur_env_obj, "mode", None) or "unknown")
            _env_identity = str(getattr(_cur_env_obj, "identity", None) or "")
        except Exception as exc:
            _logger.warning("Failed to resolve current_environment for position trace %s: %s", inst_id, exc)
        if "profit_guard" in t and _env_identity:
            t.setdefault("guard_account", _env_identity)
    if not t.get("position_uid"):
        try:
            from astra_backend.trace_store import get_trace_store
            _open_ts_raw = float(t.get("entryTs") or now_ts)
            _open_ts_ms = int(_open_ts_raw * 1000) if _open_ts_raw < 1e12 else int(_open_ts_raw)
            _uid = get_trace_store().open_or_resolve_position(
                account_key=str(_entry_plan.get("account") or curr_pos.get("account_key") or _env_identity or "default"),
                venue=pos_venue,
                environment=_env_mode,
                inst_id=inst_id,
                pos_side=norm_side,
                open_ts_ms=_open_ts_ms,
                open_px=entry_px,
                initial_sz=float(t.get("initialSz") or pos_sz),
                strategy_version_id=t.get("strategy_version"),
                strategy_mode=t.get("strategy_mode"),
                exit_policy="range_target" if range_exit else t.get("strategy_exit_policy"),
                entry_setup_type=(t.get("scenario_exit") or {}).get("playbook") or t.get("dual_engine_setup") or (
                    (t.get("thesis_card") or {}).get("setup_type")
                    if isinstance(t.get("thesis_card"), dict) else None
                ),
                entry_regime=t.get("market_regime"),
                thesis_card=t.get("thesis_card"),
                open_cycle_id=t.get("open_cycle_id"),
                open_intent_id=t.get("open_intent_id"),
                open_client_order_id=t.get("open_client_order_id"),
                initial_sl_px=safe_float(t.get("initialStopPx")) or None,
                current_sl_px=safe_float(t.get("trailingStopPx")) or None,
                tp1_px=safe_float(t.get("scale_out_tp")) or None,
                current_tp_px=safe_float(t.get("takeProfitPx")) or None,
            )
            if _uid:
                t["position_uid"] = _uid
        except Exception as exc:
            _logger.warning("Failed to record open position lifecycle for %s: %s", inst_id, exc)
    if not t.get("dual_engine_setup") and _entry_plan.get("dual_engine_setup"):
        t["dual_engine_setup"] = _entry_plan["dual_engine_setup"]
        for field in ("trail_atr_mult", "atr_4h"):
            if safe_float(_entry_plan.get(field)) > 0:
                t[field] = _entry_plan[field]
    if not float(t.get("atr_1h") or 0):
        t["atr_1h"] = atr_1h_val
    if not float(t.get("atr_4h") or 0) and _atr_4h_val > 0:
        t["atr_4h"] = _atr_4h_val
    pinned_exit = t.get("strategy_exit_policy")
    _chandelier_4h_mode = pinned_exit == "chandelier" if pinned_exit else _chandelier_4h_flag or bool(t.get("dual_engine_setup"))
    # 每轮刷新合约价格精度，供持仓调整止盈时按档位取整
    t["px_prec"] = int(f.get("precision", 2) or 2)
    if not t.get("entry_sz"):
        # 旧 tracker 没有建仓张数：本轮只补记（不触发"腿已成交"判定）。
        t["entry_sz"] = pos_sz
    if not t.get("policy_version") and f.get("policy_version"):
        t["policy_version"] = f.get("policy_version")
        t["policy_hash"] = f.get("policy_hash", "")
    t["currentSz"] = pos_sz
    # 若之前挂过金字塔加仓限价单，仅当持仓实际放大时才递增 scale_count 并刷新 entry_sz/TP1
    _psi = t.get("pending_scale_in")
    if isinstance(_psi, dict):
        _base_sz = safe_float(_psi.get("base_sz"))
        if _base_sz > 0 and pos_sz > _base_sz + max(1e-9, _base_sz * 0.01):
            t["scale_count"] = int(t.get("scale_count", 0) or 0) + 1
            t["entry_sz"] = pos_sz
            t["entryPx"] = entry_px
            t.pop("pending_scale_in", None)
    if "entryTs" not in t:
        t["entryTs"] = now_ts

    # Do not carry a peak from the public candle into mark-based trailing, or vice versa.
    if t.get("waterMarkSource", "public") != price_source:
        t["highWaterMark"] = t["lowWaterMark"] = entry_px
    t["waterMarkSource"] = price_source
    t["highWaterMark"] = max(safe_float(t.get("highWaterMark")) or entry_px, cur_px, entry_px)
    t["lowWaterMark"] = min(safe_float(t.get("lowWaterMark")) or entry_px, cur_px, entry_px)
    # 1. Hard Stop Loss (loss protection is independent of profit-lock activation).
    # The tracker stop is the exchange-protection source of truth; if a legacy or
    # partially migrated position has no live cloud OCO, the local 15-minute
    # fail-safe still closes it once the stop is breached.
    # 判定见 scripts/trader/protection.py（长空方向合一）。
    hard_stop_px = float(t.get("trailingStopPx", 0.0) or 0.0)
    hard_stop_hit = protection_signals(is_long=is_long, cur_px=cur_px, hard_stop_px=hard_stop_px)
    if hard_stop_hit:
        closed, close_detail = close_position_confirmed(inst_id, "long" if is_long else "short", pos_sz, venue=pos_venue)
        if not closed:
            executed_actions.append(f"[{name}] 硬止损平仓失败，仓位仍保留: {close_detail}")
            return False, "硬止损平仓失败"
        close_fee = _close_fee(pos_sz, ct_val, cur_px, TAKER_FEE_RATE)
        pnl_val = curr_pos["upl"]
        executed_actions.append(f"[{name}] 🛑 触发硬止损 {hard_stop_px} 并确认平仓 (净盈亏: {pnl_val:+.2f}U)")
        record_trade(_close_trade_payload(
            is_long=is_long, timestamp_full=timestamp_full, name=name,
            action_type="硬止损", side_suffix="硬止损",
            pos_sz=pos_sz, cur_px=cur_px, fee=close_fee, pnl=pnl_val,
            remark=f"价格 {cur_px} 触及保护止损 {hard_stop_px}，交易所确认平仓",
        ))
        if pnl_val <= 0:
            add_stop_cooldown(inst_id, _pos_side, "硬止损")
        trackers.pop(pos_key, None)
        return True, "已硬止损"

    default_tp_dist = max(atr * profile["tp_atr_mult"], entry_px * profile["min_profit_ratio"])
    if not _float_or_zero(t.get("takeProfitPx")):
        t["takeProfitPx"] = round(entry_px + default_tp_dist if is_long else entry_px - default_tp_dist, prec)
    # 仅对当前活跃交易所持仓执行云端 OCO 核验与双腿拆单（非当前场所历史持仓已在上方跳过）
    _tp2_px = float(t.get("takeProfitPx") or 0.0)
    _tp1_px = float(t.get("scale_out_tp") or 0.0)
    _split_enabled = False
    if not (_chandelier_4h_mode or range_exit) and _tp1_px > 0 and int(t.get("scale_out_phase", 0) or 0) < 1:
        try:
            from scripts.trader.tp1 import tp1_geometry_ok, compute_tp1 as _compute_tp1_checked
            _split_enabled = tp1_geometry_ok(_tp1_px, _tp2_px, cur_px, is_long)
            if not _split_enabled and _tp2_px > 0:
                _reclamped = _compute_tp1_checked(
                    entry_px, atr, is_long, prec,
                    initial_stop_px=t.get("initialStopPx"), tp2_px=_tp2_px,
                )
                if _reclamped and tp1_geometry_ok(_reclamped, _tp2_px, cur_px, is_long):
                    _tp1_px = _reclamped
                    t["scale_out_tp"] = _reclamped
                    _split_enabled = True
                elif (is_long and _tp1_px >= _tp2_px) or ((not is_long) and _tp1_px <= _tp2_px):
                    # TP2 与入场过近或 TP1 已越过 TP2，退化为整仓 TP2 退出而非错挂双腿
                    t["scale_out_tp"] = None
                    t["scale_out_phase"] = -1
        except Exception:
            _split_enabled = False
    _pos_min = curr_pos.get("minSz")
    _leg_min_sz = float(_pos_min if _pos_min else (f.get("minSz", 0.01) or 0.01))
    _init_sl = safe_float(t.get("initialStopPx"), 0.0)
    _managed_stop_tightened = (
        hard_stop_px > 0 and _init_sl > 0 and (
            (is_long and hard_stop_px > _init_sl * 1.0001)
            or ((not is_long) and hard_stop_px < _init_sl * 0.9999)
        )
    )
    _reconcile_stop = bool(_chandelier_4h_mode or _managed_stop_tightened)
    protected, protection_detail = ensure_cloud_position_protection(
        inst_id, _pos_side, pos_sz, _tp2_px or float(t["takeProfitPx"]), hard_stop_px,
        tp1_px=_tp1_px if _split_enabled else None,
        scale_out_ratio=SCALE_OUT_RATIO,
        leg_min_sz=_leg_min_sz,
        prec=2,
        px_prec=int(f.get("precision", 2) or 2),
        legs_state=t,
        simulated=pos_venue == active_venue and _is_simulated(),
        split_enabled=_split_enabled,
        **({"reconcile_stop": True} if _reconcile_stop else {}),
    )
    if not protected:
        if str(protection_detail or "").startswith("unable to verify cloud OCO"):
            fails = int(t.get("protectionVerifyFailures", 0) or 0) + 1
            t["protectionVerifyFailures"] = fails
            t["cloudProtection"] = {"verifiedAt": timestamp_full, "status": "unverified", "detail": protection_detail}
            if fails < 3:
                executed_actions.append(f"[{name}] ⚠️ 云端 OCO 核验暂不可达 ({fails}/3)，交由看门狗复核: {protection_detail}")
                return False, f"云端保护暂不可读({fails}/3)"
        closed, close_detail = close_position_confirmed(inst_id, _pos_side, pos_sz, venue=pos_venue)
        if not closed:
            executed_actions.append(f"[{name}] 🚨 云端 OCO 缺失且安全退出失败: {protection_detail}; {close_detail}")
            return False, "保护与退出均失败"
        pnl_val = curr_pos["upl"]
        executed_actions.append(f"[{name}] 🧯 云端 OCO 无法确认，已安全平仓: {protection_detail}")
        record_trade(_close_trade_payload(
            is_long=is_long, timestamp_full=timestamp_full, name=name, action_type="保护失效退出",
            side_suffix="保护失效退出", pos_sz=pos_sz, cur_px=cur_px,
            fee=_close_fee(pos_sz, ct_val, cur_px, TAKER_FEE_RATE), pnl=pnl_val,
            remark=f"云端 OCO 无法达到全仓覆盖，交易所确认安全平仓：{protection_detail}"))
        add_stop_cooldown(inst_id, _pos_side, "云端保护失效")
        trackers.pop(pos_key, None)
        return True, "保护失效安全退出"
    t["protectionVerifyFailures"] = 0
    t["cloudProtection"] = {"verifiedAt": timestamp_full, "detail": protection_detail}
    sync_verified_protection_trace(t, inst_id)
    if _reconcile_stop and "trailing stop read-back pending" in protection_detail:
        executed_actions.append(f"[{name}] 云端移动止损尚未确认，将继续对账: {hard_stop_px:g}")

    return False, "持仓监控中"
