"""Binance USDⓈ-M 平仓历史行 → 台账交易记录。

与 ``okx_history.build_okx_trade`` 产出完全同形的台账字典结构，供
``scripts/sync_full_ledger.py`` 在 ``ASTRA_EDITION=binance`` 时装配。
"""
from __future__ import annotations

from astra_backend.exchanges.base import canonical_base
from astra_backend.time_utils import BJ_TZ as _BJ_TZ, parse_instant


def _strip_broker_prefix(cl_ord_id: str) -> str:
    cid = str(cl_ord_id or "").strip()
    if cid.startswith("x-") and cid.count("-") >= 2:
        return cid.split("-", 2)[2]
    return cid


def _format_duration(open_time: str, close_time: str, datetime_mod) -> str:
    try:
        from astra_backend.time_utils import parse_instant
        t1 = parse_instant(open_time)
        t2 = parse_instant(close_time)
        if t1 is None or t2 is None:
            raise ValueError("unparsable ledger timestamp")
        secs = int((t2 - t1).total_seconds())
        if secs < 0:
            return "--"
        if 0 < secs < 60:
            return f"{secs}秒"
        dur_mins = secs // 60
        return f"{dur_mins}分钟" if dur_mins < 60 else f"{dur_mins // 60}时{dur_mins % 60}分"
    except Exception:
        return "--"


def build_binance_trade(
    *,
    h,
    reset_time,
    allowed,
    close_orders,
    env,
    tz_bj,
    id_suffix,
    datetime,
    get_ct_val,
):
    """把一行 Binance ``positions_history()`` 翻译成台账记录；不该收录时返回 ``None``。"""
    c_ts = int(h.get("cTime", 0) or 0) / 1000.0
    u_ts = int(h.get("uTime", 0) or 0) / 1000.0
    open_time = datetime.datetime.fromtimestamp(c_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if c_ts > 0 else "--"
    close_time = datetime.datetime.fromtimestamp(u_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if u_ts > 0 else "--"

    _c_dt = parse_instant(close_time, naive_tz=tz_bj or _BJ_TZ)
    _r_dt = parse_instant(reset_time)
    if (_c_dt < _r_dt) if (_c_dt is not None and _r_dt is not None) else (close_time < str(reset_time or "")):
        return None

    inst_id = str(h.get("instId") or "")
    if inst_id not in allowed:
        return None
    inst = canonical_base(inst_id) or (inst_id[:-4] if inst_id.endswith("USDT") else inst_id)
    direction = str(h.get("direction") or h.get("posSide") or "").lower()
    side = "多" if "long" in direction else "空"

    open_px = float(h.get("openAvgPx", 0) or 0)
    close_px = float(h.get("closeAvgPx", 0) or 0)

    raw = h.get("_raw") if isinstance(h.get("_raw"), dict) else {}
    gross_pnl = float(h.get("realizedPnl") or h.get("pnl") or raw.get("realizedPnl") or 0.0)
    fee = float(h.get("fee") or raw.get("commission") or 0.0)
    funding_fee = round(float(h.get("fundingFee") or 0.0), 4)
    net_pnl = round(gross_pnl + fee + funding_fee, 2)

    raw_open_fee = raw.get("openFee")
    if raw_open_fee is None and h.get("openFee") not in (None, ""):
        raw_open_fee = h.get("openFee")
    raw_close_fee = raw.get("closeFee")
    if raw_close_fee is None and h.get("closeFee") not in (None, ""):
        raw_close_fee = h.get("closeFee")
    if raw_open_fee is not None and raw_close_fee is not None:
        open_fee_val = round(-abs(float(raw_open_fee)), 4)
        close_fee_val = round(-abs(float(raw_close_fee)), 4)
        fee_split_verified = True
    else:
        open_fee_val = None
        close_fee_val = round(-abs(float(raw_close_fee)), 4) if raw_close_fee is not None else None
        fee_split_verified = False

    try:
        lever_raw = float(h.get("lever") or raw.get("leverage") or 0)
        lever = int(lever_raw) if lever_raw > 0 else 0
    except (TypeError, ValueError):
        lever = 0

    order_ids = [str(x) for x in (raw.get("orderIds") or []) if x]
    if not order_ids and raw.get("orderId"):
        order_ids = [str(raw.get("orderId"))]
    order_id_set = set(order_ids)

    u_ms = int(h.get("uTime", 0) or 0)
    matched_close = None
    if order_id_set:
        matched_close = next(
            (o for o in close_orders if str(o.get("ordId") or "") in order_id_set),
            None,
        )
    if matched_close is None:
        matched_close = next(
            (
                o for o in close_orders
                if o.get("instId") == inst_id
                and str(o.get("posSide") or "net").lower() in {direction, "net"}
                and abs(int(o.get("uTime", 0) or 0) - u_ms) < 10000
            ),
            None,
        )

    ct_val = get_ct_val(inst)
    close_pos_sz = abs(
        float(
            h.get("closeTotalPos")
            or h.get("openMaxPos")
            or raw.get("qty")
            or (matched_close.get("accFillSz") if isinstance(matched_close, dict) else 0)
            or 0
        )
    )

    if close_pos_sz > 0 and open_px > 0 and ct_val > 0:
        notional = close_pos_sz * ct_val * open_px
        margin_usdt = round(notional / lever, 2) if lever > 0 else round(notional, 2)
    else:
        margin_usdt = 500.0

    roi_pct = round((net_pnl / margin_usdt * 100.0) if margin_usdt > 0 else 0.0, 2)
    duration_str = _format_duration(open_time, close_time, datetime)

    strat_tag = "🌊 顺势做多" if side == "多" else "⚡ 阻力高空"

    is_partial = bool(h.get("isPartialClose") or raw.get("isPartialClose"))
    is_scale_out_leg = False
    status_hint = str(raw.get("status") or h.get("exitType") or "").lower()
    if "liquidat" in status_hint:
        exit_reason = "💥 强平出场"
    elif matched_close:
        cl_ord_id = _strip_broker_prefix(matched_close.get("clOrdId") or "")
        cid_low = cl_ord_id.lower()
        if cl_ord_id.startswith("SO"):
            is_scale_out_leg = True
            exit_reason = "🎯 首批分批止盈" if net_pnl >= 0 else "🛑 分批止盈后余仓止损"
        elif cid_low.startswith("astrasl"):
            exit_reason = "🛑 触发云端止损" if net_pnl < 0 else "🛡️ 移动止损保本出场"
        elif cid_low.startswith("astratp"):
            if is_partial:
                is_scale_out_leg = True
                exit_reason = "🎯 首批分批止盈"
            else:
                exit_reason = "🎯 目标止盈达成"
        elif cl_ord_id.startswith("O") or cid_low.startswith(("astra", "aq")):
            if net_pnl < 0:
                exit_reason = "🛑 策略风控止损"
            elif roi_pct >= 2.0:
                exit_reason = "🤖 AI 主动止盈平仓"
            else:
                exit_reason = "⏱️ 超时/保本平仓"
        else:
            if net_pnl < 0:
                exit_reason = "🛑 止损离场"
            elif roi_pct >= 4.0:
                exit_reason = "🎯 止盈推定（未匹配平仓单）"
            else:
                exit_reason = "🛡️ 保本平仓"
    else:
        if is_partial and net_pnl >= 0:
            is_scale_out_leg = True
            exit_reason = "🎯 首批分批止盈"
        elif net_pnl < 0:
            exit_reason = "🛑 止损出场"
        elif roi_pct >= 4.0:
            exit_reason = "🎯 止盈推定（未匹配平仓单）"
        else:
            exit_reason = "🛡️ 保本平仓"

    _stable = str(h.get("posId") or "").strip() or (str(int(c_ts)) if c_ts > 0 else str(int(u_ts)))
    row = {
        "id": f"pos_hist_{_stable}_{inst}{id_suffix}",
        "inst": inst,
        "side": side,
        "venue": "binance",
        "source": "binance_position_close",
        "account_mode": "DEMO" if getattr(env, "simulated", False) else env.mode.upper(),
        "environment": env.mode.lower(),
        "lever": f"{lever}x" if lever > 0 else "",
        "strategy": strat_tag,
        "margin": margin_usdt,
        "sz": round(close_pos_sz, 4),
        "open_time": open_time,
        "open_px": round(open_px, 8 if 0 < abs(open_px) < 0.01 else (6 if 0 < abs(open_px) < 1.0 else 4)),
        "close_time": close_time,
        "close_px": round(close_px, 8 if 0 < abs(close_px) < 0.01 else (6 if 0 < abs(close_px) < 1.0 else 4)),
        "gross_pnl": round(gross_pnl, 2),
        "open_fee": open_fee_val,
        "close_fee": close_fee_val,
        "fee_split_verified": fee_split_verified,
        "fee": round(fee, 2),
        "funding_fee": funding_fee,
        "pnl": net_pnl,
        "net_pnl": net_pnl,
        "roi": roi_pct,
        "roi_pct": roi_pct,
        "duration": duration_str,
        "status": "closed",
        "exit_reason": exit_reason,
        "is_scale_out_leg": is_scale_out_leg,
    }
    if order_ids:
        row["order_ids"] = order_ids
    if raw.get("openTimeEstimated"):
        row["open_time_estimated"] = True
    return row
