"""AI 持仓指令执行器。

读取 `ai_position_management.json` 并执行主脑下发的持仓管理指令：
- `CLOSE_MARKET` 仅在置信度 ≥ 85 时执行；
- `UPDATE_SL` 须通过 `ai_tightens_stop` 单向收紧校验；
- 指令超过 300 秒或文件缺失时直接跳过（依赖由门面调用期注入）。
"""
import json
import logging
import math
import os
import tempfile
import time

from astra_backend.editions import active_venue as _active_venue
from astra_backend.exchanges.base import canonical_base
from astra_backend.logging_setup import get_stdout_logger
from scripts.trader.scenario_exit import fixed_range_exit

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def _atomic_write_json_local(path: str, payload: object) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + "-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def _record_reversal_watch(
    pm_file_path: str,
    *,
    inst_id: str,
    closed_side: str,
    cycle_id: str,
    reason: str,
    invalidation_triggered: bool,
) -> None:
    try:
        watch_path = os.path.join(os.path.dirname(os.path.abspath(pm_file_path)), "reversal_watch.json")
        existing = {}
        if os.path.exists(watch_path):
            try:
                with open(watch_path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    existing = raw
            except Exception:
                existing = {}
        now_s = time.time()
        cleaned = {
            k: v for k, v in existing.items()
            if isinstance(v, dict) and 0.0 <= (now_s - float(v.get("ts") or 0.0)) <= float(v.get("ttl_s") or 1800.0)
        }
        cleaned[inst_id] = {
            "instId": inst_id,
            "closed_side": closed_side,
            "ts": now_s,
            "ttl_s": 1800,
            "cycle_id": cycle_id,
            "reason": reason,
            "invalidation_triggered": bool(invalidation_triggered),
            "reeval_done": False,
        }
        _atomic_write_json_local(watch_path, cleaned)
    except Exception as exc:
        _out_log.warning("[Reversal Watch] write warn: %s", exc)


def _sync_pm_outcomes_to_history(pm_file_path: str, payload: dict, outcomes: dict[str, dict]) -> None:
    """Persist per-instruction execution outcomes to ai_position_management.json and latest history cycle."""
    if not outcomes:
        return
    try:
        for inst in payload.get("instructions") or []:
            if not isinstance(inst, dict):
                continue
            iid = str(inst.get("instId") or "")
            if iid in outcomes:
                inst.update(outcomes[iid])
        _atomic_write_json_local(pm_file_path, payload)
    except Exception as exc:
        _logger.warning("Failed to persist position management outcomes to %s: %s", pm_file_path, exc)
    try:
        hist_path = os.path.join(os.path.dirname(os.path.abspath(pm_file_path)), "ai_brain_history.json")
        if not os.path.isfile(hist_path):
            return
        with open(hist_path, "r", encoding="utf-8") as fh:
            history = json.load(fh)
        if not isinstance(history, list) or not history:
            return
        target_cycle_id = str(payload.get("cycle_id") or "")
        target_time = str(payload.get("time_str") or "")
        matched = None
        for row in history[:5]:
            if not isinstance(row, dict):
                continue
            if target_cycle_id and str(row.get("cycle_id") or "") == target_cycle_id:
                matched = row
                break
            if target_time and str(row.get("time") or "") == target_time:
                matched = row
                break
        if matched is None:
            return
        pm_rows = matched.get("position_management")
        if not isinstance(pm_rows, list):
            return
        changed = False
        for item in pm_rows:
            if isinstance(item, dict):
                iid = str(item.get("instId") or "")
                if iid in outcomes:
                    item.update(outcomes[iid])
                    changed = True
        if changed:
            _atomic_write_json_local(hist_path, history)
    except Exception as exc:
        _logger.warning("Failed to sync position management outcomes to history: %s", exc)


def _classify_pm_outcome(action: str, delta_actions: list[str]) -> dict[str, str]:
    if not delta_actions:
        return {}
    joined = "；".join(str(x) for x in delta_actions if x)
    joined_lower = joined.lower()
    blocked_markers = (
        "跳过", "拒绝", "拦截", "被拒", "未执行", "未生效", "不满足", "尚未达到", "只读跳过", "沿用原策略",
    )
    failed_markers = ("失败", "异常", "未获交易所确认", "保持不变", "failed", "still reports")
    if any(tok in joined for tok in blocked_markers):
        return {"execution_status": "blocked", "execution_reason": joined[:220]}
    if any(tok in joined_lower for tok in failed_markers):
        return {"execution_status": "failed", "execution_reason": joined[:220]}
    return {"execution_status": "executed", "execution_reason": joined[:220]}


def _sync_tracker_exit_policy(tracker: dict, payload_exit_policy: str) -> bool:
    if not payload_exit_policy:
        return False
    cur_policy = str(tracker.get("strategy_exit_policy") or "").strip().lower()
    changed = False
    if cur_policy != payload_exit_policy:
        if cur_policy:
            tracker["adopted_from_exit_policy"] = cur_policy
        tracker["strategy_exit_policy"] = payload_exit_policy
        changed = True
    if payload_exit_policy == "managed":
        if "dual_engine_setup" in tracker:
            tracker.pop("dual_engine_setup", None)
            changed = True
        if cur_policy != "managed" and "profit_guard" not in tracker and not tracker.get("scenario_exit"):
            tracker["profit_guard"] = {}
            changed = True
        if "吊灯" in str(tracker.get("stage_desc") or ""):
            tracker["stage_desc"] = "持有监控中"
            changed = True
    return changed


def execute_ai_position_management(real_pos_dict, trackers, timestamp_full, executed_actions, *,
                                 ai_position_management_file, ai_tightens_stop,
                                 close_position_confirmed, okx_rest, venue_registry,
                                 current_environment, ensure_cloud_position_protection=None):
    """Execute only fresh, high-confidence and risk-reducing AI position instructions."""
    from scripts.risk_constants import trading_parameter

    if not os.path.exists(ai_position_management_file):
        return
    try:
        with open(ai_position_management_file, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if int(time.time()) - int(payload.get("timestamp", 0) or 0) > 300:
            executed_actions.append("AI持仓指令已过期，未执行")
            return
    except Exception as e:
        executed_actions.append(f"AI持仓指令读取失败: {e}")
        return

    instruction_outcomes: dict[str, dict[str, str]] = {}

    def _run_instruction(instruction: dict) -> None:
        inst_id = str(instruction.get("instId", ""))
        action = str(instruction.get("action", "HOLD")).upper()
        confidence = float(instruction.get("confidence", 0) or 0)
        reason = str(instruction.get("reason", "AI持仓管理"))[:120]
        position = real_pos_dict.get(inst_id)
        if not position:
            # 对不在真实持仓字典中的非 HOLD 指令记入日志以便可观测
            if action != "HOLD":
                _nm = canonical_base(inst_id) or inst_id
                executed_actions.append(
                    f"[{_nm}] AI{action}指令未执行：{inst_id} 不在本路径持仓字典"
                    f"（该字典为 OKX 直签链的真实持仓）")
            return
        active_venue = _active_venue()
        raw_pos_val = float(position.get("pos", 0) or 0)
        pos_side = str(position.get("posSide", "net")).lower()
        if pos_side not in ("long", "short"):
            pos_side = str(position.get("side") or "").lower()
        if pos_side not in ("long", "short"):
            pos_side = "long" if raw_pos_val >= 0 else "short"
        pos_venue = str(position.get("venue") or position.get("exchange") or active_venue).lower()
        name = canonical_base(inst_id) or inst_id
        payload_sv = payload.get("strategy_version")
        payload_exit_policy = str(payload.get("strategy_exit_policy") or "").strip().lower()
        handoff_policy = str(payload.get("position_handoff") or "isolate_legacy").strip().lower()
        if action == "HOLD":
            if (
                pos_venue == active_venue
                and handoff_policy == "adopt_existing"
                and payload_sv
            ):
                tracker = trackers.get(f"{inst_id}_{pos_side}")
                if isinstance(tracker, dict):
                    if tracker.get("strategy_version") != payload_sv:
                        tracker["adopted_from_version"] = tracker.get("strategy_version")
                        tracker["strategy_version"] = payload_sv
                    _sync_tracker_exit_policy(tracker, payload_exit_policy)
            return
        if pos_venue != active_venue:
            if active_venue == "okx":
                executed_actions.append(
                    f"[{name}] 非 OKX 场所({pos_venue})历史持仓，只读跳过AI持仓管理（不下发任何交易所指令）")
            else:
                executed_actions.append(
                    f"[{name}] 非 {active_venue.upper()} 场所({pos_venue})历史持仓，只读跳过AI持仓管理（不下发任何交易所指令）")
            return
        current_px = float(position.get("markPx", position.get("last", 0)) or 0)
        tracker = trackers.get(f"{inst_id}_{pos_side}") or {}
        if tracker.get("strategy_version") != payload_sv:
            if handoff_policy == "adopt_existing" and payload_sv:
                if f"{inst_id}_{pos_side}" not in trackers:
                    trackers[f"{inst_id}_{pos_side}"] = tracker
                tracker["adopted_from_version"] = tracker.get("strategy_version")
                tracker["strategy_version"] = payload_sv
                _sync_tracker_exit_policy(tracker, payload_exit_policy)
                executed_actions.append(
                    f"[{name}] 存量仓位按 adopt_existing 交接给版本 {payload_sv}"
                )
            else:
                executed_actions.append(f"[{name}] 持仓沿用原策略，跳过新策略的 AI 仓位指令")
                return
        elif handoff_policy == "adopt_existing" and payload_exit_policy and isinstance(tracker, dict):
            _sync_tracker_exit_policy(tracker, payload_exit_policy)
        pinned_exit = tracker.get("strategy_exit_policy")
        _ch_4h = (pinned_exit == "chandelier" if pinned_exit else bool(tracker.get("dual_engine_setup")
                   or int(trading_parameter("ASTRA_CHANDELIER_4H_EXIT") or 0)))
        from astra_backend.math_utils import safe_float
        from scripts.trader.holding_health import holding_health

        health = holding_health(
            {**position, **tracker}, mark=current_px, is_long=pos_side == "long",
            now=time.time(), atr_1h=safe_float(position.get("atr_1h")),
        )
        verified_risk = (health["position_stagnation"] or health["adverse_reversal_warning"]
                         or tracker.get("scenario_exit_pending") == "入场结构失效")
        range_exit = fixed_range_exit(tracker)
        if (_ch_4h or range_exit) and not (verified_risk and action in {"CLOSE_MARKET", "REDUCE_PARTIAL", "UPDATE_SL"}):
            _emg_conf = float(trading_parameter("ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE") or 92.0)
            if not (action == "CLOSE_MARKET" and confidence >= _emg_conf):
                if range_exit:
                    executed_actions.append(f"[{name}] 箱体回归按入场目标管理，跳过 AI {action} 持仓指令")
                else:
                    executed_actions.append(
                        f"[{name}] 4H吊灯追踪模式已启用，跳过 AI {action} 持仓干预（保留4H吊灯全权保护）"
                    )
                return

        if action == "CLOSE_MARKET":
            if confidence < 85:
                executed_actions.append(f"[{name}] AI平仓置信度{confidence:.0f}<85，拒绝执行")
                return
            _cm_tr = trackers.get(f"{inst_id}_{pos_side}")
            _min_hold_m = float(trading_parameter("ASTRA_AI_CLOSE_MIN_HOLD_MINUTES") or 0.0)
            _min_profit_r = float(trading_parameter("ASTRA_AI_CLOSE_MIN_PROFIT_R") or 0.0)
            _emg_conf = float(trading_parameter("ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE") or 92.0)
            _cur_r = 0.0
            _is_loss_close = False
            if isinstance(_cm_tr, dict):
                try:
                    _ep = float(_cm_tr.get("entryPx") or position.get("avgPx") or 0.0)
                    _isl = float(_cm_tr.get("initialStopPx") or 0.0)
                    _r_den = abs(_ep - _isl) if (_ep > 0 and _isl > 0) else 0.0
                    _is_long_pos = "long" in str(pos_side).lower()
                    _signed_mv = ((current_px - _ep) if _is_long_pos else (_ep - current_px)) if (_ep > 0 and current_px > 0) else 0.0
                    _cur_r = (_signed_mv / _r_den) if _r_den > 0 else 0.0
                    _is_loss_close = (_signed_mv < 0) or (float(position.get("upl") or 0.0) < 0)
                    if (_r_den > 0 and _min_profit_r > 0 and 0.0 < _cur_r < _min_profit_r
                            and confidence < _emg_conf and not verified_risk):
                        executed_actions.append(
                            f"[{name}] 浮盈({_cur_r:+.2f}R)尚未达到AI主动止盈门槛({_min_profit_r:g}R, conf={confidence:.0f}<{_emg_conf:g})，交由云端TP1/TP2与追踪止损兑现"
                        )
                        return
                    if _min_hold_m > 0 and _cm_tr.get("entryTs"):
                        _held_m = (time.time() - float(_cm_tr.get("entryTs") or 0.0)) / 60.0
                        if 0.0 <= _held_m < _min_hold_m and confidence < _emg_conf and _cur_r > -0.6:
                            executed_actions.append(
                                f"[{name}] 持仓仅{_held_m:.0f}m(<{_min_hold_m:g}m)且风险可控({_cur_r:+.2f}R, conf={confidence:.0f}<{_emg_conf:g})，拦截早熟AI平仓"
                            )
                            return
                    if (_r_den > 0 and -0.75 < _cur_r < 0.0
                            and not (bool(instruction.get("invalidation_triggered")) and verified_risk)
                            and confidence < _emg_conf):
                        executed_actions.append(
                            f"[{name}] 浮亏({_cur_r:+.2f}R)未触及结构止损且缺少已验证失效依据(conf={confidence:.0f}<{_emg_conf:g})，拦截AI主观提前割肉"
                        )
                        return
                except (TypeError, ValueError) as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            else:
                _is_loss_close = float(position.get("upl") or 0.0) < 0
            closed, close_detail = close_position_confirmed(inst_id, pos_side, float(position.get("pos", 0) or 0), venue=pos_venue)
            if closed:
                executed_actions.append(f"[{name}] AI高置信度整仓退出 ({pos_venue.upper()}): {reason}")
                try:
                    from astra_backend.risk_reservation import release_closed_position_reservation
                    release_closed_position_reservation(inst_id, pos_side, venue=pos_venue)
                except Exception as res_exc:
                    _logger.warning("Failed to release reservation on AI close %s: %s", inst_id, res_exc)
                if _is_loss_close:
                    try:
                        from scripts.trader.cycle_orchestrator import resolve_trader_facade
                        _aft_mod = resolve_trader_facade()
                        _add_cd = getattr(_aft_mod, "add_stop_cooldown", None) if _aft_mod is not None else None
                        if callable(_add_cd):
                            _add_cd(inst_id, pos_side, "AI平仓亏损冷却")
                    except Exception as cd_exc:
                        _logger.warning("Failed to record AI close cooldown for %s: %s", inst_id, cd_exc)
                tr = trackers.get(f"{inst_id}_{pos_side}")
                if tr and isinstance(tr, dict):
                    try:
                        from scripts.trader.close_evidence import build_close_evidence, append_close_evidence
                        _ev_dir = os.path.dirname(os.path.abspath(ai_position_management_file))
                        append_close_evidence(
                            os.path.join(_ev_dir, "closed_trade_evidence.json"),
                            build_close_evidence(
                                tracker=tr,
                                position_key=f"{inst_id}_{pos_side}",
                                exit_cause="ai_close",
                                closed_at=timestamp_full,
                            )
                        )
                    except Exception as _ev_err:
                        _out_log.warning("[Close Evidence] ai_close write warn: %s", _ev_err)
                    if tr.get("position_uid"):
                        try:
                            from astra_backend.trace_store import get_trace_store
                            _hwm = safe_float(tr.get("highWaterMark")) or None
                            _lwm = safe_float(tr.get("lowWaterMark")) or None
                            _est_upl = position.get("upl")
                            _est_pnl = safe_float(_est_upl) if _est_upl not in (None, "") else None
                            get_trace_store().close_position_lifecycle(
                                str(tr["position_uid"]),
                                close_cause="ai_close",
                                close_reason=reason,
                                close_px=current_px or None,
                                hwm=_hwm,
                                lwm=_lwm,
                                gross_pnl=_est_pnl,
                                net_pnl=_est_pnl,
                            )
                        except Exception as trace_exc:
                            _logger.warning("Failed to close trace lifecycle for %s: %s", inst_id, trace_exc)
                trackers.pop(f"{inst_id}_{pos_side}", None)
                if instruction.get("reversal_watch") is True and not _is_loss_close:
                    _record_reversal_watch(
                        ai_position_management_file,
                        inst_id=inst_id,
                        closed_side=pos_side,
                        cycle_id=str(payload.get("cycle_id") or ""),
                        reason=reason,
                        invalidation_triggered=bool(instruction.get("invalidation_triggered")),
                    )
            else:
                executed_actions.append(f"[{name}] AI平仓请求未获交易所确认，仓位保持不变: {close_detail}")

        elif action == "REDUCE_PARTIAL":
            min_reduce_conf = 75.0 if instruction.get("invalidation_triggered") else 80.0
            if confidence < min_reduce_conf:
                executed_actions.append(
                    f"[{name}] AI部分减仓置信度{confidence:.0f}<{min_reduce_conf:g}，拒绝执行"
                )
                return
            _red_tr = trackers.get(f"{inst_id}_{pos_side}") or tracker
            if isinstance(_red_tr, dict):
                if int(_red_tr.get("reduced_count") or 0) >= 1:
                    executed_actions.append(f"[{name}] REDUCE_PARTIAL 跳过：单仓最多减仓 1 次")
                    return
                _min_hold_m = float(trading_parameter("ASTRA_AI_CLOSE_MIN_HOLD_MINUTES") or 0.0)
                _emg_conf = float(trading_parameter("ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE") or 92.0)
                if _min_hold_m > 0 and _red_tr.get("entryTs"):
                    _held_m = (time.time() - float(_red_tr.get("entryTs") or 0.0)) / 60.0
                    if 0.0 <= _held_m < _min_hold_m and confidence < _emg_conf:
                        executed_actions.append(
                            f"[{name}] REDUCE_PARTIAL 拦截：持仓仅{_held_m:.0f}m(<{_min_hold_m:g}m)且conf={confidence:.0f}<{_emg_conf:g}"
                        )
                        return
                _ep = float(_red_tr.get("entryPx") or position.get("avgPx") or 0.0)
                _isl = float(_red_tr.get("initialStopPx") or 0.0)
                _r_den = abs(_ep - _isl) if (_ep > 0 and _isl > 0) else 0.0
                _is_long_red = "long" in str(pos_side).lower()
                _cur_r_red = (((current_px - _ep) if _is_long_red else (_ep - current_px)) / _r_den) if (_r_den > 0 and _ep > 0 and current_px > 0) else 0.0
                _min_red_r = float(trading_parameter("ASTRA_AI_CLOSE_MIN_PROFIT_R") or 0.65)
                if (_r_den > 0 and 0.0 <= _cur_r_red < _min_red_r
                        and confidence < _emg_conf and not verified_risk):
                    executed_actions.append(
                        f"[{name}] REDUCE_PARTIAL 拦截：浮盈({_cur_r_red:+.2f}R)低于{_min_red_r:g}R门槛"
                    )
                    return
            try:
                raw_pct = float(instruction.get("reduce_pct") or 0.5)
            except (TypeError, ValueError):
                raw_pct = 0.5
            reduce_pct = max(0.25, min(0.75, raw_pct))
            pos_sz = abs(float(position.get("pos") or 0.0))
            step_sz = float(position.get("minSz") or tracker.get("minSz") or 0.0)
            if step_sz <= 0:
                try:
                    from scripts.trader.cloud_protection import _lookup_inst_min_sz
                    step_sz = float(_lookup_inst_min_sz(inst_id) or 0.01)
                except Exception:
                    step_sz = 0.01
            if step_sz <= 0:
                step_sz = 0.01
            reduce_sz = round(math.floor((pos_sz * reduce_pct) / step_sz + 1e-9) * step_sz, 8)
            remaining_sz = round(pos_sz - reduce_sz, 8)
            if reduce_sz < step_sz - 1e-12 or remaining_sz < step_sz - 1e-12:
                executed_actions.append(
                    f"[{name}] REDUCE_PARTIAL 跳过：减仓量({reduce_sz:g})或剩余量({remaining_sz:g})低于最小步长({step_sz:g})"
                )
                return
            close_side = "sell" if pos_side == "long" else "buy"
            _exec_pos_side = str(position.get("posSide") or pos_side).lower()
            if _exec_pos_side not in ("long", "short", "net"):
                _exec_pos_side = pos_side
            tr_key = f"{inst_id}_{pos_side}"
            tr_cur = trackers.get(tr_key)
            if not isinstance(tr_cur, dict):
                tr_cur = tracker
                trackers[tr_key] = tr_cur

            from scripts.trader.order_execution import TERMINAL_STATES, order_execution_fields
            from scripts.trader.order_submit import _is_ambiguous_transport_error

            def _probe_reduce(ord_id, cl_ord_id):
                if not callable(getattr(okx_rest, "order_details", None)):
                    return None
                try:
                    res = okx_rest.order_details(inst_id, ord_id or None, cl_ord_id=cl_ord_id)
                except TypeError:
                    res = okx_rest.order_details(inst_id, ord_id) if ord_id else None
                return res if isinstance(res, dict) else None

            def _parse_reduce(row):
                if not isinstance(row, dict):
                    return {}
                parsed = order_execution_fields(row)
                if "filled_sz" not in parsed:
                    raw_af = safe_float(row.get("accFillSz") or row.get("filledSize"), 0.0)
                    if raw_af > 0:
                        parsed["filled_sz"] = raw_af
                return parsed

            def _finalize_reduce(filled_sz: float, *, from_pending: bool = False) -> None:
                final_red = round(max(0.0, filled_sz), 8)
                final_rem = round(max(0.0, pos_sz - final_red), 8)
                tr_cur.pop("pending_reduce", None)
                tr_cur["reduced_count"] = int(tr_cur.get("reduced_count") or 0) + 1
                tr_cur["last_reduce_at"] = timestamp_full
                tr_cur["entry_sz"] = final_rem
                tr_cur["currentSz"] = final_rem
                executed_actions.append(
                    f"[{name}] 检测到上轮部分减仓已成交(减 {final_red:g}, 余 {final_rem:g})，已同步持仓并跳过重复减仓"
                    if from_pending
                    else f"[{name}] AI部分减仓 {reduce_pct*100:.0f}% (减 {final_red:g}, 余 {final_rem:g}) ({pos_venue.upper()}): {reason}"
                )
                if not (callable(ensure_cloud_position_protection) and final_rem > 0):
                    return
                _tp_val = float(tr_cur.get("takeProfitPx") or 0.0)
                _sl_val = float(tr_cur.get("trailingStopPx") or tr_cur.get("initialStopPx") or 0.0)
                if _sl_val <= 0:
                    return
                try:
                    if hasattr(okx_rest, "pending_algo_orders") and hasattr(okx_rest, "place_algo_oco"):
                        try:
                            _raw_algos = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco") or []
                        except TypeError:
                            _raw_algos = okx_rest.pending_algo_orders(inst_id) or []
                        _old_algos = [
                            o for o in _raw_algos
                            if isinstance(o, dict) and str(o.get("posSide", "net")).lower() in {pos_side, "net"} and o.get("algoId")
                        ]
                        if any(safe_float(o.get("sz"), 0.0) > final_rem + 1e-9 for o in _old_algos):
                            from astra_backend.execution.sizing import format_decimal_plain
                            _c_side = "sell" if pos_side == "long" else "buy"
                            _rep = okx_rest.place_algo_oco(
                                inst_id, _c_side, format_decimal_plain(final_rem),
                                pos_side=("net" if str(position.get("posSide") or "").lower() == "net" else pos_side),
                                td_mode=str(position.get("mgnMode") or "cross"),
                                tp_trigger_px=(_tp_val if _tp_val > 0 else None),
                                tp_ord_px=("-1" if _tp_val > 0 else None),
                                sl_trigger_px=_sl_val, sl_ord_px="-1", reduce_only=True, cxl_on_close_pos=True,
                            )
                            _rep_ids = {str(r.get("algoId") or "") for r in (_rep or []) if isinstance(r, dict) and r.get("algoId")}
                            _old_ids = [str(o["algoId"]) for o in _old_algos if str(o["algoId"]) not in _rep_ids]
                            if _rep_ids and _old_ids and hasattr(okx_rest, "cancel_algo_orders"):
                                okx_rest.cancel_algo_orders(_old_ids[:10], inst_id=inst_id)
                    ensure_cloud_position_protection(
                        inst_id, pos_side, final_rem, _tp_val, _sl_val, split_enabled=False, reconcile_stop=True,
                    )
                except Exception as prot_exc:
                    executed_actions.append(f"[{name}] 部分减仓后云端保护重同步告警: {prot_exc}")

            _pending_red = tr_cur.get("pending_reduce")
            if isinstance(_pending_red, dict) and _pending_red.get("cl_ord_id"):
                _prev_cid = str(_pending_red.get("cl_ord_id") or "")
                _prev_oid = str(_pending_red.get("ord_id") or "")
                try:
                    _probe = _probe_reduce(_prev_oid or None, _prev_cid)
                except Exception as _pr_exc:
                    _logger.debug("REDUCE_PARTIAL pending probe failed for %s/%s: %s", inst_id, _prev_cid, _pr_exc)
                    executed_actions.append(f"[{name}] 上轮部分减仓状态核实异常(clOrdId={_prev_cid})，保留单号不重复下单")
                    return
                if not isinstance(_probe, dict):
                    executed_actions.append(f"[{name}] 上轮部分减仓状态未确认(clOrdId={_prev_cid})，保留单号不重复下单")
                    return
                if _probe.get("ordId") or _probe.get("orderId"):
                    _pending_red["ord_id"] = str(_probe.get("ordId") or _probe.get("orderId"))
                _p_state = _parse_reduce(_probe)
                _p_filled = float(_p_state.get("filled_sz") or 0.0)
                if _p_filled > 0 and (_p_state.get("state") in TERMINAL_STATES or not _p_state.get("state")):
                    _finalize_reduce(_p_filled, from_pending=True)
                    return
                if _p_state.get("state") in TERMINAL_STATES and _p_filled <= 0:
                    tr_cur.pop("pending_reduce", None)
                    executed_actions.append(f"[{name}] 上轮部分减仓已终结未成交(clOrdId={_prev_cid})，清理未决标记")
                else:
                    executed_actions.append(f"[{name}] 上轮部分减仓状态未决(clOrdId={_prev_cid})，暂不重复减仓")
                    return

            import uuid as _uuid
            _red_nonce = _uuid.uuid4().hex[:16]
            reduce_cid = f"t-rp{_red_nonce}" if pos_venue == "gate" else f"RP{_red_nonce}"
            _exec_mgn_mode = str(position.get("mgnMode") or "cross")
            tr_cur["pending_reduce"] = {"cl_ord_id": reduce_cid, "requested_sz": reduce_sz, "ts": time.time()}
            try:
                red_resp = okx_rest.place_order(
                    inst_id, close_side, f"{reduce_sz:g}", pos_side=_exec_pos_side,
                    td_mode=_exec_mgn_mode, ord_type="market", reduce_only=True, cl_ord_id=reduce_cid,
                )
            except TypeError:
                red_resp = okx_rest.place_order(
                    inst_id, close_side, f"{reduce_sz:g}", pos_side=_exec_pos_side,
                    td_mode=_exec_mgn_mode, ord_type="market", reduce_only=True,
                )
            except Exception as red_exc:
                if not _is_ambiguous_transport_error(red_exc):
                    tr_cur.pop("pending_reduce", None)
                executed_actions.append(f"[{name}] AI部分减仓失败，仓位保持不变: {red_exc}")
                return
            _red_rows = [red_resp] if isinstance(red_resp, dict) else (red_resp if isinstance(red_resp, list) else [])
            _red_ord_id, _confirmed = "", {}
            for _rr in _red_rows:
                if isinstance(_rr, dict):
                    _sc = _rr.get("sCode")
                    if _sc not in (None, "", "0", 0):
                        tr_cur.pop("pending_reduce", None)
                        executed_actions.append(f"[{name}] AI部分减仓被拒(sCode={_sc})，仓位保持不变")
                        return
                    _red_ord_id = str(_rr.get("ordId") or _rr.get("orderId") or "")
                    if _red_ord_id and isinstance(tr_cur.get("pending_reduce"), dict):
                        tr_cur["pending_reduce"]["ord_id"] = _red_ord_id
                    _confirmed = _parse_reduce(_rr)
                    break

            _has_od = callable(getattr(okx_rest, "order_details", None))
            if _has_od and (_confirmed.get("state") not in TERMINAL_STATES or "filled_sz" not in _confirmed):
                try:
                    _od_res = _probe_reduce(_red_ord_id or None, reduce_cid)
                    if isinstance(_od_res, dict):
                        if _od_res.get("ordId") or _od_res.get("orderId"):
                            tr_cur["pending_reduce"]["ord_id"] = str(_od_res.get("ordId") or _od_res.get("orderId"))
                        _confirmed = _parse_reduce(_od_res)
                except Exception as _od_exc:
                    _logger.debug("REDUCE_PARTIAL order_details failed for %s/%s: %s", inst_id, _red_ord_id or reduce_cid, _od_exc)

            _c_state, _c_filled = _confirmed.get("state"), float(_confirmed.get("filled_sz") or 0.0)
            if _c_filled > 0 and (_c_state in TERMINAL_STATES or not _c_state):
                _finalize_reduce(_c_filled)
            elif _c_state in TERMINAL_STATES and _c_filled <= 0:
                tr_cur.pop("pending_reduce", None)
                executed_actions.append(f"[{name}] AI部分减仓未成交已终结(state={_c_state})，仓位与保护单保持不变")
            elif not _has_od:
                _finalize_reduce(_c_filled if _c_filled > 0 else reduce_sz)
            else:
                executed_actions.append(f"[{name}] AI部分减仓已提交(clOrdId={reduce_cid})，成交尚未确认，保留单号待下轮核实")

        def _apply_sl_update() -> None:
            new_sl = float(instruction.get("suggested_sl_price", 0) or 0)
            try:
                from scripts.trader.brackets import align_protection_price, instrument_price_tick
                _sl_tick = float(instrument_price_tick(inst_id) or 0.0)
                if new_sl > 0 and _sl_tick > 0:
                    new_sl = float(align_protection_price(new_sl, _sl_tick, is_long=(pos_side == "long")))
            except Exception as _tick_exc:
                _logger.debug("UPDATE_SL tick alignment skipped for %s: %s", inst_id, _tick_exc)
            _sl_tr = trackers.get(f"{inst_id}_{pos_side}") or {}
            _pos_for_sl = {
                **position,
                "posSide": pos_side,
                "markPx": current_px,
                "trailingStopPx": _sl_tr.get("trailingStopPx"),
                "initialStopPx": _sl_tr.get("initialStopPx"),
                "atr_1h": position.get("atr_1h") or _sl_tr.get("real_entry_atr") or _sl_tr.get("atr_1h"),
            }
            try:
                tightens_risk = ai_tightens_stop(
                    instruction, _pos_for_sl, min_profit_atr=0.80, safe_buffer_atr=0.45,
                    allow_early_reduce=verified_risk,
                )
            except TypeError:
                tightens_risk = ai_tightens_stop(instruction, _pos_for_sl)

            if not tightens_risk:
                executed_actions.append(f"[{name}] 浮盈空间不足或与现价缓冲过近({current_px} vs 拟调SL {new_sl})，拒绝过早收紧止损")
                return

            amend_ok = False
            old_sl = 0.0
            try:
                try:
                    algo_orders = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco")
                except TypeError:
                    algo_orders = okx_rest.pending_algo_orders(inst_id)
            except Exception as exc:
                executed_actions.append(f"[{name}] 云端止损收紧失败，原保护单保持不变（查询异常：{exc}）")
                return
            live_algos = [o for o in algo_orders
                          if str(o.get("state", "")).lower() in {"live", "effective"}
                          and str(o.get("posSide", "net")).lower() in {pos_side, "net"}
                          and o.get("slTriggerPx")]
            if not live_algos:
                executed_actions.append(f"[{name}] 未找到真实云端止损单，无法更新")
                return
            old_sl = safe_float(live_algos[0].get("slTriggerPx"))
            sign = 1 if pos_side == "long" else -1
            stop_prices = [safe_float(leg.get("slTriggerPx")) for leg in live_algos]
            if any(sl <= 0 or sign * (new_sl - sl) < 0 for sl in stop_prices):
                executed_actions.append(f"[{name}] 拒绝放宽交易所已确认的止损")
                return
            failed_legs = []
            replaced_ids = []
            for _leg in live_algos:
                try:
                    old_aid = str(_leg["algoId"])
                    amend_res = okx_rest.amend_algo_sl(_leg["algoId"], new_sl, inst_id=inst_id, new_sl_ord_px="-1")
                    _rows = [amend_res] if isinstance(amend_res, dict) else (amend_res if isinstance(amend_res, list) else [])
                    for _r in _rows:
                        if isinstance(_r, dict) and _r.get("algoId"):
                            _nid = str(_r["algoId"]).strip()
                            if _nid and _nid != old_aid:
                                replaced_ids.append((old_aid, _nid))
                except Exception:
                    failed_legs.append(str(_leg.get("algoId") or ""))
            amend_ok = not failed_legs

            if replaced_ids:
                tracker = trackers.get(f"{inst_id}_{pos_side}")
                if tracker and isinstance(tracker.get("leg_algo_ids"), dict):
                    from scripts.trader.cloud_protection import _remap_leg_algo_ids
                    for old_aid, new_aid in replaced_ids:
                        _remap_leg_algo_ids(tracker["leg_algo_ids"], old_aid, new_aid)

            if amend_ok:
                executed_actions.append(f"[{name}] 云端止损收紧至 {new_sl} ({pos_venue.upper()}): {reason}")
                tracker = trackers.get(f"{inst_id}_{pos_side}")
                if tracker:
                    tracker["trailingStopPx"] = new_sl
                try:
                    from qq_notifier import notify_sl_updated
                    notify_sl_updated(name, pos_side, old_sl, new_sl, reason, venue=pos_venue)
                except Exception as notify_exc:
                    _logger.warning("Failed to send SL update notification for %s: %s", name, notify_exc)
            else:
                executed_actions.append(f"[{name}] 云端止损更新失败，原保护单保持不变")

        def _apply_tp_update() -> None:
            tracker = trackers.get(f"{inst_id}_{pos_side}")
            if tracker is None:
                executed_actions.append(f"[{name}] UPDATE_TP 未执行：无持仓跟踪器（无法确定 TP1 与阶段）")
                return
            _is_long = "long" in str(pos_side).lower()
            _phase = int(tracker.get("scale_out_phase", 0) or 0)
            new_tp1 = float(instruction.get("suggested_tp1_price", 0) or 0)
            new_tp2 = float(instruction.get("suggested_tp2_price", 0) or 0)
            if new_tp1 <= 0 and new_tp2 <= 0:
                executed_actions.append(f"[{name}] UPDATE_TP 未执行：未提供任何有效止盈价")
                return
            if _phase >= 1 and new_tp1 > 0:
                executed_actions.append(f"[{name}] UPDATE_TP：分批已完成，忽略 tp1（只允许调整 tp2）")
                new_tp1 = 0.0
            _tp2_effective = new_tp2 or float(tracker.get("takeProfitPx") or 0.0)
            _geom_msg = ""
            if new_tp2 > 0:
                if (_is_long and new_tp2 <= current_px) or (not _is_long and new_tp2 >= current_px):
                    _geom_msg = f"tp2 {new_tp2:g} 已在现价 {current_px:g} 的到达侧（应改用 CLOSE_MARKET）"
            if not _geom_msg and new_tp1 > 0:
                from scripts.trader.tp1 import tp1_geometry_ok
                if not tp1_geometry_ok(new_tp1, _tp2_effective, current_px, _is_long):
                    _geom_msg = (f"tp1 {new_tp1:g} 与 现价 {current_px:g}/tp2 {_tp2_effective:g} "
                                 f"几何不合法（须 现价{'<' if _is_long else '>'}tp1"
                                 f"{'<' if _is_long else '>'}tp2）")
            if _geom_msg:
                executed_actions.append(f"[{name}] UPDATE_TP 被拒：{_geom_msg}")
                return
            try:
                from scripts.trader.tp_sync import sync_cloud_algo_tp
                _ok, _detail, _applied = sync_cloud_algo_tp(
                    inst_id, pos_side, is_long=_is_long,
                    tp1_px=new_tp1 or None, tp2_px=new_tp2 or None,
                    sl_px=float(tracker.get("trailingStopPx") or 0.0) or None,
                    phase=_phase, leg_algo_ids=tracker.get("leg_algo_ids"),
                    tracker=tracker, okx_rest=okx_rest,
                    atr=float(
                        (position.get("atr") or position.get("atr_1h") or tracker.get("atr_1h") or 0.0)
                        if isinstance(position, dict) else (tracker.get("atr_1h") or 0.0)
                    ),
                    cur_px=current_px, px_prec=int(tracker.get("px_prec", 2) or 2),
                )
            except Exception as exc:
                _ok, _detail, _applied = False, f"异常: {type(exc).__name__}: {exc}", {}
            if _ok:
                _dirs = (tracker.get("last_tp_amend") or {}).get("directions") or {}
                _adverse = any(v == "下调" for v in _dirs.values())
                _flag = "⚠️ 止盈下调" if _adverse else "止盈上移"
                executed_actions.append(
                    f"[{name}] {_flag} ({pos_venue.upper()}): {_detail}｜理由: {reason}")
                try:
                    from qq_notifier import _publish
                    _publish("trade.tp_updated", f"{'⚠️' if _adverse else '🎯'} 【止盈调整】{name}",
                             f"标的: {name}｜方向: {pos_side}\n"
                             f"调整: {_detail}\n"
                             f"当前止盈: TP1={tracker.get('scale_out_tp')} / TP2={tracker.get('takeProfitPx')}\n"
                             f"理由: {reason}",
                             {"instrument": inst_id, "venue": pos_venue, "applied": _applied},
                             priority=80)
                except Exception as notify_exc:
                    _logger.warning("Failed to send TP update notification for %s: %s", name, notify_exc)
            else:
                executed_actions.append(f"[{name}] 止盈调整未生效（原挂单与真源保持不变）: {_detail}")

        if action == "UPDATE_SL":
            _apply_sl_update()
        elif action == "UPDATE_TP":
            _apply_tp_update()
        elif action == "UPDATE_SL_TP":
            _apply_sl_update()
            _apply_tp_update()

    for instruction in payload.get("instructions", []):
        if not isinstance(instruction, dict):
            continue
        _before_len = len(executed_actions)
        _run_instruction(instruction)
        _delta = executed_actions[_before_len:]
        _act = str(instruction.get("action", "HOLD")).upper()
        _iid = str(instruction.get("instId", ""))
        if _iid and _act != "HOLD" and _delta:
            outcome = _classify_pm_outcome(_act, _delta)
            if outcome:
                instruction_outcomes[_iid] = outcome

    _sync_pm_outcomes_to_history(ai_position_management_file, payload, instruction_outcomes)
