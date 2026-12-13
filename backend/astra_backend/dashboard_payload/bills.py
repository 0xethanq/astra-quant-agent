"""OKX 账单流水聚合（按时间正序生成手续费、资金费明细与分钟级平仓聚合）。"""
from __future__ import annotations

from astra_backend.time_utils import business_text, parse_instant

__all__ = ["aggregate_bills"]


def aggregate_bills(bills_data, *, reset_time_str, today_bj_str, tz_beijing, datetime):
    """聚合 OKX 账单流水。

    返回 5 元组 `(orders_by_key, today_realized_gross, today_fees,
    cum_total_fees, today_funding, funding_history_list)` 的 dict：

    ```python
    {
        "orders_by_key": {...},       # 平仓聚合，键 f"{分钟}_{币种}"
        "today_realized_gross": 0.0,  # 原实现里恒为 0（见下）
        "today_fees": 0.0,
        "cum_total_fees": 0.0,
        "today_funding": 0.0,
        "funding_history_list": [...],
    }
    ```

    `today_realized_gross` 在原实现里只是个**初始化占位**（本段从不写入它），
    故此处照抄返回 0.0，由调用方沿用其后续逻辑。
    """
    orders_by_key: dict = {}
    today_realized_gross = 0.0
    today_fees = 0.0
    cum_total_fees = 0.0
    today_funding = 0.0
    funding_history_list = []

    reset_cmp = business_text(reset_time_str, tz_name=tz_beijing) or reset_time_str
    reset_dt = parse_instant(reset_time_str)
    if isinstance(bills_data, list):
        for b in reversed(bills_data):
            ts = int(b.get("ts", 0) or 0) / 1000.0
            dt_obj = datetime.datetime.fromtimestamp(ts, tz=tz_beijing)
            dt_bj_naive = dt_obj.strftime("%Y-%m-%d %H:%M:%S")
            if reset_dt is not None:
                if dt_obj < reset_dt:
                    continue
            elif dt_bj_naive < reset_cmp:
                continue
            is_legacy_bj = (dt_obj.utcoffset() == datetime.timedelta(hours=8))
            dt_bj = dt_bj_naive if is_legacy_bj else dt_obj.isoformat(timespec="seconds")

            sub_type = str(b.get("subType", ""))
            b_type = str(b.get("type", ""))
            inst = b.get("instId", "").replace("-USDT-SWAP", "")
            pnl = float(b.get("pnl", 0) or 0)
            fee = float(b.get("fee", 0) or 0)
            bal_chg = float(b.get("balChg", 0) or 0)
            sz = float(b.get("sz", 0) or 0)

            # Accumulate all trading fees (Cum & Today)
            cum_total_fees += fee
            if today_bj_str in dt_bj:
                today_fees += fee

            if b_type == "8" or sub_type in ["173", "174"]:
                funding_pnl = (bal_chg if bal_chg != 0 else pnl)
                if today_bj_str in dt_bj:
                    today_funding += funding_pnl
                funding_desc = "收取资金费 (+)" if sub_type == "174" or funding_pnl > 0 else "支付资金费 (-)"
                funding_history_list.append({
                    "time": dt_bj,
                    "inst": inst,
                    "type_desc": funding_desc,
                    "pnl": round(funding_pnl, 6),
                    "pos_sz": f"{sz} 张"
                })
                continue

            if sub_type in ["5", "6"]: # Closed order
                # Group by exact Minute + Inst + Close Action
                time_min = dt_bj[:16] if is_legacy_bj else dt_obj.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                agg_key = f"{time_min}_{inst}"
                if agg_key not in orders_by_key:
                    orders_by_key[agg_key] = {
                        "time": dt_bj,
                        "inst": inst,
                        "gross_pnl": 0.0,
                        "fee": 0.0,
                        "pnl": 0.0
                    }
                orders_by_key[agg_key]["gross_pnl"] += pnl
                orders_by_key[agg_key]["fee"] += fee
                orders_by_key[agg_key]["pnl"] += (pnl + fee)

    return {
        "orders_by_key": orders_by_key,
        "today_realized_gross": today_realized_gross,
        "today_fees": today_fees,
        "cum_total_fees": cum_total_fees,
        "today_funding": today_funding,
        "funding_history_list": funding_history_list,
    }
