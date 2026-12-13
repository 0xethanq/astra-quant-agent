"""OKX 平仓历史记录到台账交易结构的逐行转换。

处理 `reset_time` 过滤、允许标的过滤、保证金反推兜底、`exit_type` 强平识别、
平仓单原因匹配与同 `posId` 往返去重键生成；输入依赖均通过参数注入以保持调用期绑定。
"""

from astra_backend.time_utils import BJ_TZ as _BJ_TZ, parse_instant


def _is_before_reset(close_time: str, reset_time: str, tz_bj=None) -> bool:
    c_dt = parse_instant(close_time, naive_tz=tz_bj or _BJ_TZ)
    r_dt = parse_instant(reset_time)
    if c_dt is not None and r_dt is not None:
        return c_dt < r_dt
    return str(close_time or "") < str(reset_time or "")


def build_okx_trade(*, h, reset_time, allowed, close_orders, env, tz_bj, id_suffix,
                    datetime, get_ct_val):
    """把一行 OKX 平仓历史翻成台账记录；不该收录时返回 `None`。

    `id_suffix` 形如 `"_1757850000"` 或 `"_1757850000#1"`（同 posId 同开仓时刻
    的第 2 笔起带 `#n`），由调用方依据跨行状态算出。
    """
    c_ts = int(h.get("cTime", 0) or 0) / 1000.0
    u_ts = int(h.get("uTime", 0) or 0) / 1000.0
    open_time = datetime.datetime.fromtimestamp(c_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if c_ts > 0 else "--"
    close_time = datetime.datetime.fromtimestamp(u_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if u_ts > 0 else "--"

    if _is_before_reset(close_time, reset_time, tz_bj):
        return None

    inst_id = h.get("instId", "")
    if inst_id not in allowed:
        return None
    inst = inst_id.replace("-USDT-SWAP", "")
    direction = str(h.get("direction", "")).lower()
    side = "多" if "long" in direction else "空"

    open_px = float(h.get("openAvgPx", 0) or 0)
    close_px = float(h.get("closeAvgPx", 0) or 0)
    gross_pnl = float(h.get("pnl", 0) or 0)
    fee = float(h.get("fee", 0) or 0)
    funding_fee = round(float(h.get("fundingFee") or 0.0), 4)
    net_pnl = round(gross_pnl + fee + funding_fee, 2)
    lever = int(float(h.get("lever", "3") or 3))

    # Calculate Margin & Real Position Size
    ct_val = get_ct_val(inst)
    close_pos_sz = float(h.get("closeTotalPos", 0) or h.get("openMaxPos", 0) or 0)

    if close_pos_sz > 0 and open_px > 0 and ct_val > 0:
        notional = close_pos_sz * ct_val * open_px
        margin_usdt = round(notional / lever, 2) if lever > 0 else round(notional, 2)
    else:
        pnl_ratio = float(h.get("pnlRatio", 0) or 0)
        margin_usdt = 500.0 # Standard fallback
        if pnl_ratio != 0:
            est_margin = abs(gross_pnl / pnl_ratio)
            margin_usdt = round(est_margin, 2)

    roi_pct = round((net_pnl / margin_usdt * 100) if margin_usdt > 0 else 0.0, 2)

    # Duration
    try:
        t1 = parse_instant(open_time)
        t2 = parse_instant(close_time)
        dur_mins = int((t2 - t1).total_seconds() / 60)
        duration_str = "--" if (t2 - t1).total_seconds() < 0 else (f"{dur_mins}分钟" if dur_mins < 60 else f"{dur_mins//60}时{dur_mins%60}分")
    except Exception:
        duration_str = "--"

    # Strategy tag
    strat_tag = "🌊 顺势做多" if side == "多" else "⚡ 阻力高空"

    # Accurate Exit Reason Inference via Matched Close Order Attributes
    exit_type = str(h.get("type", ""))
    if exit_type == "3":
        exit_reason = "💥 强平出场"
    else:
        # Match filled close order within 5000ms window
        u_ms = int(h.get("uTime", 0) or 0)
        matched_close = next(
            (o for o in close_orders if o.get("instId") == inst_id and o.get("posSide") == direction and abs(int(o.get("uTime", 0) or 0) - u_ms) < 5000),
            None
        )
        if matched_close:
            algo_id = matched_close.get("algoId")
            cl_ord_id = str(matched_close.get("clOrdId", ""))

            if cl_ord_id.startswith("SO"):
                exit_reason = "🎯 首批分批止盈" if net_pnl >= 0 else "🛑 分批止盈后余仓止损"
            elif algo_id:
                if net_pnl > 3.0:
                    exit_reason = "🎯 目标止盈达成"
                elif net_pnl < -1.0:
                    exit_reason = "🛑 触发云端止损"
                else:
                    exit_reason = "🛡️ 移动止损保本出场"
            elif cl_ord_id.startswith("O") or "CLI" in matched_close.get("tag", ""):
                if net_pnl > 3.0:
                    exit_reason = "🤖 AI 主动止盈平仓"
                elif net_pnl < -1.0:
                    exit_reason = "🛑 策略风控止损"
                else:
                    exit_reason = "⏱️ 超时/保本平仓"
            else:
                exit_reason = (("🎯 止盈推定（未匹配平仓单）" if net_pnl > 3.0
                                else "🛑 止损离场" if net_pnl < -1.0 else "🛡️ 保本平仓"))
        else:
            exit_reason = (("🎯 止盈推定（未匹配平仓单）" if net_pnl > 3.0
                            else "🛑 止损出场" if net_pnl < -1.0 else "🛡️ 保本平仓"))

    # 审计 D8：去重键原嵌 u_ts（持仓最后更新时间）——同一笔平仓被 OKX 改写
    # uTime（如补算资金费/结算修正）时 id 漂移，与旧行按 id 去重失败 → 同笔
    # 重复计入台账/日亏。改用不可变 posId，缺失时退回开仓时刻 c_ts（同样稳定）。
    _stable = str(h.get("posId") or "").strip() or (str(int(c_ts)) if c_ts > 0 else str(int(u_ts)))
    # 审计批7：posId 会在多轮往返间复用（见上方注释），故 id 追加开仓时刻 c_ts
    # 区分同 posId 的不同轮；同 (posId,c_ts) 仍多笔时再挂自增序号兜底，绝不再撞键。
    return {
        "id": f"pos_hist_{_stable}_{inst}{id_suffix}",
        "inst": inst,
        "side": side,
        "venue": "okx",   # G10：同上，OKX 历史行源头标注
        "account_mode": env.mode.upper(),
        "environment": env.mode.lower(),
        "lever": f"{lever}x",
        "strategy": strat_tag,
        "margin": margin_usdt,
        "sz": round(close_pos_sz, 4),
        "open_time": open_time,
        "open_px": round(open_px, 4),
        "close_time": close_time,
        "close_px": round(close_px, 4),
        "gross_pnl": round(gross_pnl, 2),
        "open_fee": round(fee / 2.0, 4),
        "close_fee": round(fee / 2.0, 4),
        "fee": round(fee, 2),
        "funding_fee": funding_fee,
        "pnl": net_pnl,
        "net_pnl": net_pnl,
        "roi": roi_pct,
        "roi_pct": roi_pct,
        "duration": duration_str,
        "status": "closed",
        "exit_reason": exit_reason
    }
