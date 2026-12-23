"""仪表盘 LIVE 载荷装配。

将单次采集后的账户、持仓、风控与行情快照字段显式装配为仪表盘对外载荷，
并通过参数注入回调以避免与路由器模块产生循环依赖。
"""


#: 标记当前载荷为陈旧/未就绪历史快照的状态词表（data_health.status）
STALE_STATUSES = ("STALE", "NOT_READY")


def is_stale_status(status: object) -> bool:
    """`data_health.status` → 这份载荷是否为"上次成功的旧数据"。"""
    return str(status or "").strip().upper() in STALE_STATUSES


from astra_backend.time_utils import get_business_timezone_name, parse_instant


def _funding_sort_key(item):
    if not isinstance(item, dict):
        return (0.0, "")
    raw = item.get("time") or ""
    dt = parse_instant(raw)
    return (dt.timestamp() if dt is not None else 0.0, str(raw))


def _edition_display_name() -> str:
    try:
        from astra_backend.editions import get_edition

        return get_edition().display_name
    except Exception:
        return "OKX"


def _minimal_shared_signal_status() -> dict:
    try:
        from astra_backend.brain.shared_signal import build_shared_signal_status

        return build_shared_signal_status(include_topology=False)
    except Exception:
        return {"active": False, "role": "off", "sync_status": "off"}


def build_live_cache_payload(
    _load_cross_venue_data,
    _load_multi_venue_portfolio, _load_portfolio_risk_data, _today_stats_source, _trader_cycle_minutes,
    adaptive_cfg, ai_history_list, ai_last_prompt_text, ai_memory_md_content,
    all_closed, all_loss_amt, all_loss_trades, all_win_amt,
    all_win_rate, all_win_trades, avail_eq, avg_loss,
    avg_win, build_ai_health, cash_bal, cum_roi_pct, cum_total_fees,
    disk_free_gb, factor_lib_snapshot, factors_list, funding_history_list,
    initial_capital_val, inst_leaderboard, load_instruments, log_lines, long_count,
    news_data, orders_data, pending_orders_list, positions,
    profit_factor, review_data, short_count, snapshots_list,
    source_errors, state_data, timestamp_full, today_bj_str,
    today_fees, today_funding, today_loss_trades, today_net_realized_pnl,
    today_realized_gross, today_win_rate, today_win_trades, total_cum_net_pnl,
    total_cum_realized_pnl, total_eq, total_pos_upl, trades_table,
    upl_acc,) -> dict:
    """装配 LIVE 载荷。字段与签名一一对应；无 I/O、不读模块状态。

    三个测试缝（`load_instruments` / `build_ai_health` / `_load_cross_venue_data`）
    由**门面在调用期**以关键字传入 —— Python 在调用时解析门面全局，
    恰好就是被 `patch.object` 替换后的那个对象。
    """
    _brain_rows = ai_history_list if isinstance(ai_history_list, (list, tuple)) else []
    _latest_brain = _brain_rows[0] if _brain_rows and isinstance(_brain_rows[0], dict) else {}
    return {
    "timestamp": timestamp_full,
    "date": today_bj_str,
    # 根级 `is_stale`（前端 `stores/dashboard.ts` 消费；TS 契约里是必填字段）
    "is_stale": is_stale_status("LIVE" if not source_errors else "PARTIAL"),
    # 根级 `macro_assessment`：TS 契约声明在根上，而真实内容一直在
    # `ai_brain_history[0].macro_assessment`（真机缓存实测）⇒ 前端根级读取永远拿不到、只显示
    # "扫描中…"。这里发一个**同源别名**（不新算，取最新一条脑内记录），嵌套原字段保留。
    "macro_assessment": _latest_brain.get("macro_assessment"),
    "data_health": {
        "status": "LIVE" if not source_errors else "PARTIAL",
        "partial": bool(source_errors),
        "errors": source_errors,
        "last_success_at": timestamp_full,
        "cache_age_seconds": 0,
        "timezone": get_business_timezone_name(),
        "bills_complete": False,
        "bills_coverage_note": f"{_edition_display_name()} latest 100 bills; NAV remains the cumulative equity source of truth",
        # 决策周期单一事实源：前端 DataStatus 曾 write 死 15 分钟
        # 当事实读。此处从网关调度器 JobSpec 取真实周期，取不到给 None（前端不渲染，
        # 宁缺勿假）。trader 周期为代码常量，进程内 memo 一次即可。
        "cycle_minutes": _trader_cycle_minutes(),
    },
    "system": {
        "disk": {
            "free_gb": disk_free_gb
        }
    },
    "account": {
        "initial_capital": round(initial_capital_val, 2),
        "total_eq": round(total_eq, 2),
        "avail_eq": round(avail_eq, 2),
        "cash_bal": round(cash_bal, 2),
        "upl": round(upl_acc, 2),
        "pos_upl_total": round(total_pos_upl, 2),
        "cum_realized_pnl": round(total_cum_realized_pnl, 2),
        "cum_net_pnl": round(total_cum_net_pnl, 2),
        "cum_roi_pct": cum_roi_pct,
        "cum_total_fees": round(cum_total_fees, 2),
        "total_pos_margin": round(sum(float(p.get("margin_usdt") or 0.0) for p in positions), 2),
        "margin_usage_pct": round(((sum(float(p.get("margin_usdt") or 0.0) for p in positions)) / total_eq * 100) if total_eq > 0 else 0, 1)
    },
    "today_stats": {
        "realized_gross": round(today_realized_gross, 2),
        "fees_paid": round(today_fees, 2),
        "funding_paid": round(today_funding, 2),
        "net_realized": round(today_net_realized_pnl, 2),
        "total_pnl": round(today_net_realized_pnl + total_pos_upl, 2),
        "win_trades": today_win_trades,
        "loss_trades": today_loss_trades,
        "win_rate": today_win_rate,
        "source": _today_stats_source,
    },
    "performance": {
        "all_trades": all_closed,
        "win_trades": all_win_trades,
        "loss_trades": all_loss_trades,
        "win_rate": all_win_rate,
        "profit_factor": profit_factor,
        "total_win_amt": round(all_win_amt, 2),
        "total_loss_amt": round(all_loss_amt, 2),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "leaderboard": inst_leaderboard
    },
    "positions": positions,
    "positions_summary": {
        "total": len(positions),
        "active_count": len(positions),
        "max": len(load_instruments()),
        "max_positions": len(load_instruments()),
        "long_count": long_count,
        "short_count": short_count,
        "total_upl": round(total_pos_upl, 2),
        "items": positions
    },
    "pending_orders": pending_orders_list,
    "factors": factors_list,
    "funding_settlements": {
        "total_funding_pnl": round(today_funding, 4),
        "items": sorted(funding_history_list, key=_funding_sort_key, reverse=True)[:30]
    },
    "adaptive_config": adaptive_cfg,
    "review": review_data,
    "ai_trading_memory_md": ai_memory_md_content,
    "ai_last_prompt": ai_last_prompt_text,
    "snapshots": snapshots_list,
    "state_snapshot": state_data,
    "logs": log_lines,
    "trades": trades_table,
    "news_intelligence": news_data,
    "ai_brain_history": ai_history_list,
    "ai_health": build_ai_health(ai_history_list),
    "factor_library": factor_lib_snapshot,
    "cross_venue": _load_cross_venue_data(),
    "portfolio_risk": _load_portfolio_risk_data(),
    "multi_venue_portfolio": _load_multi_venue_portfolio(total_eq, avail_eq, positions, orders_data),
    "shared_signal": _minimal_shared_signal_status(),
}
