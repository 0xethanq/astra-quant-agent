"""Gate V4 平仓历史行 → 台账交易记录。

与 ``okx_history.build_okx_trade`` 产出完全同形的台账字典结构，供
``scripts/sync_full_ledger.py`` 在 ``ASTRA_EDITION=gate`` 时装配。
"""
from __future__ import annotations

from astra_backend.exchanges.base import canonical_base


def build_gate_trade(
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
    """把一行 Gate ``positions_history()`` 翻译成台账记录；不该收录时返回 ``None``。"""
    c_ts = int(h.get("cTime", 0) or 0) / 1000.0
    u_ts = int(h.get("uTime", 0) or 0) / 1000.0
    open_time = datetime.datetime.fromtimestamp(c_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if c_ts > 0 else "--"
    close_time = datetime.datetime.fromtimestamp(u_ts, tz=tz_bj).strftime("%Y-%m-%d %H:%M:%S") if u_ts > 0 else "--"

    if close_time < reset_time:
        return None

    inst_id = str(h.get("instId") or "")
    if inst_id not in allowed:
        return None
    inst = canonical_base(inst_id) or inst_id.replace("_USDT", "")
    direction = str(h.get("direction") or h.get("posSide") or "").lower()
    side = "多" if "long" in direction else "空"

    open_px = float(h.get("openAvgPx", 0) or 0)
    close_px = float(h.get("closeAvgPx", 0) or 0)

    raw = h.get("_raw") if isinstance(h.get("_raw"), dict) else {}
    if raw and raw.get("pnl_pnl") is not None:
        gross_pnl = float(raw.get("pnl_pnl") or 0.0)
        fee = float(raw.get("pnl_fee") or 0.0)
        funding_fee = round(float(raw.get("pnl_fund") or 0.0), 4)
        net_pnl = round(float(raw.get("pnl") if raw.get("pnl") is not None else (gross_pnl + fee + funding_fee)), 2)
    else:
        gross_pnl = float(h.get("realizedPnl") or h.get("pnl") or 0.0)
        fee = float(h.get("fee") or 0.0)
        funding_fee = round(float(h.get("fundingFee") or 0.0), 4)
        net_pnl = round(gross_pnl + fee + funding_fee, 2)

    try:
        lever = int(float(h.get("lever") or raw.get("leverage") or 3))
    except (TypeError, ValueError):
        lever = 3

    u_ms = int(h.get("uTime", 0) or 0)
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
            or raw.get("max_size")
            or raw.get("accum_size")
            or raw.get("size")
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

    try:
        t1 = datetime.datetime.strptime(open_time, "%Y-%m-%d %H:%M:%S")
        t2 = datetime.datetime.strptime(close_time, "%Y-%m-%d %H:%M:%S")
        dur_mins = max(0, int((t2 - t1).total_seconds() / 60))
        duration_str = f"{dur_mins}分钟" if dur_mins < 60 else f"{dur_mins // 60}时{dur_mins % 60}分"
    except Exception:
        duration_str = "--"

    strat_tag = "🌊 顺势做多" if side == "多" else "⚡ 阻力高空"

    text_hint = str(raw.get("text") or "").lower()
    if "liquidat" in text_hint or str(raw.get("finish_as") or "").lower() == "liquidated":
        exit_reason = "💥 强平出场"
    elif matched_close:
        cl_ord_id = str(matched_close.get("clOrdId") or "")
        if cl_ord_id.removeprefix("t-").startswith("SO"):
            exit_reason = "🎯 首批分批止盈" if net_pnl >= 0 else "🛑 分批止盈后余仓止损"
        elif cl_ord_id.startswith("O"):
            if net_pnl > 3.0:
                exit_reason = "🤖 AI 主动止盈平仓"
            elif net_pnl < -1.0:
                exit_reason = "🛑 策略风控止损"
            else:
                exit_reason = "⏱️ 超时/保本平仓"
        else:
            exit_reason = (
                "🎯 止盈推定（未匹配平仓单）"
                if net_pnl > 3.0
                else ("🛑 止损离场" if net_pnl < -1.0 else "🛡️ 保本平仓")
            )
    else:
        exit_reason = (
            "🎯 止盈推定（未匹配平仓单）"
            if net_pnl > 3.0
            else ("🛑 止损出场" if net_pnl < -1.0 else "🛡️ 保本平仓")
        )

    _stable = str(h.get("posId") or "").strip() or (str(int(c_ts)) if c_ts > 0 else str(int(u_ts)))
    return {
        "id": f"pos_hist_{_stable}_{inst}{id_suffix}",
        "inst": inst,
        "side": side,
        "venue": "gate",
        "source": "gate_position_close",
        "account_mode": "DEMO" if getattr(env, "simulated", False) else env.mode.upper(),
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
        "exit_reason": exit_reason,
    }
