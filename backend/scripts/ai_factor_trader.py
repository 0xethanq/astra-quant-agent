#!/usr/bin/env python3
"""ASTRA High-Alpha Quantitative Multi-Factor Trading Matrix & Execution Engine."""

from functools import partial
import logging
import os
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.execution.entry_health import EntryHealthGate

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

try:
    from astra_backend.version import __version__
except Exception:
    __version__ = "7.6.0"

from astra_backend.editions import EDITIONS as _EDITIONS, active_venue as _active_venue
from astra_backend.time_utils import beijing_day

# 纯信号逻辑 re-export（保持门面导入契约不变）
from scripts.trader.signals import ASSET_CLASS_PROFILES, clamp, evaluate_asset_signal as _evaluate_asset_signal  # noqa: F401
from scripts.trader.reservation_reconcile import utc_age_seconds as _rr_utc_age_seconds, reconcile_reservation_ledger as _rr_reconcile
from scripts.trader.position_mgmt import execute_ai_position_management as _execute_ai_position_management_impl
from scripts.trader.leverage import clamp_ai_leverage
from scripts.trader.sizing import size_for_decision
from scripts.trader.cycle_stages import (
    cycle_disclosure_payload, cycle_disclosure_summary, data_shape_preflight_stage,
    fetch_positions_and_reconcile, fetch_universe_and_manage_positions,
    persist_state_and_sync_ledger, preflight_reconcile_and_housekeeping,
    refresh_cycle_account_state, scan_risk_gates_and_ai_brain, write_cycle_disclosure_snapshot,
)
from scripts.trader.cycle_orchestrator import (
    cancel_pending_limits_stage as _cancel_pending_limits_stage,
    collect_phase2_alerts_and_maybe_refresh as _collect_phase2_alerts_and_maybe_refresh,
    evaluate_pause_and_cadence_throttle as _evaluate_pause_and_cadence_throttle,
    execution_lock as _execution_lock_impl, maybe_cleanup_flat_protection as _maybe_cleanup_flat_protection,
    reconcile_outcomes_safe as _reconcile_outcomes_safe,
    refresh_locked_account_state as _refresh_locked_account_state,
    resolve_exec_lock_file as _resolve_exec_lock_file_impl, run_event_wakeup_gate as _run_event_wakeup_gate,
    run_execute_portfolio as _run_execute_portfolio, run_single_trader_cycle as _run_single_trader_cycle,
    run_stage5_reversal_step as _run_stage5_reversal_step, slot_guard_should_skip as _slot_guard_should_skip_impl,
)
from scripts.trader.state_snapshot import (
    UnreadableTrackers,
    emit_cycle_disclosure as _emit_cycle_disclosure,
    emit_entry_diagnostics_and_outcomes as _emit_entry_diagnostics_and_outcomes,
    load_trackers_state as _load_trackers_state, preserve_file_owner as _preserve_file_owner_impl,
    prune_trackers_state as _prune_trackers_state, record_signal_snapshot_to_journal as _record_signal_snapshot_to_journal,
    resolve_instrument_profile as _resolve_instrument_profile, save_trackers_state as _save_trackers_state,
)
from scripts.trader.entry_execution import execute_entry_scan
from scripts.trader.cycle_helpers import (
    archive_snapshot_and_shadow_eval as _archive_snapshot_impl, clean_diagnostic_reason as _clean_diagnostic_reason_impl,
    evaluate_event_wakeup as _evaluate_event_wakeup_impl, format_entry_diagnostics as _format_entry_diagnostics_impl,
    should_throttle_ai_cadence as _should_throttle_ai_cadence_impl,
)
from scripts.trader.position_exit import manage_position_tp_and_trailing as _position_exit_manage
from scripts.trader.order_submit import submit_protected_limit_order as _order_submit_protected
from scripts.trader.routing_policy import (
    confirm_signal_reservation_impl as _confirm_signal_reservation_impl,
    estimate_margin_usdt as _routing_policy_estimate_margin, load_preferred_venue as _routing_policy_load_pref,
    load_routing_mode as _routing_policy_load_mode, portfolio_budget_guard as _routing_policy_budget_guard,
    portfolio_risk_budget_usdt as _routing_policy_risk_budget,
    release_signal_reservation_impl as _release_signal_reservation_impl,
    route_and_reserve_signal as _routing_policy_route,
)
from scripts.trader.venue_query import (
    close_position_confirmed as _venue_query_close_confirmed, fetch_other_venue_positions as _venue_query_other_positions,
    query_positions as _venue_query_positions, venue_execution_ready as _venue_query_exec_ready,
    _venue_health_stamp as _venue_query_health_stamp,
)
from scripts.trader.cloud_protection import (
    _live_oco_coverage as _cloud_protection_coverage, confirm_filled_position_protection as _confirm_filled_position_protection_impl,
    ensure_cloud_position_protection as _cloud_protection_ensure, sync_cloud_algo_stop as _cloud_protection_sync_stop,
)
from scripts.trader.entry_outcomes import record_entry_outcomes, reconcile_entry_outcomes
from scripts.trader.order_lifecycle import (
    cancel_expired_or_drifted_limit_orders, clean_stale_open_orders as _order_lifecycle_clean,
    reconcile_pending_orders as _order_lifecycle_reconcile,
)
from scripts.trader.session import resolve_session as _session_resolve, session_state_summary as _session_summary
from astra_backend.trading_session_store import load_trading_session as _load_trading_session
from scripts.trader.ledger_writer import record_open_intent as _ledger_writer_intent, record_trade as _ledger_writer_trade
from scripts.trader.signal_snapshot import build_signal_snapshot as _signal_snapshot_build
from scripts.trader.close_evidence import (
    append_close_evidence as _close_evidence_append, build_close_evidence as _close_evidence_build,
    resolve_decision_attribution as _resolve_decision_attribution,
)
from scripts.trader.circuit_guard import (
    check_black_swan_sentinel as _circuit_guard_sentinel, is_circuit_breaker_active as _circuit_guard_breaker,
)
from scripts.trader.data_shape import validate_intents_file, validate_trackers_file
from scripts.trader.cycle_snapshot import build_state_payload, venue_position_span
from scripts.trader.notifications import entry_action_message, entry_failure_message, trade_open_kwargs, venue_executed_facts
from scripts.trader.order_intent import build_order_intent, resolve_entry_prices
from scripts.trader.pyramiding import pyramiding_gate
from scripts.trader.brackets import normalize_bracket_prices
from scripts.trader.gates import (
    equity_margin_cap as _equity_margin_cap_impl, is_tradfi_market_liquid as _is_tradfi_market_liquid_impl,
    order_margin_gate as _order_margin_gate_impl,
)
from scripts.trader.factors import fetch_single_instrument_data as _fetch_single_instrument_data
from scripts.trader.position_universe import (
    collect_okx_position_payloads as _collect_okx_position_payloads,
)
from scripts.trader.protection import (
    ai_tightens_stop, close_fee as _close_fee, close_trade_payload as _close_trade_payload,
    protection_signals, ratcheted_trailing_stop,
)

# 决策面路由与预算预留按模块绑定名引用，支持测试隔离替换
from astra_backend import risk_reservation
from astra_backend.exchanges import canonical_base
from astra_backend.exchanges import registry as venue_registry
from astra_backend.exchanges import routing_policy

# 必须以 scripts.okx_runtime 包路径导入，确保与 okx_rest 共享同一个冻结环境状态
from scripts.okx_runtime import (
    current_environment, freeze_environment as freeze_okx_environment,
    selected_environment, unfreeze_environment as unfreeze_okx_environment,
)
import datetime
import json
import math
import subprocess
import tempfile
import time
import urllib.request
import warnings
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple
from scripts.market_data_service import fetch_candles, fetch_ticker, market_health
import scripts.okx_rest as okx_rest

from scripts.risk_constants import (
    DAILY_LOSS_EQUITY_RATIO, MAX_CONCURRENT_POSITIONS_CAP, MAX_DAILY_LOSS_USDT, MAX_LEVERAGE,
    MAX_MARGIN_EQUITY_RATIO, MAX_SCALE_IN_COUNT, MAX_SINGLE_ASSET_MARGIN, MIN_ENTRY_CONFIDENCE,
    MIN_LEVERAGE, MIN_SCALE_IN_CONFIDENCE, MIN_SCALE_IN_PROFIT_RATIO, RISK_PER_TRADE_EQUITY_RATIO,
    SINGLE_ASSET_EQUITY_RATIO, STOP_COOLDOWN_MINUTES, TIME_STOP_ATR_BAND, TIME_STOP_HOURS,
    effective_daily_loss_limit, effective_max_positions, effective_single_asset_margin,
)

from astra_backend.config import env_int, env_str, resolve_data_dir

WORKSPACE_DIR = str(_PROJECT_ROOT)
DATA_DIR = str(resolve_data_dir(_PROJECT_ROOT))
LOGS_DIR = os.path.join(WORKSPACE_DIR, "logs")

LEDGER_JSON_FILE = os.path.join(DATA_DIR, "trading_ledger.json")
# 周期收尾的台账/DB spawn 总闸（模块导入时快照——测试用
# patch.dict(clear=True) 清空环境也抹不掉）。生产不设 ASTRA_LEDGER_SYNC_DISABLED。
LEDGER_AUTOSYNC_ENABLED = env_str("ASTRA_LEDGER_SYNC_DISABLED").strip().lower() not in ("1", "true", "yes")
LOG_FILE = os.path.join(LOGS_DIR, "ai_factor_trader.log")
POSITION_TRACKER_FILE = os.path.join(DATA_DIR, "position_trackers.json")
# 信号日记路径由 _signal_journal_file() 在调用期解析 DATA_DIR，避免导入期固定路径
STOP_COOLDOWN_FILE = os.path.join(DATA_DIR, "stop_cooldown.json")
write_market_data_health_snapshot = market_health.write_snapshot
CIRCUIT_BREAKER_FILE = os.path.join(DATA_DIR, "circuit_breaker.json")
NEWS_SENTIMENT_FILE = os.path.join(DATA_DIR, "news_sentiment.json")
AI_POSITION_MANAGEMENT_FILE = os.path.join(DATA_DIR, "ai_position_management.json")
TRADER_LOCK_FILE = os.path.join(DATA_DIR, ".ai_factor_trader.lock")
_DEFAULT_TRADER_LOCK_FILE = TRADER_LOCK_FILE
TRADER_EXEC_LOCK_FILE = os.path.join(DATA_DIR, ".ai_trade_exec.lock")
_DEFAULT_TRADER_EXEC_LOCK_FILE = TRADER_EXEC_LOCK_FILE
TRADER_SLOT_FILE = os.path.join(DATA_DIR, ".ai_factor_trader_slot.json")

try:
    from scripts.db_manager import record_trade_sqlite
    from scripts.qq_notifier import notify_trade_open, notify_trade_close
    from scripts.ai_brain_trader import execute_batch_ai_brain_cycle, get_latest_ai_decision, read_cycle_health
except Exception:
    record_trade_sqlite = None
    notify_trade_open = None
    notify_trade_close = None
    execute_batch_ai_brain_cycle = None
    get_latest_ai_decision = None
    read_cycle_health = None

from scripts.instrument_pool import load_instruments, pool_is_trustworthy, pool_state

TARGET_INSTRUMENTS = load_instruments()

# 并发/同向持仓上限：后台风控管理页可配 (ASTRA_MAX_CONCURRENT_POSITIONS=0 表示自动跟随标的池容量)
MAX_CONCURRENT_POSITIONS, MAX_SAME_DIRECTION_POSITIONS = effective_max_positions(len(TARGET_INSTRUMENTS))
TAKER_FEE_RATE = 0.0005
MAKER_FEE_RATE = 0.0002 # Limit Order Maker Fee (60% Lower Than Market Taker)
# 单笔风险额、数量量化与可用余额上限复用 astra_backend.execution 单一实现
from astra_backend.execution import effective_risk_per_trade, max_size_within_margin, quantize_size
from astra_backend.file_locks import file_lock
from astra_backend.execution.cooldowns import (
    add_stop_cooldown as _cooldowns_add,
    is_in_stop_cooldown as _cooldowns_is_in,
    load_stop_cooldowns as _cooldowns_load,
    read_stop_cooldowns_state as _cooldowns_read_state,
)

def order_margin_gate(planned_margin: float, *, size: float, price: float, ct_val: float,
                      leverage: float, usdt_available: float) -> float:
    """下单保证金闸门，实现见 scripts/trader/gates.py；风控常量在调用期读取。"""
    return _order_margin_gate_impl(
        planned_margin, size=size, price=price, ct_val=ct_val, leverage=leverage,
        usdt_available=usdt_available, max_single_asset_margin=MAX_SINGLE_ASSET_MARGIN,
        max_margin_equity_ratio=MAX_MARGIN_EQUITY_RATIO,
    )


def equity_margin_cap(usdt_available: float) -> float:
    return _equity_margin_cap_impl(usdt_available, max_margin_equity_ratio=MAX_MARGIN_EQUITY_RATIO)


def is_tradfi_market_liquid(asset_type: str) -> bool:
    return _is_tradfi_market_liquid_impl(asset_type)


def fetch_candles_direct(inst_id: str, bar: str = "15m", limit: int = 45):
    return fetch_candles(inst_id, bar=bar, limit=limit)


def load_trackers():
    return _load_trackers_state(POSITION_TRACKER_FILE)


def save_trackers(trackers):
    _save_trackers_state(trackers, tracker_file=POSITION_TRACKER_FILE, write_json=_atomic_write_json)


def _preserve_file_owner(tmp_path: str, target_path: str) -> None:
    _preserve_file_owner_impl(tmp_path, target_path, os_mod=os)


def _atomic_write_json(path, payload):
    _dir = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + "-", dir=_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        _preserve_file_owner(tmp, path)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def _read_stop_cooldowns_state():
    return _cooldowns_read_state(STOP_COOLDOWN_FILE)


def load_stop_cooldowns():
    return _cooldowns_load(STOP_COOLDOWN_FILE)


def add_stop_cooldown(inst_id: str, side: str, reason: str = "止损冷却"):
    env = current_environment()
    return _cooldowns_add(
        inst_id, side, STOP_COOLDOWN_FILE, reason=reason, lock=file_lock, atomic_write_json=_atomic_write_json,
        environment=env.mode, account=getattr(env, "identity", None))


def is_in_stop_cooldown(inst_id: str, side: str) -> bool:
    return _cooldowns_is_in(inst_id, side, STOP_COOLDOWN_FILE, STOP_COOLDOWN_MINUTES * 60, environment=current_environment().mode)


def instrument_profile(inst: dict[str, Any], asset_type: str = "crypto") -> dict[str, Any]:
    return _resolve_instrument_profile(inst, asset_type, asset_class_profiles=ASSET_CLASS_PROFILES, logger=_logger)


def load_adaptive_config():
    return {}


def _run_captured(script, label=None, timeout=15):
    from astra_backend.spawn import run_script
    return run_script(script, timeout=60 if timeout == 15 and "sync_full_ledger" in str(script) else timeout, label=label)


_BROKEN_VENUES: set = set()


def clean_stale_open_orders(keep_ord_ids: Optional[set] = None) -> Tuple[bool, str]:
    return _order_lifecycle_clean(
        keep_ord_ids, load_open_intents=load_open_intents, OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS,
        _BROKEN_VENUES=_BROKEN_VENUES, current_environment=current_environment,
        load_instruments=load_instruments, okx_rest=okx_rest, venue_registry=venue_registry)


OPEN_INTENT_FILE = os.path.join(DATA_DIR, "open_order_intents.json")
OPEN_INTENT_TTL_MS = 6 * 3600 * 1000
RECONCILE_REASON_ORPHAN = "无对应意图"
RECONCILE_REASON_SIDE_MISMATCH = "方向不一致"
RECONCILE_REASON_INTENT_STALE = "周期意图已失效"


def record_open_intent(inst_id: str, side: str, ts_ms: int = None, *, entry_plan=None) -> None:
    return _ledger_writer_intent(
        inst_id, side, ts_ms, OPEN_INTENT_FILE=OPEN_INTENT_FILE,
        OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS, _atomic_write_json=_atomic_write_json, entry_plan=entry_plan)

class OpenIntentsUnreadable(RuntimeError):
    """本地开仓意图**存在却读不出来**。"""


def load_open_intents() -> List[Dict[str, Any]]:
    """读取本地开仓意图列表（不做 TTL 过滤，过期判定由对账阶段完成）。"""
    if not os.path.exists(OPEN_INTENT_FILE):
        return []
    try:
        with open(OPEN_INTENT_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        raise OpenIntentsUnreadable(f"读取本地意图失败: {e!r}") from e
    if not isinstance(raw, list):
        raise OpenIntentsUnreadable(f"意图文件结构应为 list，实为 {type(raw).__name__}")
    return [i for i in raw if isinstance(i, dict) and i.get("instId")]


def _order_pos_side(side: str) -> str:
    return "long" if str(side).lower() == "buy" else "short"


def reconcile_pending_orders(trackers: Dict[str, Any] = None, now_ms: int = None, pending: List[Dict[str, Any]] = None) -> Tuple[bool, set]:
    return _order_lifecycle_reconcile(
        trackers, now_ms, pending, _order_pos_side=_order_pos_side, load_open_intents=load_open_intents,
        load_trackers=load_trackers, OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS,
        RECONCILE_REASON_SIDE_MISMATCH=RECONCILE_REASON_SIDE_MISMATCH,
        RECONCILE_REASON_INTENT_STALE=RECONCILE_REASON_INTENT_STALE,
        RECONCILE_REASON_ORPHAN=RECONCILE_REASON_ORPHAN, okx_rest=okx_rest)


def check_black_swan_sentinel() -> Tuple[bool, str]:
    return _circuit_guard_sentinel(fetch_candles_direct=fetch_candles_direct, news_sentiment_file=NEWS_SENTIMENT_FILE)


def is_circuit_breaker_active(usdt_available: float = None, *, open_positions=None):
    return _circuit_guard_breaker(
        usdt_available, circuit_breaker_file=CIRCUIT_BREAKER_FILE, ledger_json_file=LEDGER_JSON_FILE,
        current_environment=current_environment, effective_daily_loss_limit=effective_daily_loss_limit,
        sentinel_check=check_black_swan_sentinel, open_positions=open_positions)


def query_positions() -> Tuple[bool, List[Dict[str, Any]], str]:
    return _venue_query_positions(okx_rest=okx_rest)


def close_position_confirmed(inst_id: str, pos_side: str, before_size: float, venue: Optional[str] = None) -> Tuple[bool, str]:
    return _venue_query_close_confirmed(
        inst_id, pos_side, before_size, venue, okx_rest=okx_rest, current_environment=current_environment,
        query_positions=query_positions, fetch_other_venue_positions=fetch_other_venue_positions)


def prune_trackers(trackers: Dict[str, Any], real_pos_dict: Dict[str, Any]) -> int:
    """Remove stale/non-universe trackers while preserving every live exchange position."""
    return _prune_trackers_state(trackers, real_pos_dict)


# 交易决策路由与预算预留（依赖按模块绑定名引用，支持测试隔离替换）

AI_DECISION_CACHE_FILE = os.path.join(DATA_DIR, "ai_brain_decisions.json")
VENUE_HEALTH_FILE = os.path.join(DATA_DIR, "venue_health.json")
#: 行情取数健康快照（worker 每周期写、后端 `/metrics` 读）。
#: 跨进程原因：取数在 worker（15 分钟 respawn），`/metrics` 在后端进程 ——
#: 进程内计数器看不到对方（与 venue_health.json 同一套手法）。
MARKET_DATA_HEALTH_FILE = os.path.join(DATA_DIR, "market_data_health.json")
CYCLE_DISCLOSURE_FILE = os.path.join(DATA_DIR, "cycle_disclosure.json")
#: 组合风险预算总上限（0 或未配置表示只累计台账不封顶）
PORTFOLIO_RISK_BUDGET_ENV = "ASTRA_PORTFOLIO_RISK_BUDGET_USDT"
#: 场所取数健康度可容忍年龄（brain 15min 周期写盘，给 2 个周期 + 余量）
VENUE_HEALTH_MAX_AGE_S = 1900.0

from astra_backend.editions import DEFAULT_EDITION as _DEFAULT_EDITION_VENUE

#: 已接入真实下单实现的场所 → 提交函数（默认绑定当前发行版基线，单所单态运行）。
VENUE_SUBMITTERS: Dict[str, str] = {
    _DEFAULT_EDITION_VENUE: "okx_rest.place_order",
}


def portfolio_risk_budget_usdt() -> float:
    return _routing_policy_risk_budget(PORTFOLIO_RISK_BUDGET_ENV=PORTFOLIO_RISK_BUDGET_ENV)

def load_preferred_venue() -> str:
    return _routing_policy_load_pref(routing_policy=routing_policy)

def load_routing_mode() -> str:
    return _routing_policy_load_mode(routing_policy=routing_policy)

def venue_execution_ready(venue: str, environment: str) -> bool:
    return _venue_query_exec_ready(
        venue, environment, venue_registry=venue_registry, current_environment=current_environment, _BROKEN_VENUES=_BROKEN_VENUES)

def fetch_other_venue_positions(environment: str):
    return _venue_query_other_positions(environment, venue_registry=venue_registry, venue_execution_ready=venue_execution_ready)

def _venue_health_stamp():
    return _venue_query_health_stamp(VENUE_HEALTH_FILE=VENUE_HEALTH_FILE)

def reservation_manager():
    budget = portfolio_risk_budget_usdt()
    return risk_reservation.get_manager(db_path=risk_reservation.DEFAULT_DB_PATH, total_limit_usdt=budget if budget > 0 else None)

def estimate_margin_usdt(notional_usdt: float, margin_usdt: float = 0.0) -> float:
    return _routing_policy_estimate_margin(notional_usdt, margin_usdt)

def route_and_reserve_signal(inst_id: str, side: str, price: float,
                             notional_usdt: float = 0.0, margin_usdt: float = 0.0,
                             intent_id: str = "", leverage: float = 0.0) -> Dict[str, Any]:
    """路由决策并原子预留风险预算（按保证金/名义额口径，详见 scripts/trader/routing_policy.py）。"""
    return _routing_policy_route(
        inst_id, side, price, notional_usdt, margin_usdt, intent_id, leverage,
        estimate_margin_usdt=estimate_margin_usdt, load_preferred_venue=load_preferred_venue,
        portfolio_budget_guard=portfolio_budget_guard, portfolio_risk_budget_usdt=portfolio_risk_budget_usdt,
        reservation_manager=reservation_manager, VENUE_SUBMITTERS=VENUE_SUBMITTERS,
        current_environment=current_environment, risk_reservation=risk_reservation)

def confirm_signal_reservation(reservation: Dict[str, Any]) -> None:
    """成交后将预算预留状态由 pending 推进至 confirmed；失败仅告警不阻断主流程。"""
    _confirm_signal_reservation_impl(reservation)


def portfolio_budget_guard(budget_total: float, budget_used: float, margin_est: float, environment: str = "") -> Optional[str]:
    return _routing_policy_budget_guard(budget_total, budget_used, margin_est, environment)


def release_signal_reservation(reservation: Dict[str, Any], reason: str = "") -> None:
    """下单未获受理 → 释放本轮预留（终态 rejected，预算即刻回笼）。"""
    _release_signal_reservation_impl(reservation, reason, state_rejected=risk_reservation.STATE_REJECTED)


#: 预留对账释放 TTL（秒）：现货交易所已不存在且超时 → 终态 closed 回笼预算。
#: 7200s ≈ 8 个 15min 周期——远大于限价单挂单窗口与成交确认窗口，宁慢勿错杀。
RESERVATION_RECONCILE_TTL_S = 7200.0


def _utc_age_seconds(ts_str: str, now_utc: float) -> float:
    return _rr_utc_age_seconds(ts_str, now_utc)


def reconcile_reservation_ledger(real_pos_dict: Dict[str, Any],
                                 pending_inst_ids: set,
                                 environment: str,
                                 ttl_s: float = None,
                                 venue_snapshot: Optional[Dict[str, list]] = None,
                                 venue_snapshot_verified: bool = True) -> int:
    return _rr_reconcile(
        real_pos_dict, pending_inst_ids, environment, reservation_manager=reservation_manager,
        fetch_other_venue_positions=fetch_other_venue_positions, state_closed=risk_reservation.STATE_CLOSED,
        default_ttl_s=RESERVATION_RECONCILE_TTL_S, ttl_s=ttl_s, venue_snapshot=venue_snapshot,
        venue_snapshot_verified=venue_snapshot_verified,
    )


def submit_protected_limit_order(inst_id: str, side: str, pos_side: str, size: float, price: float, tp_px: float, sl_px: float, venue_ctx: Optional[Dict[str, Any]] = None, entry_health=None) -> Tuple[bool, str]:
    if venue_ctx is not None and entry_health is None:
        return False, "health_account"
    return _order_submit_protected(
        inst_id, side, pos_side, size, price, tp_px, sl_px, venue_ctx,
        entry_health=entry_health, confirm_signal_reservation=confirm_signal_reservation, record_open_intent=record_open_intent,
        release_signal_reservation=release_signal_reservation, route_and_reserve_signal=route_and_reserve_signal,
        MAX_LEVERAGE=MAX_LEVERAGE, MIN_LEVERAGE=MIN_LEVERAGE, canonical_base=canonical_base,
        current_environment=current_environment, fetch_ticker=fetch_ticker, okx_rest=okx_rest,
        quantize_size=quantize_size, venue_registry=venue_registry,
        confirm_filled_protection=_confirm_filled_protection, stop_cooldown_file=STOP_COOLDOWN_FILE)


def _confirm_filled_protection(inst_id, pos_side, size, tp_px, sl_px, status, detail):
    return _confirm_filled_position_protection_impl(
        inst_id, pos_side, size, tp_px, sl_px, status, detail,
        okx_rest=okx_rest, query_positions_fn=query_positions,
        close_position_confirmed_fn=close_position_confirmed,
    )


def _float_or_zero(value: Any) -> float:
    try:
        return abs(float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _live_oco_coverage(orders: List[Dict[str, Any]], pos_side: str) -> float:
    return _cloud_protection_coverage(orders, pos_side, _float_or_zero=_float_or_zero)

def ensure_cloud_position_protection(inst_id: str, pos_side: str, size: float, tp_px: float, sl_px: float,
                                    tp1_px=None, scale_out_ratio: float = 0.5,
                                    leg_min_sz: float = 0.0,
                                    prec: int = 2, px_prec=None, legs_state=None,
                                    simulated: bool = False, split_enabled: bool = True,
                                    reconcile_stop: bool = False) -> Tuple[bool, str]:
    return _cloud_protection_ensure(
        inst_id, pos_side, size, tp_px, sl_px, okx_rest=okx_rest, _live_oco_coverage=_live_oco_coverage,
        tp1_px=tp1_px, scale_out_ratio=scale_out_ratio, leg_min_sz=leg_min_sz, prec=prec, px_prec=px_prec,
        legs_state=legs_state, simulated=simulated, split_enabled=split_enabled, reconcile_stop=reconcile_stop)

def build_signal_snapshot(f: dict) -> dict:
    return _signal_snapshot_build(f, data_dir=DATA_DIR)

def _close_evidence_file() -> str:
    return os.path.join(DATA_DIR, "closed_trade_evidence.json")

def resolve_decision_attribution(inst_id: str) -> tuple:
    return _resolve_decision_attribution(inst_id, cache_path=AI_DECISION_CACHE_FILE)

def build_close_evidence(*args, **kwargs):
    return _close_evidence_build(*args, **kwargs)

def append_close_evidence(record) -> bool:
    return _close_evidence_append(_close_evidence_file(), record)

def _signal_journal_file() -> str:
    return os.path.join(DATA_DIR, "signal_journal.json")

def record_signal_snapshot(snap: dict) -> None:
    _record_signal_snapshot_to_journal(snap, journal_file=_signal_journal_file(), write_json=_atomic_write_json)

def record_trade(trade_data):
    return _ledger_writer_trade(
        trade_data, LEDGER_JSON_FILE=LEDGER_JSON_FILE, _atomic_write_json=_atomic_write_json,
        record_trade_sqlite=record_trade_sqlite, current_environment=current_environment, __version__=__version__)

def _archive_snapshot_and_shadow_eval(all_factors, brain_cache, timestamp_full: str = "", *, db_path: Optional[str] = None, shadow_log_path: Optional[str] = None) -> dict:
    from scripts import risk_constants as rc
    return _archive_snapshot_impl(
        all_factors, brain_cache, timestamp_full, data_dir=DATA_DIR, environment_mode=current_environment().mode,
        active_venue=_active_venue(), db_path=db_path, shadow_log_path=shadow_log_path,
        shadow_enabled=bool(rc.trading_parameter("ASTRA_SHADOW_EVAL_ENABLED")))

from astra_backend.execution import (
    calc_atr, calc_bollinger_squeeze, calc_ema, calc_macd_histogram_acceleration, calc_obv_trend, calc_rsi,
)

def fetch_single_instrument_data(item, all_positions, usdt_available):
    return _fetch_single_instrument_data(
        item, all_positions, usdt_available, news_sentiment_file=NEWS_SENTIMENT_FILE,
        fetch_candles_direct=fetch_candles_direct, instrument_profile=instrument_profile, load_adaptive_config=load_adaptive_config)

def sync_cloud_algo_stop(inst_id: str, pos_side: str, new_sl: float, reason: str = "", *, verify=False, tracker=None) -> bool:
    return _cloud_protection_sync_stop(inst_id, pos_side, new_sl, reason, okx_rest=okx_rest, tighten_only=True, verify=verify, tracker=tracker)

def _load_position_entry_plan(inst_id, pos_side, position):
    from scripts.trader.entry_outcomes import resolve_position_entry_plan
    try:
        intents = load_open_intents()
    except OpenIntentsUnreadable:
        intents = []
    return resolve_position_entry_plan(
        inst_id, pos_side, position, account=current_environment().identity,
        intents=intents, data_dir=DATA_DIR, cache_path=AI_DECISION_CACHE_FILE, okx_rest=okx_rest)

def manage_position_tp_and_trailing(f, curr_pos, trackers, timestamp_full, executed_actions):
    return _position_exit_manage(
        f, curr_pos, trackers, timestamp_full, executed_actions, _float_or_zero=_float_or_zero,
        add_stop_cooldown=add_stop_cooldown, build_signal_snapshot=build_signal_snapshot,
        close_position_confirmed=close_position_confirmed,
        ensure_cloud_position_protection=ensure_cloud_position_protection,
        evaluate_asset_signal=evaluate_asset_signal, record_signal_snapshot=record_signal_snapshot,
        record_trade=record_trade, sync_cloud_algo_stop=sync_cloud_algo_stop, venue_registry=venue_registry,
        ASSET_CLASS_PROFILES=ASSET_CLASS_PROFILES, TAKER_FEE_RATE=TAKER_FEE_RATE, TIME_STOP_ATR_BAND=TIME_STOP_ATR_BAND,
        TIME_STOP_HOURS=TIME_STOP_HOURS, _close_fee=_close_fee, _close_trade_payload=_close_trade_payload,
        notify_trade_close=notify_trade_close, protection_signals=protection_signals,
        ratcheted_trailing_stop=ratcheted_trailing_stop, resolve_decision_attribution=resolve_decision_attribution,
        load_position_entry_plan=_load_position_entry_plan,
        verify_trailing_stop=lambda *args, **kwargs: sync_cloud_algo_stop(*args, **kwargs, verify=True))

def execute_ai_position_management(real_pos_dict, trackers, timestamp_full, executed_actions):
    return _execute_ai_position_management_impl(
        real_pos_dict, trackers, timestamp_full, executed_actions,
        ai_position_management_file=AI_POSITION_MANAGEMENT_FILE, ai_tightens_stop=ai_tightens_stop,
        close_position_confirmed=close_position_confirmed, okx_rest=okx_rest, venue_registry=venue_registry,
        current_environment=current_environment, ensure_cloud_position_protection=ensure_cloud_position_protection)

def evaluate_asset_signal(f):
    return _evaluate_asset_signal(
        f, asset_class_profiles=ASSET_CLASS_PROFILES, is_in_stop_cooldown=is_in_stop_cooldown, load_adaptive_config=load_adaptive_config)

def trading_session_state(now_bj=None):
    return _session_resolve(_load_trading_session(), now_bj=now_bj, force=env_str("ASTRA_SESSION_FORCE") == "1")

def _slot_guard_should_skip(now_slot: int) -> bool:
    return _slot_guard_should_skip_impl(now_slot, slot_file=TRADER_SLOT_FILE, write_json=_atomic_write_json)

def _resolve_exec_lock_file() -> str:
    return _resolve_exec_lock_file_impl(
        exec_lock_file=TRADER_EXEC_LOCK_FILE, default_exec_lock_file=_DEFAULT_TRADER_EXEC_LOCK_FILE,
        trader_lock_file=TRADER_LOCK_FILE, default_trader_lock_file=_DEFAULT_TRADER_LOCK_FILE, data_dir=DATA_DIR)

def _execution_lock(timeout_s: float = 20.0):
    return _execution_lock_impl(_resolve_exec_lock_file(), timeout_s=timeout_s)

def single_trader_cycle(func):
    def wrapped(*args, **kwargs):
        return _run_single_trader_cycle(func, *args, **kwargs)
    return wrapped

def _clean_diagnostic_reason(reason: str) -> str:
    return _clean_diagnostic_reason_impl(reason)

def _format_entry_diagnostics(diag) -> str:
    return _format_entry_diagnostics_impl(diag)

def _evaluate_event_wakeup(all_factors, all_positions, trackers, strategy=None):
    try:
        from scripts.risk_constants import trading_parameter
        default_enabled = bool(int(trading_parameter("ASTRA_EVENT_WAKEUP_ENABLED") or 0))
    except Exception:
        return False, []
    return _evaluate_event_wakeup_impl(
        all_factors, all_positions, trackers, data_dir=DATA_DIR,
        atomic_write_json_fn=_atomic_write_json, strategy=strategy, default_enabled=default_enabled)

def _should_throttle_ai_cadence(now_bj=None, *, cadence_minutes=None):
    return _should_throttle_ai_cadence_impl(now_bj=now_bj, cadence_minutes=cadence_minutes, interval_minutes=env_int("ASTRA_AI_DECISION_INTERVAL_MINUTES", 0))


@single_trader_cycle
def execute_portfolio():
    return _run_execute_portfolio(
        trading_session_state_fn=trading_session_state, session_summary_fn=_session_summary,
        current_environment_fn=current_environment, body_fn=_execute_portfolio_body,
    )


def _execute_portfolio_body(*, _session, session_restricted, restriction_label, strategy, emit_decision_outcome):
    (_t_env, _trading_paused, session_restricted, restriction_label, _cadence_throttled) = (
        _evaluate_pause_and_cadence_throttle(
            session_restricted=session_restricted, restriction_label=restriction_label,
            strategy=strategy, throttle_fn=_should_throttle_ai_cadence,
        )
    )

    def disclose(**kwargs):
        _emit_cycle_disclosure(**kwargs, env=current_environment(), broken_venues=_BROKEN_VENUES, session=_session,
            disclosure_file=CYCLE_DISCLOSURE_FILE, payload_fn=cycle_disclosure_payload, summary_fn=cycle_disclosure_summary,
            write_snapshot_fn=write_cycle_disclosure_snapshot, write_json=_atomic_write_json)

    with _execution_lock() as _phase0_lock_ok:
        if not _phase0_lock_ok:
            emit_decision_outcome("skipped", "exec_lock_timeout")
            return None
        _preflight = preflight_reconcile_and_housekeeping(
            WORKSPACE_DIR=WORKSPACE_DIR, _run_captured=_run_captured, clean_stale_open_orders=clean_stale_open_orders,
            current_environment=current_environment, datetime=datetime, load_trackers=load_trackers,
            os=os, reconcile_pending_orders=reconcile_pending_orders)
        if _preflight is None:
            emit_decision_outcome("skipped", "preflight_unavailable")
            disclose(entries_blocked=True, health_block="health_account")
            return None
        entries_blocked, timestamp_full = _preflight

        if _session["mode"] == "off":
            emit_decision_outcome("skipped", "session_off")
            disclose(entries_blocked=entries_blocked, risk_reason="session_restricted")
            return None

        _shape_violations = data_shape_preflight_stage(
            intents_path=OPEN_INTENT_FILE, trackers_path=POSITION_TRACKER_FILE,
            validate_intents_file=validate_intents_file, validate_trackers_file=validate_trackers_file)

        pending_order_sides = {}
        _phase1 = fetch_positions_and_reconcile(
            entries_blocked=entries_blocked, current_environment=current_environment, okx_rest=okx_rest,
            query_positions=query_positions, reconcile_reservation_ledger=reconcile_reservation_ledger, pending_order_sides=pending_order_sides)
        if _phase1 is None:
            emit_decision_outcome("skipped", "positions_unavailable")
            disclose(entries_blocked=True, health_block="health_account")
            return None
        (active_pos_count, all_positions, entries_blocked, long_count, pending_inst_ids, real_pos_dict, reserved_long_count, reserved_short_count, reserved_slot_count, short_count, usdt_available) = _phase1

        _maybe_cleanup_flat_protection(
            editions_map=_EDITIONS, active_venue_name=_active_venue(), entries_blocked=entries_blocked,
            all_positions=all_positions, pending_inst_ids=pending_inst_ids, okx_rest=okx_rest)

        all_factors, executed_actions, trackers = fetch_universe_and_manage_positions(
            all_positions=all_positions, real_pos_dict=real_pos_dict, timestamp_full=timestamp_full,
            usdt_available=usdt_available, TARGET_INSTRUMENTS=TARGET_INSTRUMENTS, ThreadPoolExecutor=ThreadPoolExecutor,
            build_close_evidence=build_close_evidence, append_close_evidence=append_close_evidence,
            fetch_single_instrument_data=fetch_single_instrument_data, load_trackers=load_trackers,
            manage_position_tp_and_trailing=manage_position_tp_and_trailing,
            prune_trackers=prune_trackers, save_trackers=save_trackers)
        (
            entries_blocked, all_positions, real_pos_dict, active_pos_count, long_count, short_count,
            usdt_available, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count,
        ) = _collect_phase2_alerts_and_maybe_refresh(
            trackers=trackers, entries_blocked=entries_blocked, t_env=_t_env, executed_actions=executed_actions,
            active_pos_count=active_pos_count, UnreadableTrackers_cls=UnreadableTrackers,
            lock_factory=_execution_lock, okx_rest=okx_rest, query_positions=query_positions,
            all_factors=all_factors, refresh_fn=refresh_cycle_account_state, all_positions=all_positions,
            real_pos_dict=real_pos_dict, long_count=long_count, short_count=short_count,
            usdt_available=usdt_available, pending_inst_ids=pending_inst_ids,
            reserved_slot_count=reserved_slot_count, reserved_long_count=reserved_long_count,
            reserved_short_count=reserved_short_count, pending_order_sides_out=pending_order_sides)

        entry_health = EntryHealthGate(current_environment().identity, breaker_file=CIRCUIT_BREAKER_FILE)
        if _trading_paused:
            entry_health.block("paused")
        entry_health.check_protection(okx_rest, current_environment(), all_positions)
        can_amend = partial(entry_health.allow_amend, partial(is_circuit_breaker_active, usdt_available, open_positions=all_positions))
        _cancelled_limits, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count = _cancel_pending_limits_stage(
            entries_blocked=entries_blocked, pending_inst_ids=pending_inst_ids, all_factors=all_factors, executed_actions=executed_actions,
            reserved_slot_count=reserved_slot_count, reserved_long_count=reserved_long_count,
            reserved_short_count=reserved_short_count, okx_rest=okx_rest, account=current_environment().identity,
            load_intents_fn=load_open_intents, cancel_fn=partial(cancel_expired_or_drifted_limit_orders, can_amend=can_amend), order_pos_side_fn=_order_pos_side)

        session_restricted, _wake_label = _run_event_wakeup_gate(
            cadence_throttled=_cadence_throttled, session_restricted=session_restricted, trading_paused=_trading_paused,
            session=_session, all_factors=all_factors, all_positions=all_positions, trackers=trackers,
            strategy=strategy, executed_actions=executed_actions, evaluate_wakeup_fn=_evaluate_event_wakeup)
        if _wake_label:
            restriction_label = _wake_label

    _actions_before_p4 = len(executed_actions)
    ASSET_MARGIN_CAP, brain_cache, cb_active, cb_reason = scan_risk_gates_and_ai_brain(
        venue_position_span=venue_position_span, active_pos_count=active_pos_count, all_factors=all_factors,
        executed_actions=executed_actions, long_count=long_count, short_count=short_count, timestamp_full=timestamp_full,
        trackers=trackers, usdt_available=usdt_available, MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
        _collect_okx_position_payloads=_collect_okx_position_payloads,
        effective_single_asset_margin=effective_single_asset_margin,
        execute_ai_position_management=execute_ai_position_management,
        execute_batch_ai_brain_cycle=execute_batch_ai_brain_cycle, is_circuit_breaker_active=is_circuit_breaker_active,
        pool_is_trustworthy=pool_is_trustworthy, pool_state=pool_state, query_positions=query_positions,
        read_cycle_health=read_cycle_health, real_pos_dict=real_pos_dict, save_trackers=save_trackers,
        session_restricted=session_restricted, restriction_label=restriction_label, strategy=strategy,
        execution_lock_factory=_execution_lock)
    if len(executed_actions) > _actions_before_p4:
        (all_positions, real_pos_dict, active_pos_count, long_count, short_count, usdt_available, pending_inst_ids, reserved_slot_count, reserved_long_count, reserved_short_count) = _refresh_locked_account_state(
            lock_factory=_execution_lock, okx_rest=okx_rest, query_positions=query_positions, all_factors=all_factors,
            refresh_fn=refresh_cycle_account_state, all_positions=all_positions, real_pos_dict=real_pos_dict,
            active_pos_count=active_pos_count, long_count=long_count, short_count=short_count, usdt_available=usdt_available,
            pending_inst_ids=pending_inst_ids, reserved_slot_count=reserved_slot_count,
            reserved_long_count=reserved_long_count, reserved_short_count=reserved_short_count, pending_order_sides_out=pending_order_sides)
        ASSET_MARGIN_CAP = effective_single_asset_margin(usdt_available)

    entry_health.after_scan(market_health.call_stats(), cb_active)
    entry_scan_ran = False
    if not cb_active and pool_is_trustworthy() and not session_restricted:
        with _execution_lock() as _entry_lock_ok:
            if not _entry_lock_ok:
                entries_blocked = True
                executed_actions.append("[风控锁] 执行锁等待超时，按 fail-closed 跳过本轮新开仓")
            else:
                entry_scan_ran = True
                from scripts.trader.cycle_helpers import merge_disk_tracker_protection_state
                merge_disk_tracker_protection_state(trackers, load_trackers)
                entries_blocked = bool(execute_entry_scan(
                    all_factors=all_factors, brain_cache=brain_cache, cb_active=cb_active, entries_blocked=entries_blocked,
                    executed_actions=executed_actions, pending_inst_ids=pending_inst_ids, trackers=trackers, usdt_available=usdt_available,
                    ASSET_MARGIN_CAP=ASSET_MARGIN_CAP, reserved_long_count=reserved_long_count, reserved_short_count=reserved_short_count,
                    reserved_slot_count=reserved_slot_count, ASSET_CLASS_PROFILES=ASSET_CLASS_PROFILES, MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
                    MAX_LEVERAGE=MAX_LEVERAGE, MAX_SAME_DIRECTION_POSITIONS=MAX_SAME_DIRECTION_POSITIONS, MAX_SCALE_IN_COUNT=MAX_SCALE_IN_COUNT,
                    MIN_ENTRY_CONFIDENCE=MIN_ENTRY_CONFIDENCE, MIN_LEVERAGE=MIN_LEVERAGE, MIN_SCALE_IN_CONFIDENCE=MIN_SCALE_IN_CONFIDENCE,
                    MIN_SCALE_IN_PROFIT_RATIO=MIN_SCALE_IN_PROFIT_RATIO, build_order_intent=build_order_intent, clamp_ai_leverage=clamp_ai_leverage,
                    entry_action_message=entry_action_message, entry_failure_message=entry_failure_message, equity_margin_cap=equity_margin_cap,
                    evaluate_asset_signal=evaluate_asset_signal, instrument_profile=instrument_profile, is_tradfi_market_liquid=is_tradfi_market_liquid,
                    load_adaptive_config=load_adaptive_config, max_size_within_margin=max_size_within_margin, normalize_bracket_prices=normalize_bracket_prices,
                    notify_trade_open=notify_trade_open, order_margin_gate=order_margin_gate, pyramiding_gate=pyramiding_gate,
                    quantize_size=quantize_size, resolve_entry_prices=resolve_entry_prices, save_trackers=save_trackers,
                    size_for_decision=size_for_decision, submit_protected_limit_order=submit_protected_limit_order,
                    trade_open_kwargs=trade_open_kwargs, venue_executed_facts=venue_executed_facts, pending_order_sides=pending_order_sides, entry_health=entry_health))

    elif not cb_active and not session_restricted:
        entry_health.block("pool_untrusted")
    entry_cycles = _emit_entry_diagnostics_and_outcomes(
        entry_scan_ran=entry_scan_ran, all_factors=all_factors, brain_cache=brain_cache, timestamp_full=timestamp_full,
        log_file=LOG_FILE, data_dir=DATA_DIR, cancelled_limits=_cancelled_limits, env=current_environment(),
        format_diagnostics_fn=_format_entry_diagnostics, record_outcomes_fn=record_entry_outcomes, write_json=_atomic_write_json)
    write_market_data_health_snapshot(path=MARKET_DATA_HEALTH_FILE)
    _archive_snapshot_and_shadow_eval(all_factors, brain_cache, timestamp_full)
    persist_state_and_sync_ledger(
        venue_position_span=venue_position_span, active_pos_count=active_pos_count, all_factors=all_factors, cb_active=cb_active,
        cb_reason=cb_reason, executed_actions=executed_actions, long_count=long_count, short_count=short_count, timestamp_full=timestamp_full,
        DATA_DIR=DATA_DIR, LEDGER_AUTOSYNC_ENABLED=LEDGER_AUTOSYNC_ENABLED, LOG_FILE=LOG_FILE, MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
        WORKSPACE_DIR=WORKSPACE_DIR, __version__=__version__, _atomic_write_json=_atomic_write_json, _run_captured=_run_captured,
        build_state_payload=build_state_payload, evaluate_asset_signal=evaluate_asset_signal, os=os)
    disclose(entries_blocked=entries_blocked, shape_violations=_shape_violations, health_block=entry_health.reason,
             risk_reason=entry_health.risk_reason, assessed=entry_scan_ran, decisions=brain_cache if entry_scan_ran else None, factors=all_factors)
    _reconcile_outcomes_safe(
        reconcile_fn=reconcile_entry_outcomes, data_dir=DATA_DIR, cycles=entry_cycles, env=current_environment(),
        okx_rest=okx_rest, write_json=_atomic_write_json)

if __name__ == "__main__":
    if not selected_environment().configured:
        _out_log.error("[Engine NOT READY] OKX API Key 未配置（LIVE/DEMO）——退出，不执行任何交易。")
        sys.exit(3)
    execute_portfolio()
