"""持仓分批平仓止盈执行引擎（Scale-Out Engine）。

职责：
当持仓浮盈达到设定的门槛（如 1.2x ATR）时，自动市价平仓指定比例（如 50%）锁定现金利润，
同时原子级撤销旧的全量云端 OCO 保护单，换挂剩余仓位的新 OCO 保护单，并将止损价推进至
开仓成本保本位（entry_px + 0.25%），且对当前持仓生命周期加锁互斥金字塔加仓。

防御机制：
1. 最小合约张数与精度防御（pos_sz < 2*minSz 时优雅降级为整仓追踪止盈）；
2. 原生 reduceOnly 市价平仓委托（交易所底层物理杜绝反向开仓）；
3. 云端 OCO 覆盖单超额撤销重置（彻底消除原 100% 止损单残留导致的反向开仓）；
4. 金字塔顺势加仓单向锁（scale_count = 999，互斥锁定，防止边平边加）；
5. 幂等性守卫（scale_out_phase = 1，单次持仓生命周期内仅执行一次）。
"""
from __future__ import annotations

import logging
import math
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

from astra_backend.editions import active_venue as _active_venue
from astra_backend.exchanges.base import canonical_base
from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)
from scripts.trader.cloud_protection import _extract_new_algo_id, sync_cloud_algo_stop
from scripts.trader.order_execution import TERMINAL_STATES, order_execution_fields
from scripts.trader.scenario_exit import fixed_range_exit

try:
    from scripts.risk_constants import (
        SCALE_OUT_ENABLED,
        SCALE_OUT_RATIO,
        SCALE_OUT_TRIGGER_ATR,
    )
except Exception:
    SCALE_OUT_ENABLED = True
    SCALE_OUT_RATIO = 0.50
    SCALE_OUT_TRIGGER_ATR = 1.20


def _size_precision_of(step: float) -> int:
    s = f"{step:.8f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def execute_scale_out_if_eligible(
    f: Dict[str, Any],
    curr_pos: Dict[str, Any],
    trackers: Dict[str, Any],
    timestamp_full: str,
    executed_actions: List[str],
    *,
    okx_rest=None,
    venue_registry=None,
    record_trade=None,
    notify_trade_close=None,
    close_fee=None,
    close_trade_payload=None,
    TAKER_FEE_RATE: float = 0.0005,
    ensure_cloud_position_protection=None,
) -> Tuple[bool, str]:
    """若当前持仓达到分批止盈条件，执行半仓市价平仓、保本移损与云端 OCO 重置。"""
    if not SCALE_OUT_ENABLED:
        return False, "分批止盈未启用"

    if not f or not curr_pos or not f.get("market_data_valid"):
        return False, "行情数据不完整"

    inst_id = str(f.get("instId", ""))
    name = str(f.get("name") or canonical_base(inst_id) or inst_id.split("-")[0])
    cur_px = float(curr_pos.get("markPx") or f.get("price") or 0.0)
    # ⚠️ 单位纪律：`ctVal`/`minSz`/尺寸精度优先取**持仓记录**上挂的值
    # （`curr_pos`），缺失时才回落 `f[...]`（OKX 合约池口径）⇒ OKX 路径逐位不变。
    _pos_ct = curr_pos.get("ctVal")
    _pos_min = curr_pos.get("minSz")
    ct_val = float(_pos_ct if _pos_ct else (f.get("ctVal", 1.0) or 1.0))
    min_sz = float(_pos_min if _pos_min else (f.get("minSz", 0.01) or 0.01))

    pos_sz = abs(float(curr_pos.get("pos", 0.0) or 0.0))
    if pos_sz <= 0:
        return False, "无持仓"

    # 对外文案统一使用保证金与名义额（按各币种合约面值换算），不在文案中输出张数
    _lever = float(curr_pos.get("lever", curr_pos.get("leverage", 0.0)) or 0.0) or 1.0

    def _margin_of(_sz):
        """把原生张数换成该仓的**保证金**（U）。"""
        return round(_sz * ct_val * cur_px / _lever, 2)

    def _notional_of(_sz):
        """把原生张数换成**名义额**（U）——各币种面值不同，这里才是可比的量。"""
        return round(_sz * ct_val * cur_px, 2)

    from astra_backend.execution.sizing import format_decimal_plain

    is_long = "long" in str(curr_pos.get("side", "")).lower()
    pos_side = "long" if is_long else "short"
    raw_pos_side = str(curr_pos.get("posSide") or curr_pos.get("raw_pos_side") or "").strip().lower()
    order_pos_side = "net" if raw_pos_side == "net" else pos_side
    td_mode = str(curr_pos.get("mgnMode") or "cross")
    entry_px = float(curr_pos.get("avgPx", 0.0) or 0.0)
    if entry_px <= 0:
        return False, "持仓均价无效"

    pos_key = f"{inst_id}_{curr_pos.get('side', pos_side)}"
    if pos_key not in trackers:
        return False, "未找到持仓跟踪器"

    t = trackers[pos_key]

    if fixed_range_exit(t):
        return False, "箱体回归仓位按整仓目标退出"
    _exit_policy = str(t.get("strategy_exit_policy") or "").strip().lower()
    _chandelier_blocked = _exit_policy == "chandelier"
    if not _exit_policy:
        _chandelier_blocked = bool(t.get("dual_engine_setup"))
        if not _chandelier_blocked:
            try:
                from scripts.risk_constants import trading_parameter as _tp_param
                _chandelier_blocked = bool(_tp_param("ASTRA_CHANDELIER_4H_EXIT"))
            except Exception as exc:
                _logger.warning("Failed to read ASTRA_CHANDELIER_4H_EXIT setting: %s", exc)
    if _chandelier_blocked:
        return False, "4H吊灯策略禁用TP1分批止盈"

    # 1. 幂等性守卫：若已执行过分批止盈，跳过
    if int(t.get("scale_out_phase", 0) or 0) >= 1:
        return False, "已执行过分批平仓"

    # 1b. 检测交易所侧 TP1 腿是否已成交（持仓张数降至建仓比例以下时直接进入收尾流程）
    px_prec = int(f.get("precision", 2) or 2)
    ratio = max(0.1, min(0.9, float(SCALE_OUT_RATIO or 0.50)))
    try:
        entry_sz = float(t.get("entry_sz") or 0.0)
    except (TypeError, ValueError):
        entry_sz = 0.0
    pending = t.get("scale_out_order")
    if entry_sz <= 0:
        t["entry_sz"] = pos_sz
    elif not pending:
        expected_remaining = entry_sz * (1.0 - ratio)
        # 容差：腿的尺寸按 minSz 向下夹取，实际成交可能比理论值略小。
        if pos_sz <= expected_remaining + max(min_sz * 0.5, entry_sz * 0.001):
            # 防止手动减亏 / REDUCE_PARTIAL 导致持仓量下降被误判为 TP1 成交（并把止损推到现价错侧引发即刻止损）：
            # 仅当价格或极值水位确曾触及盈利侧（或接近 TP1），且当前不在深度亏损侧时才按 TP1 腿成交收尾。
            _tp1_check = float(t.get("scale_out_tp") or 0.0)
            _wm_px = float((t.get("highWaterMark") if is_long else t.get("lowWaterMark")) or 0.0)
            _best_px = max(cur_px, _wm_px) if is_long else (min(cur_px, _wm_px) if _wm_px > 0 else cur_px)
            _reached_tp1 = (
                _tp1_check > 0 and _best_px > 0 and (
                    (_best_px >= _tp1_check * 0.997) if is_long else (_best_px <= _tp1_check * 1.003)
                )
            )
            _in_profit_side = (
                entry_px > 0 and cur_px > 0 and (
                    (cur_px > entry_px) if is_long else (cur_px < entry_px)
                )
            )
            _tp1_leg_filled = False
            if _tp1_check <= 0:
                _tp1_leg_filled = _in_profit_side
            elif _reached_tp1:
                _tp1_leg_filled = True
            elif _in_profit_side and isinstance(t.get("leg_algo_ids"), dict) and t["leg_algo_ids"].get("tp1"):
                # 若曾登记 TP1 算法单 ID，核验它是否已不在挂单列表（且当前仍处于盈利侧）
                try:
                    try:
                        _tp1_algos = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco") or []
                    except TypeError:
                        _tp1_algos = okx_rest.pending_algo_orders(inst_id) or []
                    _live_ids = {
                        str(o.get("algoId") or "")
                        for o in _tp1_algos
                        if isinstance(o, dict) and o.get("algoId")
                    }
                    _tp1_leg_filled = str(t["leg_algo_ids"]["tp1"]) not in _live_ids
                except Exception:
                    _tp1_leg_filled = False
            if _tp1_leg_filled:
                return _finalize_scale_out_after_leg_fill(
                    t, curr_pos=curr_pos, inst_id=inst_id, name=name, is_long=is_long,
                    pos_side=pos_side, entry_px=entry_px, cur_px=cur_px, pos_sz=pos_sz,
                    entry_sz=entry_sz, ratio=ratio, px_prec=px_prec,
                    timestamp_full=timestamp_full, executed_actions=executed_actions,
                    record_trade=record_trade, notify_trade_close=notify_trade_close,
                    close_fee=close_fee, close_trade_payload=close_trade_payload,
                    TAKER_FEE_RATE=TAKER_FEE_RATE,
                    ensure_cloud_position_protection=ensure_cloud_position_protection,
                    okx_rest=okx_rest,
                    ct_val=ct_val,
                    min_sz=min_sz,
                )
            # 非 TP1 触发的减仓（例如手动减亏）：同步更新基准张数，避免误记假盈利与错移保本止损
            t["entry_sz"] = pos_sz

    # 2. 计算或复用已冻结的首批止盈目标价位 TP1（与交易所保护腿保持同源，见 tp1.py）
    from scripts.trader.tp1 import freeze_tp1, format_trigger_text
    tp1_px = freeze_tp1(t, entry_px=entry_px, atr=f.get("atr", 0.0), is_long=is_long,
                        prec=px_prec, multiple=float(SCALE_OUT_TRIGGER_ATR or 1.20),
                        initial_stop_px=t.get("initialStopPx"), tp2_px=t.get("takeProfitPx"))
    if not tp1_px or tp1_px <= 0:
        t["scale_out_tp"] = None
        t["scale_out_phase"] = -1
        return False, "TP2空间不足以拆分TP1"
    trigger_threshold = abs(tp1_px - entry_px)

    # 3. 浮盈判定
    cur_profit_px = (cur_px - entry_px) if is_long else (entry_px - cur_px)
    if not pending and cur_profit_px < trigger_threshold:
        current_desc = str(t.get("stage_desc") or "")
        if not current_desc or "监控中" in current_desc or "TP1" in current_desc:
            gain_pct = abs(tp1_px - entry_px) / entry_px * 100 if entry_px > 0 else 0.0
            t["stage_desc"] = (f"持有中 (首批止盈目标 TP1: {tp1_px:g} · +{gain_pct:.1f}% · "
                               f"达标平{ratio*100:.0f}%保本)")
        return False, "浮盈未达分批止盈门槛"

    # 4. 精度与最小下单量防御
    # 若总持仓不足 2 倍 minSz，无法安全切分为两半，优雅降级。
    # 文案用**最小下单名义**表述（`minSz × 面值 × 现价`）—— 那是跨币种可比的额。
    before_sz = float(pending["before_size"]) if pending else pos_sz
    if before_sz < (2.0 * min_sz - 1e-12):
        msg = (f"[{name}] 持仓名义 {_notional_of(pos_sz):.2f}U 低于分批下限"
               f"（最小下单名义 {_notional_of(min_sz):.2f}U 的 2 倍），自动降级为全仓追踪")
        executed_actions.append(msg)
        t["scale_out_phase"] = -1  # 标记为已评估但不可切分，防止每轮重复提示
        return False, "保证金不足以切分"

    # `ratio` 已在上方（TP1 冻结段）解析，此处直接复用，避免同一函数两处口径。
    raw_close_sz = before_sz * ratio
    sz_prec = _size_precision_of(min_sz)
    close_sz = round(raw_close_sz, sz_prec)
    # 按 minSz 步长向下夹取对齐
    if min_sz > 0:
        close_sz = math.floor(close_sz / min_sz + 1e-9) * min_sz
        close_sz = round(close_sz, sz_prec)

    remaining_sz = round(before_sz - close_sz, sz_prec)
    if close_sz < min_sz or remaining_sz < min_sz:
        msg = (f"[{name}] 计算平仓名义 {_notional_of(close_sz):.2f}U 或剩余名义 "
               f"{_notional_of(remaining_sz):.2f}U 低于最小下单名义 "
               f"{_notional_of(min_sz):.2f}U，降级全仓追踪")
        executed_actions.append(msg)
        t["scale_out_phase"] = -1
        return False, "切片名义不满足最小精度"

    # 4. 执行定向市价平仓（带有 reduceOnly=True）
    close_side = "sell" if is_long else "buy"
    active_venue = _active_venue()
    pos_venue = str(curr_pos.get("venue") or curr_pos.get("exchange") or active_venue).lower()
    
    if pos_venue != active_venue:
        label = active_venue.upper()
        executed_actions.append(
            f"[{name}] 非 {label} 场所({pos_venue})历史持仓，只读跳过分批止盈（不下发任何交易所指令）")
        return False, f"非 {label} 场所({pos_venue})，只读跳过"

    confirmed = {}
    if not pending:
        client_id = f"SO{uuid.uuid4().hex[:24]}"
        pending = {"client_id": client_id, "before_size": before_sz, "created_ts": int(time.time()), "misses": 0}
        t["scale_out_order"] = pending
        try:
            try:
                response = okx_rest.place_order(
                    inst_id, close_side, format_decimal_plain(close_sz), pos_side=order_pos_side, td_mode=td_mode,
                    ord_type="market", reduce_only=True, cl_ord_id=client_id,
                )
            except Exception as _so_exc:
                if pos_venue == "okx" and order_pos_side != "net" and "51000" in str(_so_exc) and "posside" in str(_so_exc).lower():
                    order_pos_side = "net"
                    response = okx_rest.place_order(
                        inst_id, close_side, format_decimal_plain(close_sz), pos_side="net", td_mode=td_mode,
                        ord_type="market", reduce_only=True, cl_ord_id=client_id,
                    )
                else:
                    raise
        except Exception as exc:
            from scripts.trader.order_submit import _is_ambiguous_transport_error

            if not _is_ambiguous_transport_error(exc):
                t.pop("scale_out_order", None)
            executed_actions.append(f"[{name}] ⚠️ 分批止盈市价平仓提交失败: {exc}")
            return False, "平仓提交失败"

        if isinstance(response, dict):
            response = [response]
        for row in response or ():
            if not isinstance(row, dict):
                continue
            if row.get("sCode") not in (None, "", "0", 0):
                t.pop("scale_out_order", None)
                return False, "平仓提交失败"
            if row.get("ordId"):
                pending["order_id"] = str(row["ordId"])
                confirmed = order_execution_fields(row)
                break
    if confirmed.get("state") not in TERMINAL_STATES or "filled_sz" not in confirmed:
        try:
            order = okx_rest.order_details(inst_id, pending.get("order_id"), cl_ord_id=pending["client_id"])
            if isinstance(order, dict):
                if order.get("ordId"):
                    pending["order_id"] = str(order["ordId"])
                confirmed = order_execution_fields(order)
            elif not pending.get("order_id"):
                pending["misses"] = int(pending.get("misses") or 0) + 1
        except Exception as exc:
            if not pending.get("order_id"):
                pending["misses"] = int(pending.get("misses") or 0) + 1
            executed_actions.append(f"[{name}] 分批止盈成交暂无法核实: {exc}")
    if confirmed.get("state") not in TERMINAL_STATES or "filled_sz" not in confirmed:
        # A lookup outage or an empty result cannot prove that a reduce-only order was rejected.
        if not pending.get("order_id") and int(pending.get("misses") or 0) >= 3 and not pending.get("warned"):
            pending["warned"] = True
            executed_actions.append(f"[{name}] 分批止盈订单状态未知，暂停重复提交，请核对交易所成交记录")
        return False, "分批止盈成交待确认"

    t.pop("scale_out_order", None)
    close_sz = confirmed["filled_sz"]
    if close_sz <= 0:
        return False, "分批止盈单未成交"
    ratio = close_sz / before_sz
    remaining_sz = round(max(0.0, before_sz - close_sz), sz_prec)
    exit_px = confirmed.get("fill_px", cur_px)

    # Keep the live bracket until the venue accepts its replacement.
    old_algo_ids = []
    if remaining_sz > 0:
        try:
            try:
                pending_algos = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco")
            except TypeError:
                pending_algos = okx_rest.pending_algo_orders(inst_id)
            old_algo_ids = [
                str(o.get("algoId") or "")
                for o in pending_algos
                if str(o.get("posSide", "net")).lower() in (pos_side, "net")
                and (o.get("algoId") or "")
            ]
        except Exception as cxl_exc:
            _out_log.warning("[Scale-Out] 读取 %s 旧OCO异常: %s", inst_id, cxl_exc)

    # 6. 计算单调保本锁利止损线并为剩余仓位重建云端 OCO（绝不回退已上移的 trailingStopPx，且先核验现价安全侧再发单）
    _init_sl_so = float(t.get("initialStopPx") or 0.0)
    _cur_trail_so = float(t.get("trailingStopPx") or 0.0)
    _r_dist_so = abs(entry_px - _init_sl_so) if (_init_sl_so > 0 and entry_px > 0) else 0.0
    breakeven_cushion = max(0.0030 * entry_px, 0.20 * _r_dist_so)
    raw_be_sl = round((entry_px + breakeven_cushion) if is_long else (entry_px - breakeven_cushion), px_prec)
    if _cur_trail_so > 0:
        breakeven_sl = max(raw_be_sl, _cur_trail_so) if is_long else min(raw_be_sl, _cur_trail_so)
    else:
        breakeven_sl = raw_be_sl
    safe_breakeven = (cur_px <= 0) or ((breakeven_sl < cur_px) if is_long else (breakeven_sl > cur_px))
    _fallback_sl = _cur_trail_so if (_cur_trail_so > 0 and (cur_px <= 0 or ((_cur_trail_so < cur_px) if is_long else (_cur_trail_so > cur_px)))) else _init_sl_so
    effective_sl_to_place = breakeven_sl if safe_breakeven else _fallback_sl
    take_profit_px = float(t.get("takeProfitPx", 0.0) or 0.0)

    new_protection_placed = False
    if old_algo_ids and effective_sl_to_place > 0:
        if take_profit_px > 0 and hasattr(okx_rest, "place_algo_oco"):
            try:
                replacement = okx_rest.place_algo_oco(
                    inst_id, close_side, format_decimal_plain(remaining_sz), pos_side=order_pos_side, td_mode=td_mode,
                    tp_trigger_px=take_profit_px, tp_ord_px="-1",
                    sl_trigger_px=effective_sl_to_place, sl_ord_px="-1",
                    reduce_only=True, cxl_on_close_pos=True,
                )
                new_id = _extract_new_algo_id(replacement, "")
                previous = {part for old_id in old_algo_ids for part in old_id.split("|")}
                new_protection_placed = bool(new_id and previous.isdisjoint(new_id.split("|")))
            except Exception as rep_exc:
                _out_log.warning("[Scale-Out] 预置 %s 新保护单异常（暂保留旧保护单）: %s", inst_id, rep_exc)
        if new_protection_placed:
            try:
                okx_rest.cancel_algo_orders(old_algo_ids[:10], inst_id=inst_id)
            except Exception as cxl_exc:
                _out_log.warning("[Scale-Out] 清理 %s 旧OCO异常: %s", inst_id, cxl_exc)

    if remaining_sz > 0 and effective_sl_to_place > 0 and safe_breakeven and (take_profit_px <= 0 or (old_algo_ids and not new_protection_placed)):
        # Existing SL-only orders and venues that reject a duplicate bracket can be
        # tightened in place. Their original protection is retained on failure.
        try:
            stops = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco")
            sync_cloud_algo_stop(
                inst_id, pos_side, effective_sl_to_place, okx_rest=okx_rest,
                orders=stops, tracker=t, tighten_only=True,
            )
        except Exception as exc:
            _out_log.warning("[Scale-Out] %s 保本止损更新异常: %s", inst_id, exc)

    # 7. 先推进本地分批状态机（防止下方余仓保护误重新拆双腿）
    t["scale_out_phase"] = 1
    t["scale_out_tp"] = None
    t["currentSz"] = remaining_sz
    # Only promote trailingStopPx to breakeven_sl when on the safe side of cur_px (prevents instant same-cycle hard-stop liquidation).
    if safe_breakeven:
        t["trailingStopPx"] = breakeven_sl
    t["scale_count"] = 999  # 永久互斥锁定金字塔加仓
    t["stage_desc"] = (f"已分批止盈{ratio*100:.0f}% (余仓保证金 ~{_margin_of(remaining_sz):.2f}U"
                       f" · 保本止损 {effective_sl_to_place})")

    if remaining_sz > 0 and effective_sl_to_place > 0 and ensure_cloud_position_protection:
        try:
            ensure_cloud_position_protection(
                inst_id, pos_side, remaining_sz, take_profit_px, effective_sl_to_place, px_prec=px_prec
            )
        except Exception as oco_exc:
            _out_log.warning("[Scale-Out] 剩余仓位云端保护更新异常: %s", oco_exc)

    # 8. 记录平仓台账与通知
    realized_pnl = close_sz * ct_val * (exit_px - entry_px if is_long else entry_px - exit_px)
    fee_val = close_fee(close_sz, ct_val, exit_px, TAKER_FEE_RATE) if close_fee else (close_sz * ct_val * exit_px * TAKER_FEE_RATE)

    # 门槛文案用**百分比**（旧写法 `+{:.2f}` 对 ARB 这类低价标的恒显示 +0.00，人看不懂）。
    msg_action = (f"[{name}] 🎯 达到首批止盈门槛({format_trigger_text(trigger_threshold, entry_px)})，已市价平仓 "
                  f"{ratio*100:.0f}% (保证金 {_margin_of(close_sz):.2f}U)，锁定盈利 "
                  f"+{realized_pnl:.2f}U；余仓保证金 ~{_margin_of(remaining_sz):.2f}U "
                  f"推进至保本位 {breakeven_sl}")
    executed_actions.append(msg_action)

    _append_scale_out_event({
        "ts": timestamp_full, "instId": inst_id, "name": name,
        "side": "long" if is_long else "short", "mode": "software",
        "ratio": ratio, "entry_sz": float(t.get("entry_sz") or pos_sz),
        "close_sz": close_sz, "remaining_sz": remaining_sz,
        "entry_px": entry_px, "exit_px": exit_px, "tp1_px": tp1_px,
        "realized_pnl": round(realized_pnl, 4), "fee": round(fee_val, 4),
        "breakeven_sl": breakeven_sl, "venue": pos_venue,
    })

    if record_trade and close_trade_payload:
        record_trade(close_trade_payload(
            is_long=is_long,
            timestamp_full=timestamp_full,
            name=name,
            action_type="分批止盈",
            side_suffix=f"首批平仓{ratio*100:.0f}%",
            pos_sz=close_sz,
            cur_px=exit_px,
            fee=fee_val,
            pnl=realized_pnl,
            remark=f"浮盈达到 {trigger_threshold:.2f} 触发首批止盈，锁定现金利润，余仓移损保本",
        ))

    # 成交盈亏通知统一由台账同步链路发送，此处保留 notify_trade_close 形参以兼容调用契约
    _ = notify_trade_close

    return True, "首批分批平仓成功"


#: 分批止盈事件流水文件路径（模块级常量，支持测试隔离替换）。
SCALE_OUT_EVENTS_FILE = Path(__file__).resolve().parents[2] / "data" / "scale_out_events.jsonl"
#: 生产落点快照（**不随 patch 变化**）：测试防御要拿它比对，否则"patch 到临时目录"
#: 会被自己判成"仍在写生产"而拒绝。
_PRODUCTION_EVENTS_FILE = SCALE_OUT_EVENTS_FILE


def _append_scale_out_event(record: Dict[str, Any]) -> bool:
    """将分批止盈事件追加写入 `SCALE_OUT_EVENTS_FILE`（只追加，失败仅记录告警）。"""
    try:
        import json as _json
        path = Path(SCALE_OUT_EVENTS_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception as exc:                      # 观测失败绝不影响钱路
        _out_log.warning("[Scale-Out] 事件流水写入失败（不影响交易）: %s", exc)
        return False


def _finalize_scale_out_after_leg_fill(
    t: Dict[str, Any], *, curr_pos: Dict[str, Any], inst_id: str, name: str, is_long: bool,
    pos_side: str, entry_px: float, cur_px: float, pos_sz: float, entry_sz: float,
    ratio: float, px_prec: int, timestamp_full: str, executed_actions: List[str],
    record_trade, notify_trade_close, close_fee, close_trade_payload,
    TAKER_FEE_RATE: float, ensure_cloud_position_protection, okx_rest,
    ct_val: float, min_sz: float = 0.01,
) -> Tuple[bool, str]:
    """交易所侧 TP1 腿已成交后的收尾流程（保本移损、余仓保护、台账记录与事件流水写入）。

    `ct_val` 须由调用方按合约规格传入，禁止回退使用 `curr_pos.get("ctVal")`。
    """
    tp1_px = float(t.get("scale_out_tp") or 0.0)
    # 尺寸精度按 min_sz 派生，绝不用价格精度 px_prec（BTC tickSz=0.1 精度为 1，会把 0.015 张抹成 0）
    sz_prec = _size_precision_of(min_sz)
    close_sz = round(entry_sz * ratio, sz_prec)
    if min_sz > 0:
        close_sz = math.floor(close_sz / min_sz + 1e-9) * min_sz
        close_sz = round(close_sz, sz_prec)
    if close_sz <= 0:
        close_sz = max(entry_sz - pos_sz, 0.0)
        close_sz = round(close_sz, sz_prec)
    _cv = float(ct_val or 0.0)
    if _cv <= 0:
        # 读不到 ≠ 没有：不静默用 1.0 假装正确，先吼一声再按 1.0 兜底继续。
        # 状态机（保本移损/余仓保护）必须照做 —— 上报口径的问题不得让钱路停摆。
        _out_log.warning(
            "[Scale-Out] warn %s 合约面值不可判定（持仓与合约池都没有 ctVal） ⇒ 金额口径按 1.0 兜底，上报数字可能失真",
            name,
        )
        _cv = 1.0
    _lever = float(curr_pos.get("lever", curr_pos.get("leverage", 0.0)) or 0.0) or 1.0
    # 腿的成交价用 TP1 触发价近似（真实成交价由 OKX 匹配引擎决定，差异在 tick 级）。
    exit_px = tp1_px if tp1_px > 0 else cur_px
    realized_pnl = close_sz * _cv * ((exit_px - entry_px) if is_long else (entry_px - exit_px))
    fee_val = (close_fee(close_sz, _cv, exit_px, TAKER_FEE_RATE) if close_fee
               else close_sz * _cv * exit_px * TAKER_FEE_RATE)

    from astra_backend.execution.sizing import format_decimal_plain

    _init_sl_leg = float(t.get("initialStopPx") or 0.0)
    _cur_trail_leg = float(t.get("trailingStopPx") or 0.0)
    _r_dist_leg = abs(entry_px - _init_sl_leg) if (_init_sl_leg > 0 and entry_px > 0) else 0.0
    breakeven_cushion = max(0.0030 * entry_px, 0.20 * _r_dist_leg)
    raw_be_leg = round((entry_px + breakeven_cushion) if is_long else (entry_px - breakeven_cushion), px_prec)
    breakeven_sl = (max(raw_be_leg, _cur_trail_leg) if is_long else min(raw_be_leg, _cur_trail_leg)) if _cur_trail_leg > 0 else raw_be_leg
    # 严禁将保本止损移到现价错侧（多单 sl >= cur_px 或空单 sl <= cur_px 会立刻市价止损）
    _sl_safe_side = cur_px <= 0 or ((breakeven_sl < cur_px) if is_long else (breakeven_sl > cur_px))
    effective_sl = breakeven_sl if _sl_safe_side else float(t.get("trailingStopPx") or t.get("initialStopPx") or breakeven_sl)
    take_profit_px = float(t.get("takeProfitPx", 0.0) or 0.0)
    t["scale_out_phase"] = 1
    t["scale_out_tp"] = None
    t["currentSz"] = pos_sz
    if _sl_safe_side:
        t["trailingStopPx"] = breakeven_sl
    t["scale_count"] = 999
    t["stage_desc"] = (f"已分批止盈{ratio*100:.0f}% (交易所侧腿成交 · 余仓保证金 "
                       f"~{round(pos_sz * _cv * cur_px / _lever, 2)}U · 保本止损 {breakeven_sl})")

    # 非原生 OCO 场所（如 Binance/Gate）在 TP1 腿成交后，其配对 SL1 腿可能残留形成超额多条 SL；
    # 先为余仓挂新单腿保护再清理全部旧腿，杜绝并发多条 SL 同毫秒触发拆单。
    old_leg_algo_ids: List[str] = []
    if okx_rest and hasattr(okx_rest, "pending_algo_orders"):
        try:
            try:
                _existing_algos = okx_rest.pending_algo_orders(inst_id, ord_type="conditional,oco") or []
            except TypeError:
                _existing_algos = okx_rest.pending_algo_orders(inst_id) or []
            old_leg_algo_ids = [
                str(o.get("algoId") or "")
                for o in _existing_algos
                if isinstance(o, dict)
                and str(o.get("posSide", "net")).lower() in (pos_side, "net")
                and o.get("algoId")
            ]
        except Exception:
            old_leg_algo_ids = []

    _replaced_cleanly = False
    if okx_rest and take_profit_px > 0 and len(old_leg_algo_ids) > 1 and hasattr(okx_rest, "place_algo_oco"):
        try:
            close_side = "sell" if is_long else "buy"
            _leg_pos_side = "net" if str(curr_pos.get("posSide") or "").strip().lower() == "net" else pos_side
            replacement = okx_rest.place_algo_oco(
                inst_id, close_side, format_decimal_plain(pos_sz), pos_side=_leg_pos_side, td_mode=str(curr_pos.get("mgnMode") or "cross"),
                tp_trigger_px=take_profit_px, tp_ord_px="-1",
                sl_trigger_px=effective_sl, sl_ord_px="-1",
                reduce_only=True, cxl_on_close_pos=True,
            )
            new_id = _extract_new_algo_id(replacement, "")
            prev_parts = {part for oid in old_leg_algo_ids for part in oid.split("|")}
            if new_id and prev_parts.isdisjoint(new_id.split("|")):
                _replaced_cleanly = True
                try:
                    okx_rest.cancel_algo_orders(old_leg_algo_ids[:10], inst_id=inst_id)
                except Exception as cxl_exc:
                    _out_log.warning("[Scale-Out] 清理 %s 残留旧腿异常: %s", inst_id, cxl_exc)
        except Exception as rep_exc:
            _out_log.warning("[Scale-Out] 腿成交后单腿重建保护异常（回落原路径）: %s", rep_exc)

    if not _replaced_cleanly and ensure_cloud_position_protection and take_profit_px > 0:
        try:
            ensure_cloud_position_protection(inst_id, pos_side, pos_sz, take_profit_px, effective_sl, px_prec=px_prec)
        except Exception as exc:
            _out_log.warning("[Scale-Out] 腿成交后云端保护更新异常: %s", exc)

    # 余仓止损同步：仅在安全侧时将止损触发价同步推进至保本位
    if not _replaced_cleanly and okx_rest and _sl_safe_side:
        try:
            from scripts.trader.cloud_protection import sync_cloud_algo_stop
            sync_cloud_algo_stop(
                inst_id, pos_side, breakeven_sl,
                reason="首批止盈后余仓移损保本", okx_rest=okx_rest, tracker=t,
            )
        except Exception as sync_exc:
            _out_log.warning("[Scale-Out] 腿成交后余仓云端保本止损修改异常: %s", sync_exc)

    msg = (f"[{name}] 🎯 首批止盈腿已在交易所成交（{ratio*100:.0f}% · 约 "
           f"{close_sz:g} 张），锁定盈利 +{realized_pnl:.2f}U；"
           f"余仓保本止损推进至 {breakeven_sl}")
    executed_actions.append(msg)

    _append_scale_out_event({
        "ts": timestamp_full, "instId": inst_id, "name": name,
        "side": "long" if is_long else "short", "mode": "exchange_leg",
        "ratio": ratio, "entry_sz": entry_sz, "close_sz": close_sz, "remaining_sz": pos_sz,
        "entry_px": entry_px, "exit_px": exit_px, "tp1_px": tp1_px,
        "realized_pnl": round(realized_pnl, 4), "fee": round(fee_val, 4),
        "breakeven_sl": breakeven_sl,
        "venue": str(curr_pos.get("venue") or curr_pos.get("exchange") or _active_venue()).lower(),
    })

    if record_trade and close_trade_payload:
        record_trade(close_trade_payload(
            is_long=is_long,
            timestamp_full=timestamp_full,
            name=name,
            action_type="分批止盈",
            side_suffix="首批平仓（交易所侧腿）",
            pos_sz=close_sz,
            cur_px=exit_px,
            fee=fee_val,
            pnl=realized_pnl,
            remark=(f"TP1={tp1_px:g} 由交易所侧算法腿瞬时成交（非 15 分钟巡检平仓），"
                    f"余仓保本止损 {breakeven_sl}"),
        ))

    # 成交盈亏通知统一由台账同步链路发送，此处保留 notify_trade_close 形参以兼容调用契约
    _ = notify_trade_close

    return True, "首批止盈腿已成交，收尾完成"


def run_scale_out_pre_exit(
    f: Dict[str, Any],
    curr_pos: Any,
    trackers: Dict[str, Any],
    timestamp_full: str,
    executed_actions: List[str],
    *,
    okx_rest: Any,
    venue_registry: Any,
    record_trade: Any,
    notify_trade_close: Any,
    close_fee: Any,
    close_trade_payload: Any,
    taker_fee_rate: float,
    ensure_cloud_position_protection: Any,
) -> Any:
    """Execute staged scale-out pre-check and return updated ``curr_pos`` copy when scaled."""
    try:
        so_result = execute_scale_out_if_eligible(
            f,
            curr_pos,
            trackers,
            timestamp_full,
            executed_actions,
            okx_rest=okx_rest,
            venue_registry=venue_registry,
            record_trade=record_trade,
            notify_trade_close=notify_trade_close,
            close_fee=close_fee,
            close_trade_payload=close_trade_payload,
            TAKER_FEE_RATE=taker_fee_rate,
            ensure_cloud_position_protection=ensure_cloud_position_protection,
        )
        so_scaled = (
            isinstance(so_result, tuple) and len(so_result) >= 1 and bool(so_result[0])
        ) or (isinstance(so_result, dict) and bool(so_result.get("scaled")))
        if so_scaled and isinstance(curr_pos, dict):
            pos_key = f"{f.get('instId', '')}_{curr_pos.get('side', '')}"
            rem_sz = (
                so_result.get("remaining_sz")
                if isinstance(so_result, dict)
                else (trackers or {}).get(pos_key, {}).get("currentSz")
            )
            if rem_sz is not None:
                curr_pos = dict(curr_pos)
                curr_pos["pos"] = str(rem_sz)
    except Exception as so_err:
        _out_log.warning("[Scale-Out] 分批止盈判定跳过: %s", so_err)
    return curr_pos
