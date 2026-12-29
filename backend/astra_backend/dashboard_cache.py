"""
Web Dashboard Application Module
"""
from __future__ import annotations
import hashlib
import logging
from typing import Any
from astra_backend.logging_setup import get_stdout_logger
from astra_backend.time_utils import (
    beijing_text,
    business_text,
    get_business_timezone,
    get_business_timezone_name,
    parse_instant,
)

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)
from astra_backend.dashboard_payload.collect import (  # noqa: E402
    collect_core_account_state,
)
from astra_backend.dashboard_payload.cache import (  # noqa: E402
    load_persisted_dashboard_cache as _core_load_persisted_dashboard_cache,
    persist_dashboard_cache as _core_persist_dashboard_cache,
    _inject_local_data_into_stale as _core__inject_local_data_into_stale,
)
from astra_backend.dashboard_payload.position_view import (  # noqa: E402
    collect_position_rows as _core_collect_position_rows,
)
from astra_backend.dashboard_payload.order_view import (  # noqa: E402
    collect_pending_order_rows as _core_collect_pending_order_rows,
)
from astra_backend.dashboard_payload.trade_stats import (  # noqa: E402
    aggregate_trade_stats as _core_aggregate_trade_stats,
    aggregate_bills_and_metrics,
)
from astra_backend.dashboard_payload.trader_leaderboard import (  # noqa: E402
    build_inst_leaderboard as _core_build_inst_leaderboard,
)
from astra_backend.dashboard_payload.integrity_sidecars import (  # noqa: E402
    merge_all_integrity_sidecars as _core_merge_all_integrity_sidecars,
)
from astra_backend.dashboard_payload.bills import (  # noqa: E402
    aggregate_bills as _core_aggregate_bills,
)
from astra_backend.dashboard_payload.algo_protection import (  # noqa: E402
    collect_algo_protection as _core_collect_algo_protection,
)
from astra_backend.dashboard_payload.cache_payload import (  # noqa: E402
    build_live_cache_payload as _core_build_live_cache_payload,
)
from astra_backend.dashboard_payload.reset_state import (  # noqa: E402
    read_reset_initial_state as _core_read_reset_initial_state,
)
from astra_backend.dashboard_payload.factors_view import (  # noqa: E402
    build_factors_list as _core_build_factors_list,
)
from astra_backend.dashboard_payload.ledger_view import (  # noqa: E402
    load_ledger_lifecycle_trades as _core_load_ledger_lifecycle_trades,
)
from astra_backend.dashboard_payload.local_reads import (  # noqa: E402
    load_local_reads as _core_load_local_reads,
)
from astra_backend.dashboard_payload.health import (  # noqa: E402
    load_trading_memory_md as _core_load_trading_memory_md,
    _memory_freshness_note as _core__memory_freshness_note,
    build_ai_health as _core_build_ai_health,
    _load_cross_venue_data as _core__load_cross_venue_data,
)
from astra_backend.dashboard_payload import read_json, read_text, read_text_lines
from scripts import okx_rest
from scripts.instrument_pool import load_instruments
from astra_backend.config import env_bool, env_str
from scripts.trader.entry_outcomes import with_entry_outcomes
import logging
import os
import json
import time
import datetime
import subprocess
import shutil
import asyncio
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 仓库根
DASHBOARD_DIR = os.path.join(BASE_DIR, "astra_backend")                    # 本包（模板/静态资源所在）
WORKSPACE_DIR = BASE_DIR
DATA_DIR = os.path.join(WORKSPACE_DIR, "data")
LOGS_DIR = os.path.join(WORKSPACE_DIR, "logs")

LEDGER_JSON_FILE = os.path.join(DATA_DIR, "trading_ledger.json")
# 导入期快照：确保测试期间即便 clear 环境变量也不会误触发台账自动同步
LEDGER_AUTOSYNC_ENABLED = not env_bool("ASTRA_LEDGER_SYNC_DISABLED", False)
LOG_FILE = os.path.join(LOGS_DIR, "ai_factor_trader.log")
NEWS_SENTIMENT_FILE = os.path.join(DATA_DIR, "news_sentiment.json")
REVIEW_JOURNAL_FILE = os.path.join(DATA_DIR, "trade_review_journal.json")
REPORT_JSON_FILE = os.path.join(DATA_DIR, "self_improvement_report.json")
POSITION_TRACKER_FILE = os.path.join(DATA_DIR, "position_trackers.json")
SNAPSHOTS_JSON_FILE = os.path.join(DATA_DIR, "snapshots.json")
STATE_JSON_FILE = os.path.join(DATA_DIR, "trading_state.json")
AI_DECISIONS_FILE = os.path.join(DATA_DIR, "ai_brain_decisions.json")
AI_HISTORY_FILE = os.path.join(DATA_DIR, "ai_brain_history.json")
AI_LAST_PROMPT_FILE = os.path.join(DATA_DIR, "ai_brain_last_prompt.txt")
FACTOR_LIBRARY_FILE = os.path.join(DATA_DIR, "factor_library_snapshot.json")
AI_MEMORY_MD_FILE = os.path.join(DATA_DIR, "AI_TRADING_MEMORY.md")


def load_trading_memory_md() -> str:

    return _core_load_trading_memory_md(AI_MEMORY_MD_FILE, DATA_DIR)


def _memory_freshness_note() -> str:

    return _core__memory_freshness_note(DATA_DIR)

DASHBOARD_CACHE_FILE = os.path.join(DATA_DIR, "dashboard_last_good.json")


from astra_backend.dashboard_payload.market import (  # noqa: E402
    get_target_instruments,
    _TRADER_CYCLE_MINUTES_MEMO,
    _trader_cycle_minutes,
    _safe_float,
    _is_meaningful_dashboard_snapshot,
    _global_env_axis,
    _load_portfolio_risk_data,
    _load_multi_venue_portfolio,
)
from astra_backend.dashboard_payload.factors import (  # noqa: E402
    _build_factors_from_local_files as _core__build_factors_from_local_files,
    _load_local_factor_library as _core__load_local_factor_library,
    enrich_position_risk_fields as _core_enrich_position_risk_fields,
    load_position_trackers as _core_load_position_trackers,
)


TARGET_INSTRUMENTS = load_instruments()


_NOT_READY_TEXT = "OKX API Key 未配置（NOT READY）：交易与账户查询已禁用"


def _not_ready_text() -> str:
    """Return edition-aware NOT READY message while preserving OKX constant contract."""
    try:
        from astra_backend.editions import get_edition

        spec = get_edition()
        if spec.venue == "okx":
            return _NOT_READY_TEXT
        return f"{spec.display_name} API Key 未配置（NOT READY）：交易与账户查询已禁用"
    except Exception:
        return _NOT_READY_TEXT


def _active_edition_venue() -> str:
    """Return active edition venue key (`okx` | `gate` | `binance`)."""
    try:
        from astra_backend.editions import active_venue

        return active_venue()
    except Exception:
        return "okx"


def _fetch_json(fn, *args, **kwargs):
    """V5 直签查询包装：返回 (ok, data, error)，语义对齐旧子进程查询。

    错误文本透传给页面 data_health.errors；未配置凭证时给出 NOT READY
    人话文案而不是 traceback。异常在并发线程池里被捕获，绝不冒泡。
    """
    try:
        return True, fn(*args, **kwargs), ""
    except okx_rest.OKXNotConfigured:
        return False, None, _not_ready_text()
    except Exception as exc:  # RuntimeError(OKX 码+msg)、网络错误等人话暴露
        return False, None, f"{type(exc).__name__}: {exc}"


def load_position_trackers():

    return _core_load_position_trackers(POSITION_TRACKER_FILE)


def enrich_position_risk_fields(positions, trackers=None):

    return _core_enrich_position_risk_fields(POSITION_TRACKER_FILE, positions, trackers)


def _load_local_factor_library():

    return _core__load_local_factor_library(FACTOR_LIBRARY_FILE)


def _build_factors_from_local_files(positions, timestamp_full):

    return _core__build_factors_from_local_files(FACTOR_LIBRARY_FILE, AI_DECISIONS_FILE, STATE_JSON_FILE, positions, timestamp_full)


def build_ai_health(ai_history_list):

    return _core_build_ai_health(DATA_DIR, ai_history_list)


def _inject_local_data_into_stale(stale, positions, timestamp_full):

    return _core__inject_local_data_into_stale(_load_local_factor_library, _load_cross_venue_data, _load_portfolio_risk_data, _build_factors_from_local_files, build_ai_health, load_trading_memory_md, NEWS_SENTIMENT_FILE, AI_HISTORY_FILE, REPORT_JSON_FILE, AI_LAST_PROMPT_FILE, LOG_FILE, LEDGER_JSON_FILE, stale, positions, timestamp_full)


def load_persisted_dashboard_cache():

    return _core_load_persisted_dashboard_cache(DASHBOARD_CACHE_FILE)


def persist_dashboard_cache(data):

    return _core_persist_dashboard_cache(DASHBOARD_CACHE_FILE, DATA_DIR, data)


_DASHBOARD_LOGGER = logging.getLogger("astra.dashboard_cache")
CACHE_DATA = load_persisted_dashboard_cache()
LAST_CACHE_TIME = 0
CACHE_LOCK = None
_CYCLE_LOCK = threading.Lock()
SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="dashboard_sync")
_BG_WORKER_THREAD = None
_BG_WORKER_RUNNING = False

def _dashboard_background_worker_loop():
    global _BG_WORKER_RUNNING
    # Initial small pause so server boots cleanly
    time.sleep(0.5)
    while _BG_WORKER_RUNNING:
        try:
            update_cache_cycle()
        except Exception as exc:
            _DASHBOARD_LOGGER.warning("dashboard background refresh cycle failed: %s", exc)
        # Refresh every 2 seconds in background
        time.sleep(2.0)

def start_dashboard_background_worker():
    global _BG_WORKER_THREAD, _BG_WORKER_RUNNING
    if _BG_WORKER_THREAD is None or not _BG_WORKER_THREAD.is_alive():
        _BG_WORKER_RUNNING = True
        _BG_WORKER_THREAD = threading.Thread(
            target=_dashboard_background_worker_loop,
            daemon=True,
            name="dashboard_cache_worker"
        )
        _BG_WORKER_THREAD.start()

def stop_dashboard_background_worker():
    global _BG_WORKER_RUNNING
    _BG_WORKER_RUNNING = False

_CACHE_LOCK_LOOP = None


def get_cache_lock():
    global CACHE_LOCK, _CACHE_LOCK_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if CACHE_LOCK is None or (loop is not None and _CACHE_LOCK_LOOP is not loop):
        CACHE_LOCK = asyncio.Lock()
        _CACHE_LOCK_LOOP = loop
    return CACHE_LOCK


def _fetch_paginated_bills(*, reset_time_str: str, tz_beijing, datetime_mod, max_pages: int = 5):
    """分页拉取 OKX 近期账单（每页最多 100 条），避免成交笔数多时真实手续费被单页截断。"""
    ok, first_page, err = _fetch_json(okx_rest.bills, limit=100)
    if not ok:
        return False, [], err
    all_rows = list(first_page) if isinstance(first_page, list) else []
    if len(all_rows) < 100:
        return True, all_rows, ""
    seen_ids = {str(r.get("billId")) for r in all_rows if isinstance(r, dict) and r.get("billId")}
    cursor = str((all_rows[-1] or {}).get("billId") or "") if isinstance(all_rows[-1], dict) else ""
    for _ in range(max(0, int(max_pages) - 1)):
        if not cursor:
            break
        # 检查当前末尾时间是否已早于重置基准时间
        try:
            last_ts = int((all_rows[-1] or {}).get("ts", 0) or 0) / 1000.0
            last_dt_obj = datetime_mod.datetime.fromtimestamp(last_ts, tz=tz_beijing)
            last_dt = last_dt_obj.strftime("%Y-%m-%d %H:%M:%S")
            reset_dt = parse_instant(reset_time_str)
            if reset_dt is not None and last_dt_obj < reset_dt:
                break
            if reset_dt is None and reset_time_str and last_dt < reset_time_str:
                break
        except (TypeError, ValueError) as exc:
            _logger.debug("Bills cutoff check skipped: %s", exc)
        p_ok, page, _ = _fetch_json(okx_rest.bills, limit=100, after=cursor)
        if not p_ok or not isinstance(page, list) or not page:
            break
        added = 0
        for row in page:
            if not isinstance(row, dict):
                continue
            bid = str(row.get("billId") or "")
            if bid and bid in seen_ids:
                continue
            if bid:
                seen_ids.add(bid)
            all_rows.append(row)
            added += 1
        next_cursor = str((page[-1] or {}).get("billId") or "") if isinstance(page[-1], dict) else ""
        if len(page) < 100 or added == 0 or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return True, all_rows, ""


def _load_cross_venue_data() -> dict:

    return _core__load_cross_venue_data(DATA_DIR, AI_DECISIONS_FILE)


def update_cache_cycle():
    with _CYCLE_LOCK:
        _update_cache_cycle_unlocked()


def _update_cache_cycle_unlocked():
    global CACHE_DATA, LAST_CACHE_TIME
    tz_beijing = get_business_timezone()
    now_bj = datetime.datetime.now(tz_beijing)
    today_bj_str = now_bj.strftime("%Y-%m-%d")
    timestamp_full = now_bj.isoformat(timespec="seconds")

    source_errors = []
    _NOT_READY_TEXT = _not_ready_text()

    # Parallel Phase 1: Fetch Balance, Positions, and Maker Orders concurrently
    (_private_not_ready, avail_eq, balance_ok, cash_bal, long_count, orders_data, pending_orders_list, positions, positions_ok, short_count, total_eq, total_pos_upl, trackers, upl_acc) = collect_core_account_state(
        source_errors=source_errors,
        tz_beijing=tz_beijing,
        ThreadPoolExecutor=ThreadPoolExecutor,
        _NOT_READY_TEXT=_NOT_READY_TEXT,
        _core_collect_pending_order_rows=_core_collect_pending_order_rows,
        _core_collect_position_rows=_core_collect_position_rows,
        _fetch_json=_fetch_json,
        datetime=datetime,
        load_instruments=load_instruments,
        load_position_trackers=load_position_trackers,
        okx_rest=okx_rest    )

    # A failed core account query must never overwrite last-known-good data with zeros.
    if not balance_ok or not positions_ok:
        if _is_meaningful_dashboard_snapshot(CACHE_DATA):
            stale = dict(CACHE_DATA)
            stale_positions = (stale.get("positions_summary") or {}).get("items", [])
            enrich_position_risk_fields(stale_positions, trackers)
            # 陈旧分支是**上次成功载荷的拷贝**，会带着 `is_stale=False`
            # ⇒ 必须显式改真，否则前端永远看不出这是旧数据。
            _stale_status = "NOT_READY" if _private_not_ready else "STALE"
            stale["is_stale"] = True
            stale["data_health"] = {
                "status": _stale_status,
                "partial": True,
                "errors": source_errors,
                "message": _NOT_READY_TEXT if _private_not_ready else None,
                "last_success_at": CACHE_DATA.get("timestamp"),
                "attempted_at": timestamp_full,
                "timezone": get_business_timezone_name(),
                "cache_age_seconds": max(0.0, round(time.time() - LAST_CACHE_TIME, 1)) if LAST_CACHE_TIME > 0 else None,
            }
            # Inject local-only data that does not depend on OKX private API.
            # factor_library, factors, news, review, logs, trades etc. are
            # read from local files and should always be fresh even in STALE mode.
            _inject_local_data_into_stale(stale, stale_positions, timestamp_full)
            CACHE_DATA = stale
            LAST_CACHE_TIME = time.time()
            return
        CACHE_DATA = {
            "timestamp": timestamp_full,
            "data_health": {
                "status": "NOT_READY" if _private_not_ready else "OFFLINE",
                "partial": True,
                "errors": source_errors,
                "message": _NOT_READY_TEXT if _private_not_ready else None,
                "timezone": get_business_timezone_name(),
            },
            "account": {}, "today_stats": {}, "performance": {},
            "positions_summary": {"total": 0, "max_positions": len(load_instruments()), "items": []},
            "factors": [], "trades": [], "logs": [], "snapshots": [],
        }
        LAST_CACHE_TIME = time.time()
        return

    # Parallel Phase 2: Exchange algo orders for live TP/SL protection
    _core_collect_algo_protection(positions, source_errors, _fetch_json,
                                  enrich_position_risk_fields, trackers)
    # 3. Read Reset Initial State
    reset_time_str, initial_capital_val = _core_read_reset_initial_state(DATA_DIR)
    bills_reset_time_str = business_text(reset_time_str) or reset_time_str
    # 4. Load Bills and Real Order-Level Ledger (paginated up to 500 bills to avoid 100-row fee truncation)
    bills_ok, bills_data, bills_error = _fetch_paginated_bills(
        reset_time_str=bills_reset_time_str, tz_beijing=tz_beijing, datetime_mod=datetime
    )
    if not bills_ok:
        source_errors.append(f"bills: {bills_error}")
        bills_data = []
    
    # Process Real Orders Aggregation (Minute + Inst + Action)
    # 六项初值由 `_core_aggregate_bills` 内部建立并随返回值给出，此处不再重复初始化。
    (all_closed, all_loss_amt, all_loss_trades, all_win_amt, all_win_rate, all_win_trades, avg_loss, avg_win, cum_roi_pct, cum_total_fees, funding_history_list, inst_leaderboard, profit_factor, today_fees, today_funding, today_loss_trades, today_net_realized_pnl, today_realized_gross, today_win_rate, today_win_trades, total_cum_net_pnl, total_cum_realized_pnl) = aggregate_bills_and_metrics(
        bills_data=bills_data,
        initial_capital_val=initial_capital_val,
        reset_time_str=reset_time_str,
        today_bj_str=today_bj_str,
        total_eq=total_eq,
        total_pos_upl=total_pos_upl,
        tz_beijing=tz_beijing,
        _core_aggregate_bills=_core_aggregate_bills,
        _core_aggregate_trade_stats=_core_aggregate_trade_stats,
        _core_build_inst_leaderboard=_core_build_inst_leaderboard,
        datetime=datetime    )

    # 5. Load Log Lines (redact credentials/tokens before exposing to public dashboard)
    from astra_backend.logging_setup import redact_sensitive_text
    log_lines = [redact_sensitive_text(line) for line in read_text_lines(LOG_FILE, 60)]

    # 6. Read Trading State & AI Brain LLM Decisions
    factors_list, state_data = _core_build_factors_list(
        AI_DECISIONS_FILE, STATE_JSON_FILE, FACTOR_LIBRARY_FILE, positions, timestamp_full)
    # 7. Read Ledger Lifecycle Trades for Table
    valid_ledger_trades, trades_table = _core_load_ledger_lifecycle_trades(
        LEDGER_JSON_FILE, WORKSPACE_DIR, LEDGER_AUTOSYNC_ENABLED, reset_time_str)
    # 8-10. 本地读取
    _local = _core_load_local_reads(
        REPORT_JSON_FILE, SNAPSHOTS_JSON_FILE, NEWS_SENTIMENT_FILE, AI_LAST_PROMPT_FILE,
        AI_HISTORY_FILE, FACTOR_LIBRARY_FILE, load_trading_memory_md,
        reset_time_str, initial_capital_val, total_eq, timestamp_full,
    )
    adaptive_cfg = _local["adaptive_cfg"]
    ai_history_list = with_entry_outcomes(_local["ai_history_list"], DATA_DIR)
    ai_last_prompt_text = _local["ai_last_prompt_text"]
    ai_memory_md_content = _local["ai_memory_md_content"]
    disk_free_gb = _local["disk_free_gb"]
    factor_lib_snapshot = _local["factor_lib_snapshot"]
    news_data = _local["news_data"]
    review_data = _local["review_data"]
    snapshots_list = _local["snapshots_list"]

    # 合并完整性旁车错误到 source_errors（先台账同步状态，再 AI 连续失败）
    _core_merge_all_integrity_sidecars(source_errors, DATA_DIR, datetime=datetime)

    # 台账可用时以 ledger_today_stats 作为今日已实现盈亏主口径，不可用时回退 bills 聚合（字段值 ledger_multi_venue 保持契约）
    _today_stats_source = "okx_bills_degraded"
    if valid_ledger_trades:
        try:
            from astra_backend.execution.circuit_breaker import ledger_today_stats
            try:
                _kpi_env = _global_env_axis()
            except Exception:
                _kpi_env = ""
            _ts_led = ledger_today_stats(valid_ledger_trades, _kpi_env, today_bj_str)
            if _ts_led.get("invalid_rows"):
                raise ValueError("incomplete ledger amounts")
            today_realized_gross = _ts_led["realized_gross"]
            today_fees = _ts_led["fees_paid"]
            today_net_realized_pnl = _ts_led["net_realized"]
            today_win_trades = _ts_led["win_trades"]
            today_loss_trades = _ts_led["loss_trades"]
            today_win_rate = _ts_led["win_rate"]
            _today_stats_source = "ledger_multi_venue"
        except Exception as _ts_exc:
            source_errors.append("ledger: 今日统计不完整，已切换至账单")
            _out_log.warning("[KPI] warn 今日统计台账口径失败，回退 OKX bills: %s", _ts_exc)

    new_data = _core_build_live_cache_payload(
        _load_cross_venue_data=_load_cross_venue_data, _load_multi_venue_portfolio=_load_multi_venue_portfolio, _load_portfolio_risk_data=_load_portfolio_risk_data,
        _today_stats_source=_today_stats_source, _trader_cycle_minutes=_trader_cycle_minutes, adaptive_cfg=adaptive_cfg,
        ai_history_list=ai_history_list, ai_last_prompt_text=ai_last_prompt_text, ai_memory_md_content=ai_memory_md_content,
        all_closed=all_closed, all_loss_amt=all_loss_amt, all_loss_trades=all_loss_trades,
        all_win_amt=all_win_amt, all_win_rate=all_win_rate, all_win_trades=all_win_trades,
        avail_eq=avail_eq, avg_loss=avg_loss, avg_win=avg_win,
        build_ai_health=build_ai_health, cash_bal=cash_bal, cum_roi_pct=cum_roi_pct,
        cum_total_fees=cum_total_fees, disk_free_gb=disk_free_gb, factor_lib_snapshot=factor_lib_snapshot,
        factors_list=factors_list, funding_history_list=funding_history_list, initial_capital_val=initial_capital_val,
        inst_leaderboard=inst_leaderboard, load_instruments=load_instruments, log_lines=log_lines,
        long_count=long_count, news_data=news_data, orders_data=orders_data,
        pending_orders_list=pending_orders_list, positions=positions, profit_factor=profit_factor,
        review_data=review_data, short_count=short_count, snapshots_list=snapshots_list,
        source_errors=source_errors, state_data=state_data, timestamp_full=timestamp_full,
        today_bj_str=today_bj_str, today_fees=today_fees, today_funding=today_funding,
        today_loss_trades=today_loss_trades, today_net_realized_pnl=today_net_realized_pnl, today_realized_gross=today_realized_gross,
        today_win_rate=today_win_rate, today_win_trades=today_win_trades, total_cum_net_pnl=total_cum_net_pnl,
        total_cum_realized_pnl=total_cum_realized_pnl, total_eq=total_eq, total_pos_upl=total_pos_upl,
        trades_table=trades_table, upl_acc=upl_acc,
    )
    try:
        from scripts.ledger.canonical import canonicalize_ledger_rows, infer_side_code
        for _pos in (new_data.get("positions_summary") or {}).get("items") or []:
            if isinstance(_pos, dict):
                _pos.setdefault("side_code", infer_side_code(_pos))
        canonicalize_ledger_rows(new_data.get("trades"))
    except Exception as exc:
        _logger.debug("Canonicalize dashboard ledger rows skipped: %s", exc)
    try:
        from astra_backend.llm_manager import get_active_llm_runtime
        active_llm_info = get_active_llm_runtime()
        new_data["llm_runtime"] = {
            "model": active_llm_info.get("model", ""),
            "provider_name": active_llm_info.get("provider_name", "Default"),
            "reasoning_effort": active_llm_info.get("reasoning_effort", "high"),
            "api_format": active_llm_info.get("api_format", "openai_chat"),
        }
    except Exception:
        new_data["llm_runtime"] = {
            "model": env_str("LLM_MODEL", ""),
            "provider_name": "Default",
            "reasoning_effort": env_str("LLM_REASONING_EFFORT", "high"),
            "api_format": "openai_chat",
        }
    # 看板与决策侧统一口径，不再输出全市场宏观体制估算字段
    new_data.pop("market_regime", None)
    _active_venue = _active_edition_venue()
    try:
        from scripts.okx_runtime import current_environment
        _okx_mode = str(current_environment().mode or "demo").lower()
        # 保持环境快照契约字段完整（单所专版下 is_mixed_environment 恒为 False）
        new_data["environment"] = _okx_mode
        new_data["venue_environments"] = {_active_venue: _okx_mode}
        new_data["is_mixed_environment"] = False
        if isinstance(new_data.get("account"), dict):
            new_data["account"]["environment"] = _okx_mode
    except Exception:
        new_data["environment"] = "demo"
        new_data["venue_environments"] = {_active_venue: "demo"}
        new_data["is_mixed_environment"] = False
    CACHE_DATA = new_data
    persist_dashboard_cache(new_data)
    LAST_CACHE_TIME = time.time()

# 默认返回瘦身后的载荷并通过 _trimmed / _meta.omitted 留痕（完整载荷通过 /api/all?full=1 获取）
from astra_backend.dashboard_payload.slim import (  # noqa: E402
    SLIM_HISTORY_DROP_KEYS,
    SLIM_HISTORY_FULL_ENTRIES,
    SLIM_LOGS,
    SLIM_TRADES,
    slim_payload,
)


async def refresh_cache_if_needed(ttl_seconds: float = 3.0):
    global LAST_CACHE_TIME, CACHE_DATA
    if time.time() - LAST_CACHE_TIME <= ttl_seconds and CACHE_DATA:
        return CACHE_DATA
    lock = get_cache_lock()
    async with lock:
        if time.time() - LAST_CACHE_TIME <= ttl_seconds and CACHE_DATA:
            return CACHE_DATA
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(SYNC_EXECUTOR, update_cache_cycle)
        return CACHE_DATA

# Auto-start background worker to keep in-memory cache pre-warmed
start_dashboard_background_worker()


# 实时公开轮询接口实现（路由注册位于 routers/dashboard.py）

def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if candidate == "*" or candidate.removeprefix("W/").strip() == target:
            return True
    return False


_SERIALIZED_CACHE: dict[bool, tuple[Any, Any, int, bytes, str]] = {}


class _PreSerializedJSONResponse(JSONResponse):
    """JSONResponse carrying already-serialized UTF-8 bytes to avoid re-encoding per request."""

    def render(self, content: Any) -> bytes:
        return content if isinstance(content, (bytes, bytearray)) else super().render(content)


def _get_serialized_all_payload(data: dict[str, Any], *, full: bool) -> tuple[bytes, str]:
    ts = data.get("timestamp") if isinstance(data, dict) else None
    size = len(data) if isinstance(data, dict) else -1
    cached = _SERIALIZED_CACHE.get(full)
    if cached is not None and cached[0] is data and cached[1] == ts and cached[2] == size:
        return cached[3], cached[4]
    payload = data if full else slim_payload(data)
    body = JSONResponse(payload).body
    etag = f'W/"{hashlib.blake2b(body, digest_size=12).hexdigest()}"'
    _SERIALIZED_CACHE[full] = (data, ts, size, body, etag)
    return body, etag


async def get_all_data(full: bool = False, if_none_match: str | None = None):
    global CACHE_DATA, LAST_CACHE_TIME
    # Return pre-warmed in-memory snapshot immediately (<1ms)
    if not CACHE_DATA or time.time() - LAST_CACHE_TIME > 5.0:
        data = await refresh_cache_if_needed(1.5)
    else:
        data = CACHE_DATA
    cache_control = "public, max-age=0, s-maxage=2, stale-while-revalidate=5"
    body, etag = _get_serialized_all_payload(data, full=full)
    if _etag_matches(if_none_match, etag):
        return Response(
            status_code=304,
            headers={"Cache-Control": cache_control, "ETag": etag},
        )
    return _PreSerializedJSONResponse(
        content=body,
        headers={"Cache-Control": cache_control, "ETag": etag},
    )


async def get_overview():
    global CACHE_DATA, LAST_CACHE_TIME
    if not CACHE_DATA or time.time() - LAST_CACHE_TIME > 12.0:
        data = await refresh_cache_if_needed(2.5)
    else:
        data = CACHE_DATA
    return JSONResponse(
        data,
        headers={"Cache-Control": "public, max-age=1, s-maxage=3, stale-while-revalidate=5"},
    )
