"""回测引擎的入场装配与绩效统计（纯计算；含 1H 年化常数 HOURS_PER_YEAR=8760）。"""

from __future__ import annotations

import math
from typing import Any, Dict, List

__all__ = ["build_entry_candidate", "compute_performance_metrics",
           "aggregate_portfolio"]

#: 1H K 线年化因子
HOURS_PER_YEAR = 8760


def build_entry_candidate(
    *,
    sig: Dict[str, Any],
    close: float,
    timestamp: str,
    capital: float,
    risk_per_trade_pct: float,
    slippage: float,
    rr: Any = None,
) -> Dict[str, Any]:
    """将已过门禁的信号装配为候选开仓 dict（不判断名额；atr 缺省 close * 0.012，rr=None 按 0.0 处理）。"""
    rr = 0.0 if rr is None else rr
    direction = "LONG" if sig.get("action") == "BUY" else "SHORT"
    atr = sig.get("atr", close * 0.012)
    # 开仓滑点：多头买贵、空头卖便宜 —— 两个方向都取其**不利**方向。
    entry_px = close * (1 + slippage if direction == "LONG" else 1 - slippage)

    # 2.0x ATR wide stop loss & rr-multiple take profit
    risk_dist = atr * 2.0
    if direction == "LONG":
        sl = entry_px - risk_dist
        tp = entry_px + (risk_dist * rr)
    else:
        sl = entry_px + risk_dist
        tp = entry_px - (risk_dist * rr)

    risk_usd = capital * risk_per_trade_pct
    size = risk_usd / risk_dist if risk_dist > 0 else 0.0

    return {
        "direction": direction,
        "entry_time": timestamp,
        "entry_price": entry_px,
        "stop_loss": sl,
        "take_profit": tp,
        "size": size,
    }


def compute_performance_metrics(
    *,
    trades: List[Any],
    capital: float,
    initial_capital: float,
    returns_list: List[float],
    max_drawdown: float,
) -> Dict[str, float]:
    """由成交列表与权益序列算出全部绩效指标（纯函数，不改任何入参）。

    返回键：`win_rate` / `profit_factor` / `total_return` / `sharpe` / `sortino` /
    `calmar` / `avg_r` / **`winning_trades` / `losing_trades`**。

    ⚠️ `winning_trades` / `losing_trades` 是**计数**，由本函数一并返回 ——
    原实现里 `winning` / `losing` 两个**列表**被 `BacktestSummary` 直接引用
    （`len(winning)`）。抽走后若不在调用方重建列表，门面就会 `NameError`。
    返回计数而非列表，避免把中间列表泄漏成接口。

    ⚠️ 三处口径**原样保留**，改动即改变既有产出：

    - `losing` = `pnl_usd <= 0` → **零盈亏计入亏损**；
    - `profit_factor` 无亏损且有盈利时封顶 `99.0`（不是 `inf`，为 JSON 可序列化）；
    - `std_ret` 下限 `1e-6` → 收益全相同时夏普被放大（原样）。
    """
    winning = [t for t in trades if t.pnl_usd > 0]
    losing = [t for t in trades if t.pnl_usd <= 0]
    win_rate = (len(winning) / len(trades) * 100) if trades else 0.0

    gross_profit = sum(t.pnl_usd for t in winning)
    gross_loss = abs(sum(t.pnl_usd for t in losing))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    total_return = ((capital - initial_capital) / initial_capital) * 100

    # Sharpe & Sortino (Annualized 1H ~ 8760)
    if len(returns_list) > 1:
        mean_ret = sum(returns_list) / len(returns_list)
        var_ret = sum((r - mean_ret) ** 2 for r in returns_list) / (len(returns_list) - 1)
        std_ret = math.sqrt(var_ret) if var_ret > 0 else 1e-6
        sharpe = (mean_ret / std_ret) * math.sqrt(HOURS_PER_YEAR)

        downside = [r for r in returns_list if r < 0]
        if downside:
            var_down = sum(r**2 for r in downside) / len(downside)
            sortino = (mean_ret / math.sqrt(var_down)) * math.sqrt(HOURS_PER_YEAR)
        else:
            sortino = 99.0
    else:
        sharpe = 0.0
        sortino = 0.0

    calmar = (total_return / (max_drawdown * 100)) if max_drawdown > 0 else 0.0
    avg_r = (sum(t.r_multiple for t in trades) / len(trades)) if trades else 0.0

    return {
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "total_return": total_return,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "avg_r": avg_r,
        "winning_trades": len(winning),
        "losing_trades": len(losing),
    }


def aggregate_portfolio(
    *,
    asset_results: Dict[str, Dict[str, Any]],
    symbols: List[str],
    total_initial: float,
    total_final: float,
    total_gatekeeper_filtered: int,
    combined_trades: List[Any],
) -> Dict[str, Any]:
    """将各标的回测摘要汇总为组合层摘要（纯计算；指标取各标的算术均值）。"""
    symbols = list(symbols)
    n = len(symbols)

    comb_trades_total = sum(res["total_trades"] for res in asset_results.values())
    comb_win_total = sum(res["winning_trades"] for res in asset_results.values())
    comb_loss_total = sum(res["losing_trades"] for res in asset_results.values())
    comb_win_rate = (comb_win_total / comb_trades_total * 100) if comb_trades_total > 0 else 0.0
    comb_return = ((total_final - total_initial) / total_initial) * 100

    sharpe_avg = sum(res["sharpe_ratio"] for res in asset_results.values()) / n
    max_dd_avg = max(res["max_drawdown_pct"] for res in asset_results.values())

    return {
        "symbol": "ALL_PORTFOLIO (6大主流币全组合)",
        "total_trades": comb_trades_total,
        "winning_trades": comb_win_total,
        "losing_trades": comb_loss_total,
        "win_rate_pct": round(comb_win_rate, 1),
        "profit_factor": round(sum(res["profit_factor"] for res in asset_results.values()) / n, 2),
        "initial_equity": round(total_initial, 2),
        "final_equity": round(total_final, 2),
        "total_return_pct": round(comb_return, 2),
        "max_drawdown_pct": round(max_dd_avg, 2),
        "sharpe_ratio": round(sharpe_avg, 2),
        "sortino_ratio": round(sum(res["sortino_ratio"] for res in asset_results.values()) / n, 2),
        "calmar_ratio": round(sum(res["calmar_ratio"] for res in asset_results.values()) / n, 2),
        "avg_r_multiple": round(sum(res["avg_r_multiple"] for res in asset_results.values()) / n, 2),
        "gatekeeper_filtered_count": total_gatekeeper_filtered,
        "equity_curve": asset_results.get("BTC-USDT-SWAP", {}).get("equity_curve", []),
        "recent_trades": combined_trades[:15],
    }
