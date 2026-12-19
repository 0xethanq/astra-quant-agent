"""平仓聚合数据汇总为当日及累计胜负统计（纯计算；尘埃过滤在分币种记账之后执行）。"""
from __future__ import annotations

__all__ = ["aggregate_trade_stats", "aggregate_bills_and_metrics"]


def aggregate_trade_stats(orders_by_key, *, today_bj_str):
    """把「分钟+币种」平仓聚合滚动成当日/累计胜负统计。

    返回 dict：

    ```python
    {
        "by_inst": {...},              # 分币种统计
        "today_realized_gross": 0.0,
        "today_win_trades": 0, "today_loss_trades": 0,
        "all_win_trades": 0, "all_loss_trades": 0,
        "all_win_amt": 0.0, "all_loss_amt": 0.0,
    }
    ```

    `orders_by_key` 为空/非 dict 时返回全零（原实现对空 dict 自然如此）。
    """
    by_inst: dict = {}
    today_realized_gross = 0.0
    today_win_trades = 0
    today_loss_trades = 0
    all_win_trades = 0
    all_loss_trades = 0
    all_win_amt = 0.0
    all_loss_amt = 0.0

    for _agg_k, o in orders_by_key.items():
        net = o["pnl"]
        inst = o["inst"]
        t_time = o["time"]

        if inst not in by_inst:
            by_inst[inst] = {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0}
        by_inst[inst]["trades"] += 1
        by_inst[inst]["pnl"] += net

        # Exclude friction dust / zero-margin test orders (< 0.01 USDT absolute PnL) from win/loss trade count
        if abs(net) < 0.01 and abs(o.get("gross_pnl", 0.0)) < 0.01:
            continue

        if net > 0:
            all_win_trades += 1
            all_win_amt += net
            by_inst[inst]["wins"] += 1
            if today_bj_str in t_time:
                today_win_trades += 1
        elif net < 0:
            all_loss_trades += 1
            all_loss_amt += abs(net)
            by_inst[inst]["losses"] += 1
            if today_bj_str in t_time:
                today_loss_trades += 1

        if today_bj_str in t_time:
            today_realized_gross += o["gross_pnl"]

    return {
        "by_inst": by_inst,
        "today_realized_gross": today_realized_gross,
        "today_win_trades": today_win_trades,
        "today_loss_trades": today_loss_trades,
        "all_win_trades": all_win_trades,
        "all_loss_trades": all_loss_trades,
        "all_win_amt": all_win_amt,
        "all_loss_amt": all_loss_amt,
    }


def aggregate_bills_and_metrics(*,
        bills_data,
        initial_capital_val,
        reset_time_str,
        today_bj_str,
        total_eq,
        total_pos_upl,
        tz_beijing,
        _core_aggregate_bills,
        _core_aggregate_trade_stats,
        _core_build_inst_leaderboard,
        datetime):
    """票据聚合 + 交易统计派生指标（`update_cache_cycle` 相位 4 段）。

    与拆分前的内联写法**逐条等价**（段体 AST 逐字）：
    - `_bills` 给出六项初值，`_stats` 再按标的聚合，`today_realized_gross` 在
      统计步**继续累加**（`+=`）—— 顺序不可调换；
    - 胜率/盈亏比/均值/累计 ROI 的**除零分支**逐字保留（例如
      `profit_factor` 在无亏损但有盈利时为 `99.0`）；
    - "严格已实现盈亏"只用结算成交与资金费，不随标记价跳动。
    返回 22 项（调用点按序解包）。
    """
    _bills = _core_aggregate_bills(
        bills_data, reset_time_str=reset_time_str, today_bj_str=today_bj_str,
        tz_beijing=tz_beijing, datetime=datetime)
    orders_by_key = _bills["orders_by_key"]
    # 注意：这一项在下方「平仓聚合」段会被继续累加（`+= o["gross_pnl"]`），
    # 故此处取值是真赋值，不是可省的纯转发。
    today_realized_gross = _bills["today_realized_gross"]
    today_fees = _bills["today_fees"]
    cum_total_fees = _bills["cum_total_fees"]
    today_funding = _bills["today_funding"]
    funding_history_list = _bills["funding_history_list"]

    _stats = _core_aggregate_trade_stats(orders_by_key, today_bj_str=today_bj_str)
    by_inst = _stats["by_inst"]
    today_realized_gross += _stats["today_realized_gross"]
    today_win_trades = _stats["today_win_trades"]
    today_loss_trades = _stats["today_loss_trades"]
    all_win_trades = _stats["all_win_trades"]
    all_loss_trades = _stats["all_loss_trades"]
    all_win_amt = _stats["all_win_amt"]
    all_loss_amt = _stats["all_loss_amt"]

    today_closed = today_win_trades + today_loss_trades
    today_win_rate = round((today_win_trades / today_closed) * 100, 1) if today_closed > 0 else 0.0

    all_closed = all_win_trades + all_loss_trades
    all_win_rate = round((all_win_trades / all_closed) * 100, 1) if all_closed > 0 else 0.0
    profit_factor = round((all_win_amt / all_loss_amt), 2) if all_loss_amt > 0 else (99.0 if all_win_amt > 0 else 0.0)
    avg_win = round(all_win_amt / all_win_trades, 2) if all_win_trades > 0 else 0.0
    avg_loss = round(all_loss_amt / all_loss_trades, 2) if all_loss_trades > 0 else 0.0

    # Strict Realized PnL strictly from settled trades + settled fundings (Fixed, not jumping with mark price)
    today_net_realized_pnl = round(today_realized_gross + today_fees + today_funding, 2)

    # Strict Total Cumulative Net PnL strictly from Equity vs Base Capital
    total_cum_net_pnl = round(total_eq - initial_capital_val, 2)
    cum_roi_pct = round((total_cum_net_pnl / initial_capital_val * 100) if initial_capital_val > 0 else 0.0, 2)
    total_cum_realized_pnl = round(total_cum_net_pnl - total_pos_upl, 2)

    inst_leaderboard = _core_build_inst_leaderboard(by_inst)
    return (all_closed, all_loss_amt, all_loss_trades, all_win_amt, all_win_rate, all_win_trades, avg_loss, avg_win, cum_roi_pct, cum_total_fees, funding_history_list, inst_leaderboard, profit_factor, today_fees, today_funding, today_loss_trades, today_net_realized_pnl, today_realized_gross, today_win_rate, today_win_trades, total_cum_net_pnl, total_cum_realized_pnl)
