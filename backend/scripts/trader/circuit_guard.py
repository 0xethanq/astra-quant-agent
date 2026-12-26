"""开仓风控哨兵与熔断检查。

提供 `check_black_swan_sentinel` 与 `is_circuit_breaker_active`，所有依赖（行情取数与文件路径）
均通过调用期参数注入，避免子模块在 import 期绑定门面常量。
"""
from __future__ import annotations

import datetime
import json
import logging
from astra_backend.execution.ledger_amounts import lifecycle_rows, missing_after_start, validate_daily
import os
import time
from typing import Tuple

_logger = logging.getLogger(__name__)


def check_black_swan_sentinel(*, fetch_candles_direct, news_sentiment_file: str) -> Tuple[bool, str]:
    """Minute-level Black Swan Sentinel, driven by the unified V5 REST public
    market feed (market_data_service www→aws dual-domain + alt-venue fallback, 零凭证可读).
    """
    # 1. BTC 15M candles extreme plunge (> 3.0% in 15 mins) via unified public REST.
    try:
        candles = fetch_candles_direct("BTC-USDT-SWAP", "15m", 3)
    except Exception as exc:
        return True, f"🚨 黑天鹅熔断：统一行情通道异常 ({type(exc).__name__})，不可判定=不放松，保守暂停新开仓"
    if not candles or len(candles) < 2:
        return True, "🚨 黑天鹅熔断：统一行情通道无有效数据（双域+备源皆断），不可判定=不放松，保守暂停新开仓"
    try:
        latest_c = candles[0]
        c_open = float(latest_c[1])
        c_close = float(latest_c[4])
        c_low = float(latest_c[3])
        if c_open <= 0:
            return True, "🚨 黑天鹅熔断：行情开盘价非正不可判定，不可判定=不放松，保守暂停新开仓"
        drop_pct = (c_close - c_open) / c_open * 100.0
        if drop_pct <= -3.0 or ((c_low - c_open) / c_open * 100.0 <= -4.0):
            return True, f"🚨 监测到 BTC 15M 级别发生断崖式暴跌插针 ({drop_pct:.2f}%)，触发全网黑天鹅紧急熔断！"
    except (ValueError, TypeError, IndexError, ZeroDivisionError):
        # 行情形态不可判定同样不得放宽风控
        return True, "🚨 黑天鹅熔断：行情数据格式异常不可判定，不可判定=不放松，保守暂停新开仓"

    # 2. News sentiment file：仅认显式极端值（≤20），缺失≠中性50≠放行。
    if os.path.exists(news_sentiment_file):
        try:
            with open(news_sentiment_file, "r", encoding="utf-8") as f:
                n_data = json.load(f)
            raw_score = n_data.get("overall_score")
            if raw_score is not None:
                score = float(raw_score)
                if score <= 20.0:
                    return True, f"🚨 监测到突发黑天鹅极度恶性利空舆情 (情绪指数: {score:.1f})，触发全网黑天鹅紧急熔断！"
        except Exception:
            # 情绪文件损坏同样不可判定：不因读不到而放行（与下方熔断状态文件
            # 损坏→安全暂停 的既有语义一致）
            return True, "🚨 黑天鹅熔断：新闻情绪缓存损坏不可判定，不可判定=不放松，保守暂停新开仓"

    return False, ""


def _resolve_circuit_equity_usdt(usdt_available, open_positions=None):
    """Use cached total equity (or available + open position margin) for daily loss cap."""
    avail = max(0.0, float(usdt_available or 0.0)) if usdt_available is not None else 0.0
    try:
        from scripts import okx_rest as _okx_rest
        snap = _okx_rest.last_balance_equity() if hasattr(_okx_rest, "last_balance_equity") else None
        if isinstance(snap, dict):
            eq = float(snap.get("total_eq") or snap.get("usdt_eq") or 0.0)
            if eq > 0:
                return max(eq, avail)
    except Exception as exc:
        _logger.debug("Cached balance equity unavailable for circuit guard: %s", exc)
    open_margin = 0.0
    for p in open_positions or ():
        if not isinstance(p, dict):
            continue
        try:
            m_val = float(p.get("margin") or p.get("imr") or 0.0)
        except (TypeError, ValueError):
            m_val = 0.0
        if m_val > 0:
            open_margin += m_val
    return (avail + open_margin) if (usdt_available is not None or open_margin > 0) else None


def is_circuit_breaker_active(usdt_available: float = None, *, circuit_breaker_file: str,
                              ledger_json_file: str, current_environment,
                              effective_daily_loss_limit, sentinel_check,
                              open_positions=None):
    # sentinel_check 由门面在调用期无参注入（保持测试 patch 面与调用形状一致）
    bs_active, bs_reason = sentinel_check()
    if bs_active:
        return True, bs_reason

    # 1.5 Real-time WebSocket stream black-swan alerts (sandboxed alongside circuit_breaker_file)
    try:
        from astra_backend.execution.circuit_breaker import check_ws_stream_alerts

        ws_health_path = os.path.join(os.path.dirname(os.path.abspath(circuit_breaker_file)), "market_stream_health.json")
        ws_hit, ws_reason = check_ws_stream_alerts(ws_health_path=ws_health_path)
        if ws_hit:
            return True, ws_reason
    except Exception as ws_exc:
        _logger.debug("WS stream alert check skipped: %s", ws_exc)

    # 2. File-based Circuit Breaker Check (shared schema with news harvester)
    if os.path.exists(circuit_breaker_file):
        try:
            with open(circuit_breaker_file, "r", encoding="utf-8") as f:
                cb = json.load(f)
            expires_at = float(cb.get("expires_at_ts", 0) or 0)
            active = bool(cb.get("active")) or cb.get("status") == "triggered"
            if active and (expires_at <= 0 or time.time() < expires_at):
                return True, cb.get("reason") or cb.get("headline") or "黑天鹅极端行情熔断中"
        except Exception as e:
            return True, f"熔断状态文件损坏，安全暂停开仓: {e}"

    # 3. Daily Max Loss Limit Check from lifecycle ledger using Beijing close_time.
    today_pnl = 0.0
    _equity_for_cap = _resolve_circuit_equity_usdt(usdt_available, open_positions=open_positions)
    _loss_cap = effective_daily_loss_limit(_equity_for_cap)
    if os.path.exists(ledger_json_file):
        # 当日亏损限额由独立风险闸门按当前资金环境聚合校验
        try:
            from astra_backend.execution.circuit_breaker import ledger_daily_closed_pnl
            from astra_backend.time_utils import get_business_timezone

            with open(ledger_json_file, "r", encoding="utf-8") as f:
                ledger = lifecycle_rows(json.load(f))
            tz_biz = get_business_timezone()
            today_str = datetime.datetime.now(tz_biz).strftime("%Y-%m-%d")
            # 按 current_environment.mode 过滤资金环境，避免 demo 与 live 盈亏混算
            try:
                _mode = str(current_environment().mode or "")
            except Exception:
                _mode = ""  # 环境不可判 → 保守全计（宁停不漏）
            validate_daily(ledger, _mode, today_str, ledger_json_file)
            today_pnl = ledger_daily_closed_pnl(ledger, _mode, today_str)
            if today_pnl < -_loss_cap:
                return True, f"今日累计回撤 ({today_pnl:.2f}U) 触及单日最大风控熔断限额 ({_loss_cap}U｜按可用余额自适应)"
        except Exception as e:
            return True, f"日亏损风控数据读取失败，安全暂停开仓: {e}"
    elif missing_after_start(ledger_json_file, current_environment) or open_positions:
        return True, "运行中台账缺失，安全暂停开仓"

    if open_positions:
        try:
            from astra_backend.execution.portfolio_risk import compute_mtm_daily_drawdown_usdt
            mtm_pnl = compute_mtm_daily_drawdown_usdt(today_pnl, open_positions)
            if mtm_pnl < -_loss_cap:
                return True, f"今日盯市回撤 ({mtm_pnl:.2f}U, 已实现 {today_pnl:.2f}U) 触及单日最大风控熔断限额 ({_loss_cap}U｜MTM)"
        except Exception as e:
            return True, f"MTM 日亏损风控核算失败，安全暂停开仓: {e}"

    return False, ""
