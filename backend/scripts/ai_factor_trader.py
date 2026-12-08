#!/usr/bin/env python3
"""
ASTRA High-Alpha Quantitative Multi-Factor Trading Matrix & Execution Engine
Architecture:
1. Multi-Dimensional Quant Factor Sub-Engine:
   - Trend Momentum: EMA Slope (9/21/55), Multi-Timeframe Alignment (15M, 1H, 4H)
   - Volume & Price Dynamics: MACD Histogram Acceleration, OBV Flow Divergence, Volume Expansion Ratio
   - Mean Reversion & Volatility: Multi-Scale VWAP Bias, RSI 14/7 Dynamic Zones, Bollinger Bandwidth & Squeeze
   - Market Microstructure: Dynamic High/Low Dow Theory, Wick Absorption Geometry, Volatility Quantile (ATR%)
2. Continuous Non-Linear Alpha Scoring (-5.0 to +5.0 Score Distribution):
   - Dynamic weight synthesis across Momentum, Volume, Volatility, and Macro Sentiment
3. 6 Institutional Quant Setups:
   - 🌊 Institutional Pullback (顺势机构回踩)
   - 🚀 Momentum Squeeze Breakout (动量挤压突破)
   - 💎 Extreme Mean Reversion (极值均值回归)
   - ⚡ Resistance Exhaustion Short (阻力抛压做空)
   - 🌪️ Breakdown Acceleration Short (破位放量追空)
   - 🛡️ Liquidity Sweep Reversal (流动性猎杀反转)
4. Dynamic Adaptive Position Sizing, Volatility-Trailing Exits & Cooldown Protection.
"""

import os
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

try:
    from astra_backend.version import __version__
except Exception:
    __version__ = "7.6.0"

from astra_backend.editions import EDITIONS as _EDITIONS, active_venue as _active_venue
from astra_backend.time_utils import beijing_day

# 纯信号逻辑 re-export（保持门面导入契约不变）
from scripts.trader.signals import clamp, evaluate_asset_signal as _evaluate_asset_signal  # noqa: F401
from scripts.trader.reservation_reconcile import (
    utc_age_seconds as _rr_utc_age_seconds,
    reconcile_reservation_ledger as _rr_reconcile,
)
from scripts.trader.position_mgmt import (
    execute_ai_position_management as _execute_ai_position_management_impl,
)
from scripts.trader.leverage import clamp_ai_leverage
from scripts.trader.sizing import size_for_decision
from scripts.trader.cycle_stages import (
    cycle_disclosure_payload,
    cycle_disclosure_summary,
    write_cycle_disclosure_snapshot,
    data_shape_preflight_stage,
    fetch_positions_and_reconcile,
    scan_risk_gates_and_ai_brain,
    fetch_universe_and_manage_positions,
    persist_state_and_sync_ledger,
    preflight_reconcile_and_housekeeping,
    refresh_cycle_account_state,
)
from scripts.trader.entry_execution import (
    execute_entry_scan,
)
from scripts.trader.position_exit import (
    manage_position_tp_and_trailing as _position_exit_manage,
)
from scripts.trader.order_submit import (
    submit_protected_limit_order as _order_submit_protected,
)
from scripts.trader.routing_policy import (
    estimate_margin_usdt as _routing_policy_estimate_margin,
    load_preferred_venue as _routing_policy_load_pref,
    load_routing_mode as _routing_policy_load_mode,
    portfolio_budget_guard as _routing_policy_budget_guard,
    portfolio_risk_budget_usdt as _routing_policy_risk_budget,
    route_and_reserve_signal as _routing_policy_route,
)
from scripts.trader.venue_query import (
    close_position_confirmed as _venue_query_close_confirmed,
    fetch_other_venue_positions as _venue_query_other_positions,
    query_positions as _venue_query_positions,
    venue_execution_ready as _venue_query_exec_ready,
    _venue_health_stamp as _venue_query_health_stamp,
)
from scripts.trader.cloud_protection import (
    ensure_cloud_position_protection as _cloud_protection_ensure,
    sync_cloud_algo_stop as _cloud_protection_sync_stop,
    _live_oco_coverage as _cloud_protection_coverage,
)
from scripts.trader.entry_outcomes import record_entry_outcomes, reconcile_entry_outcomes
from scripts.trader.order_lifecycle import (
    clean_stale_open_orders as _order_lifecycle_clean,
    reconcile_pending_orders as _order_lifecycle_reconcile,
    cancel_expired_or_drifted_limit_orders,
)
# 交易时段闸门（配置每周期重读一次）
from scripts.trader.session import (
    resolve_session as _session_resolve,
    session_state_summary as _session_summary,
)
from astra_backend.trading_session_store import (
    load_trading_session as _load_trading_session,
)
from scripts.trader.ledger_writer import (
    record_open_intent as _ledger_writer_intent,
    record_trade as _ledger_writer_trade,
)
from scripts.trader.signal_snapshot import (
    build_signal_snapshot as _signal_snapshot_build,
)
from scripts.trader.close_evidence import (
    append_close_evidence as _close_evidence_append,
    build_close_evidence as _close_evidence_build,
    resolve_decision_attribution as _resolve_decision_attribution,
)
from scripts.trader.circuit_guard import (
    check_black_swan_sentinel as _circuit_guard_sentinel,
    is_circuit_breaker_active as _circuit_guard_breaker,
)
from scripts.trader.data_shape import (validate_intents_file,
                                       validate_trackers_file)
from scripts.trader.cycle_snapshot import (
    build_state_payload,
    venue_position_span,
)
from scripts.trader.notifications import (
    entry_action_message,
    entry_failure_message,
    trade_open_kwargs,
    venue_executed_facts,
)
from scripts.trader.order_intent import (
    build_order_intent,
    resolve_entry_prices,
)
from scripts.trader.pyramiding import (
    pyramiding_gate,
)
from scripts.trader.brackets import (
    normalize_bracket_prices,
)
from scripts.trader.gates import (
    order_margin_gate as _order_margin_gate_impl,
    equity_margin_cap as _equity_margin_cap_impl,
    is_tradfi_market_liquid as _is_tradfi_market_liquid_impl,
)
from scripts.trader.factors import fetch_single_instrument_data as _fetch_single_instrument_data
from scripts.trader.position_universe import (
    collect_okx_position_payloads as _collect_okx_position_payloads,
)
from scripts.trader.protection import (
    protection_signals,
    ratcheted_trailing_stop,
    ai_tightens_stop,
    close_fee as _close_fee,
    close_trade_payload as _close_trade_payload,
)

# 决策面路由与预算预留按模块绑定名引用，支持测试隔离替换
from astra_backend import risk_reservation
from astra_backend.exchanges import canonical_base
from astra_backend.exchanges import registry as venue_registry
from astra_backend.exchanges import routing_policy

# 必须以 scripts.okx_runtime 包路径导入，确保与 okx_rest 共享同一个冻结环境状态
from scripts.okx_runtime import (
    current_environment,
    freeze_environment as freeze_okx_environment,
    unfreeze_environment as unfreeze_okx_environment,
    selected_environment,
)
import json
import math
import tempfile
import time
import warnings
import datetime
import subprocess
import urllib.request
from typing import Tuple, Dict, Any, List, Optional
from concurrent.futures import ThreadPoolExecutor
from market_data_service import fetch_candles, fetch_ticker
# 行情取数健康快照的写盘入口（读侧在后端 /metrics，见 MARKET_DATA_HEALTH_FILE 注释）。
from market_data_health import write_snapshot as write_market_data_health_snapshot
import scripts.okx_rest as okx_rest

# 执行层风控参数单一事实源（后台「风控管理页」写入 .env，本进程 import 时读取生效）
from risk_constants import (
    MAX_CONCURRENT_POSITIONS_CAP,
    MAX_MARGIN_EQUITY_RATIO,
    MAX_SCALE_IN_COUNT,
    MAX_SINGLE_ASSET_MARGIN,
    MAX_LEVERAGE,
    MIN_LEVERAGE,
    MIN_ENTRY_CONFIDENCE,
    MIN_SCALE_IN_CONFIDENCE,
    MIN_SCALE_IN_PROFIT_RATIO,
    DAILY_LOSS_EQUITY_RATIO,
    MAX_DAILY_LOSS_USDT,
    RISK_PER_TRADE_EQUITY_RATIO,
    SINGLE_ASSET_EQUITY_RATIO,
    STOP_COOLDOWN_MINUTES,
    TIME_STOP_ATR_BAND,
    TIME_STOP_HOURS,
    effective_max_positions,
    effective_daily_loss_limit,
    effective_single_asset_margin,
)

WORKSPACE_DIR = str(_PROJECT_ROOT)
DATA_DIR = os.path.join(WORKSPACE_DIR, "data")
LOGS_DIR = os.path.join(WORKSPACE_DIR, "logs")

LEDGER_JSON_FILE = os.path.join(DATA_DIR, "trading_ledger.json")
# 周期收尾的台账/DB spawn 总闸（模块导入时快照——测试用
# patch.dict(clear=True) 清空环境也抹不掉）。生产不设 ASTRA_LEDGER_SYNC_DISABLED。
LEDGER_AUTOSYNC_ENABLED = str(os.environ.get("ASTRA_LEDGER_SYNC_DISABLED", "")).strip().lower() not in ("1", "true", "yes")
LOG_FILE = os.path.join(LOGS_DIR, "ai_factor_trader.log")
POSITION_TRACKER_FILE = os.path.join(DATA_DIR, "position_trackers.json")
# 信号日记路径由 _signal_journal_file() 在调用期解析 DATA_DIR，避免导入期固定路径
STOP_COOLDOWN_FILE = os.path.join(DATA_DIR, "stop_cooldown.json")
CIRCUIT_BREAKER_FILE = os.path.join(DATA_DIR, "circuit_breaker.json")
NEWS_SENTIMENT_FILE = os.path.join(DATA_DIR, "news_sentiment.json")
AI_POSITION_MANAGEMENT_FILE = os.path.join(DATA_DIR, "ai_position_management.json")
TRADER_LOCK_FILE = os.path.join(DATA_DIR, ".ai_factor_trader.lock")
TRADER_SLOT_FILE = os.path.join(DATA_DIR, ".ai_factor_trader_slot.json")

try:
    import sys
    sys.path.append(os.path.join(WORKSPACE_DIR, "scripts"))
    from db_manager import record_trade_sqlite
    from qq_notifier import notify_trade_open, notify_trade_close
    from ai_brain_trader import execute_batch_ai_brain_cycle, get_latest_ai_decision, read_cycle_health
except Exception:
    record_trade_sqlite = None
    notify_trade_open = None
    notify_trade_close = None
    execute_batch_ai_brain_cycle = None
    get_latest_ai_decision = None
    read_cycle_health = None

from instrument_pool import load_instruments, pool_is_trustworthy, pool_state

TARGET_INSTRUMENTS = load_instruments()

ASSET_CLASS_PROFILES = {
    "commodity": {
        "entry_threshold": 2.2,
        "min_profit_ratio": 0.0075,
        "tp_atr_mult": 2.2,
        "sl_atr_mult": 1.3,
        "trailing_kick_in": 1.1,
        "trailing_pullback": 0.45
    },
    "index": {
        "entry_threshold": 2.2,
        "min_profit_ratio": 0.0065,
        "tp_atr_mult": 2.0,
        "sl_atr_mult": 1.2,
        "trailing_kick_in": 1.0,
        "trailing_pullback": 0.40
    },
    "stock": {
        "entry_threshold": 2.2,
        "min_profit_ratio": 0.0090,
        "tp_atr_mult": 2.3,
        "sl_atr_mult": 1.3,
        "trailing_kick_in": 1.2,
        "trailing_pullback": 0.50
    },
    "crypto": {
        "entry_threshold": 2.2,
        "min_profit_ratio": 0.0250,
        "tp_atr_mult": 2.8,
        "sl_atr_mult": 1.4,
        "trailing_kick_in": 2.2,
        "trailing_pullback": 0.80
    }
}

# 并发/同向持仓上限：后台风控管理页可配 (ASTRA_MAX_CONCURRENT_POSITIONS=0 表示自动跟随标的池容量)
MAX_CONCURRENT_POSITIONS, MAX_SAME_DIRECTION_POSITIONS = effective_max_positions(len(TARGET_INSTRUMENTS))
TAKER_FEE_RATE = 0.0005
MAKER_FEE_RATE = 0.0002 # Limit Order Maker Fee (60% Lower Than Market Taker)
# 单笔风险额、数量量化与可用余额上限复用 astra_backend.execution 单一实现
from astra_backend.execution import (
    effective_risk_per_trade,
    max_size_within_margin,
    quantize_size,
)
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
        usdt_available=usdt_available,
        max_single_asset_margin=MAX_SINGLE_ASSET_MARGIN,
        max_margin_equity_ratio=MAX_MARGIN_EQUITY_RATIO,
    )


def equity_margin_cap(usdt_available: float) -> float:
    """权益占比硬顶。实现见 scripts/trader/gates.py。"""
    return _equity_margin_cap_impl(usdt_available,
                                   max_margin_equity_ratio=MAX_MARGIN_EQUITY_RATIO)
# MIN_SCALE_IN_CONFIDENCE (顺势加仓最低 AI 置信度) 由 risk_constants 单一事实源注入

def is_tradfi_market_liquid(asset_type: str) -> bool:
    """美股常规交易时段判定。实现见 scripts/trader/gates.py。"""
    return _is_tradfi_market_liquid_impl(asset_type)

# REST 直签统一走 scripts/okx_rest.py，禁止使用 shell=True 调用外部交易所命令

def fetch_candles_direct(inst_id: str, bar: str = "15m", limit: int = 45):
    """Direct fetch from OKX Official Market REST API with Keep-Alive connection pooling."""
    return fetch_candles(inst_id, bar=bar, limit=limit)

class UnreadableTrackers(dict):
    """**读不出来**的持仓追踪状态。

    它就是个 `dict`（调用方语义不变），只多一个身份标记，供 `save_trackers` 判定：
    **本轮状态不可信 ⇒ 拒绝落盘**。为什么必须有这个标记——

    读失败时返回 `{}` 会被下游当成"没有任何在管持仓"，于是：
    - `pyramiding_gate` 的「每仓最多加仓 N 次」判据 `scale_count < max` 拿到
    `scale_count=0` ⇒ **上限被静默绕过**（可反复加仓，过度集中）；
    - 一旦某笔加仓成功，调用方会 `tracker["scale_count"] = 1` 再 `save_trackers(trackers)`
    ⇒ 用这个**近乎空的字典覆盖整个文件** ⇒ 其它持仓的移动止损水位与挂单归属依据
    **被永久抹掉**（后者会让在场挂单失去 tracker 归属，只能靠意图文件兜底）。
    """


def load_trackers():
    """读持仓追踪；文件不存在返回 {}，存在但损坏返回 UnreadableTrackers。"""
    if os.path.exists(POSITION_TRACKER_FILE):
        try:
            with open(POSITION_TRACKER_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as _load_err:
            warnings.warn(
                f"[trader] 持仓追踪文件读取失败，本轮按「无在管持仓」继续"
                f"（高风险：移动止损/水位丢失；**加仓次数上限无法核验**；"
                f"且本轮拒绝覆盖该文件）: {_load_err!r}",
                RuntimeWarning)
            return UnreadableTrackers()
    return {}

def save_trackers(trackers):
    """通过原子替换落盘持仓追踪状态，避免并发读写产生半截 JSON。"""
    # 状态**读不出来**时拒绝覆盖 —— 否则会把其它持仓的
    # 移动止损水位与挂单归属依据永久抹掉（只为一笔记一笔加仓计数）。
    if isinstance(trackers, UnreadableTrackers):
        warnings.warn(
            "[trader] 本轮持仓追踪状态不可读 ⇒ **拒绝落盘**（防止把其它持仓的水位/"
            "加仓计数覆盖成空）；请检查 " + os.path.basename(POSITION_TRACKER_FILE),
            RuntimeWarning)
        return
    try:
        _atomic_write_json(POSITION_TRACKER_FILE, trackers)
    except Exception as _save_err:
        warnings.warn(
            f"[trader] 持仓追踪文件写入失败，本轮追踪状态未落盘"
            f"（下轮将按旧状态继续）: {_save_err!r}",
            RuntimeWarning)

def _atomic_write_json(path, payload):
    """原子落盘 JSON 文件（mkstemp + fsync + os.replace）。"""
    _dir = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + "-", dir=_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_stop_cooldowns_state():
    return _cooldowns_read_state(STOP_COOLDOWN_FILE)


def load_stop_cooldowns():
    # 兼容旧契约（只读展示面）；风控判断路径一律走 _read_stop_cooldowns_state
    return _cooldowns_load(STOP_COOLDOWN_FILE)

def add_stop_cooldown(inst_id: str, side: str, reason: str = "止损冷却"):
    env = current_environment()
    return _cooldowns_add(inst_id, side, STOP_COOLDOWN_FILE, reason=reason,
                          atomic_write_json=_atomic_write_json,
                          environment=env.mode, account=getattr(env, "identity", None))

def is_in_stop_cooldown(inst_id: str, side: str) -> bool:
    return _cooldowns_is_in(inst_id, side, STOP_COOLDOWN_FILE,
                            STOP_COOLDOWN_MINUTES * 60,
                            environment=current_environment().mode)


def instrument_profile(inst: dict[str, Any], asset_type: str = "crypto") -> dict[str, Any]:
    """单标的参数解析。"""
    base = dict(ASSET_CLASS_PROFILES.get(asset_type, ASSET_CLASS_PROFILES["crypto"]))
    for key in ("sl_atr_mult", "tp_atr_mult", "trailing_kick_in", "trailing_pullback", "entry_threshold", "min_profit_ratio"):
        raw = (inst or {}).get(key)
        try:
            if raw is not None and str(raw).strip() != "":
                base[key] = float(raw)
        except (TypeError, ValueError):
            continue
    return base


def load_adaptive_config():
    """Fallback config reader maintaining compatibility."""
    return {}

def _run_captured(script, label=None, timeout=15):
    from astra_backend.spawn import run_script
    t = 60 if timeout == 15 and "sync_full_ledger" in str(script) else timeout
    return run_script(script, timeout=t, label=label)


# 凭证失效场所集合（当前单所路径下恒为空，保留供下游注入契约使用）
_BROKEN_VENUES: set = set()


def clean_stale_open_orders(keep_ord_ids: Optional[set] = None) -> Tuple[bool, str]:
    return _order_lifecycle_clean(
        keep_ord_ids,
        load_open_intents=load_open_intents,
        OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS,
        _BROKEN_VENUES=_BROKEN_VENUES,
        current_environment=current_environment,
        load_instruments=load_instruments,
        okx_rest=okx_rest,
        venue_registry=venue_registry)

# 周期级挂单对账与本地开仓意图
OPEN_INTENT_FILE = os.path.join(DATA_DIR, "open_order_intents.json")
OPEN_INTENT_TTL_MS = 6 * 3600 * 1000  # 本地开仓意图有效期；超期 → 周期意图已失效

RECONCILE_REASON_ORPHAN = "无对应意图"
RECONCILE_REASON_SIDE_MISMATCH = "方向不一致"
RECONCILE_REASON_INTENT_STALE = "周期意图已失效"


def record_open_intent(inst_id: str, side: str, ts_ms: int = None, *, entry_plan=None) -> None:
    return _ledger_writer_intent(inst_id, side, ts_ms,
                                 OPEN_INTENT_FILE=OPEN_INTENT_FILE,
                                 OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS,
                                 _atomic_write_json=_atomic_write_json, entry_plan=entry_plan)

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
        trackers, now_ms, pending,
        _order_pos_side=_order_pos_side,
        load_open_intents=load_open_intents,
        load_trackers=load_trackers,
        OPEN_INTENT_TTL_MS=OPEN_INTENT_TTL_MS,
        RECONCILE_REASON_SIDE_MISMATCH=RECONCILE_REASON_SIDE_MISMATCH,
        RECONCILE_REASON_INTENT_STALE=RECONCILE_REASON_INTENT_STALE,
        RECONCILE_REASON_ORPHAN=RECONCILE_REASON_ORPHAN,
        okx_rest=okx_rest)
def check_black_swan_sentinel() -> Tuple[bool, str]:
    return _circuit_guard_sentinel(
        fetch_candles_direct=fetch_candles_direct,
        news_sentiment_file=NEWS_SENTIMENT_FILE)


def is_circuit_breaker_active(usdt_available: float = None, *, open_positions=None):
    return _circuit_guard_breaker(
        usdt_available,
        circuit_breaker_file=CIRCUIT_BREAKER_FILE,
        ledger_json_file=LEDGER_JSON_FILE,
        current_environment=current_environment,
        effective_daily_loss_limit=effective_daily_loss_limit,
        sentinel_check=check_black_swan_sentinel,
        open_positions=open_positions)


def query_positions() -> Tuple[bool, List[Dict[str, Any]], str]:
    return _venue_query_positions(okx_rest=okx_rest)

def close_position_confirmed(inst_id: str, pos_side: str, before_size: float, venue: Optional[str] = None) -> Tuple[bool, str]:
    return _venue_query_close_confirmed(
        inst_id, pos_side, before_size, venue,
        okx_rest=okx_rest, current_environment=current_environment,
        query_positions=query_positions,
        fetch_other_venue_positions=fetch_other_venue_positions)

def prune_trackers(trackers: Dict[str, Any], real_pos_dict: Dict[str, Any]) -> int:
    """Remove stale/non-universe trackers while preserving every live exchange position."""
    valid_keys = set()
    for inst_id, position in real_pos_dict.items():
        raw_pos = float(position.get("pos", 0) or 0)
        if abs(raw_pos) <= 0:
            continue
        raw_side = str(position.get("posSide") or position.get("side") or "net").lower()
        if raw_side not in ("long", "short"):
            raw_side = "long" if raw_pos > 0 else "short"
        valid_keys.add(f"{inst_id}_{raw_side}")
    removed = 0
    for key in list(trackers):
        if key not in valid_keys:
            trackers.pop(key, None)
            removed += 1
    return removed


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
    return _routing_policy_risk_budget(
        PORTFOLIO_RISK_BUDGET_ENV=PORTFOLIO_RISK_BUDGET_ENV)

def load_preferred_venue() -> str:
    return _routing_policy_load_pref(
        routing_policy=routing_policy)

def load_routing_mode() -> str:
    return _routing_policy_load_mode(
        routing_policy=routing_policy)

def venue_execution_ready(venue: str, environment: str) -> bool:
    return _venue_query_exec_ready(
        venue, environment,
        venue_registry=venue_registry,
        current_environment=current_environment,
        _BROKEN_VENUES=_BROKEN_VENUES)

def fetch_other_venue_positions(environment: str):
    return _venue_query_other_positions(
        environment, venue_registry=venue_registry,
        venue_execution_ready=venue_execution_ready)

def _venue_health_stamp():
    return _venue_query_health_stamp(VENUE_HEALTH_FILE=VENUE_HEALTH_FILE)

def reservation_manager():
    """获取组合风险预算预留管理器（每次按当前配置限额创建实例，支持热更新）。"""
    budget = portfolio_risk_budget_usdt()
    return risk_reservation.get_manager(
        db_path=risk_reservation.DEFAULT_DB_PATH,
        total_limit_usdt=budget if budget > 0 else None)


def estimate_margin_usdt(notional_usdt: float, margin_usdt: float = 0.0) -> float:
    return _routing_policy_estimate_margin(notional_usdt, margin_usdt)

def route_and_reserve_signal(inst_id: str, side: str, price: float,
                             notional_usdt: float = 0.0, margin_usdt: float = 0.0,
                             intent_id: str = "", leverage: float = 0.0) -> Dict[str, Any]:
    """路由决策并原子预留风险预算（按保证金/名义额口径，详见 scripts/trader/routing_policy.py）。"""
    return _routing_policy_route(
        inst_id, side, price, notional_usdt, margin_usdt, intent_id, leverage,
        estimate_margin_usdt=estimate_margin_usdt,
        load_preferred_venue=load_preferred_venue,
        portfolio_budget_guard=portfolio_budget_guard,
        portfolio_risk_budget_usdt=portfolio_risk_budget_usdt,
        reservation_manager=reservation_manager,
        VENUE_SUBMITTERS=VENUE_SUBMITTERS,
        current_environment=current_environment,
        risk_reservation=risk_reservation)

def confirm_signal_reservation(reservation: Dict[str, Any]) -> None:
    """成交后将预算预留状态由 pending 推进至 confirmed；失败仅告警不阻断主流程。"""
    if not isinstance(reservation, dict):
        return
    try:
        reservation["manager"].confirm(reservation["account_key"], reservation["intent_id"])
    except Exception as exc:
        print(f"[预算预留] warn confirmed 状态推进失败（预算仍占用，对账兜底）: {exc}")


def portfolio_budget_guard(budget_total: float, budget_used: float, margin_est: float,
                           environment: str = "") -> Optional[str]:
    return _routing_policy_budget_guard(budget_total, budget_used, margin_est, environment)

def release_signal_reservation(reservation: Dict[str, Any], reason: str = "") -> None:
    """下单未获受理 → 释放本轮预留（终态 rejected，预算即刻回笼）。"""
    if not isinstance(reservation, dict):
        return
    try:
        reservation["manager"].release(reservation["account_key"],
                                       reservation["intent_id"],
                                       state=risk_reservation.STATE_REJECTED)
        print(f"[预算预留] 已释放 {reservation['intent_id']}（{reason or '下单未受理'}）")
    except Exception as exc:
        print(f"[预算预留] warn 释放失败（交由重启 recovery 处理）: {exc}")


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
        real_pos_dict,
        pending_inst_ids,
        environment,
        reservation_manager=reservation_manager,
        fetch_other_venue_positions=fetch_other_venue_positions,
        state_closed=risk_reservation.STATE_CLOSED,
        default_ttl_s=RESERVATION_RECONCILE_TTL_S,
        ttl_s=ttl_s,
        venue_snapshot=venue_snapshot,
        # 将实况核验标记透传给对账器，避免读取失败时误将未核验场景当作空仓释放预留
        venue_snapshot_verified=venue_snapshot_verified,
    )


def submit_protected_limit_order(inst_id: str, side: str, pos_side: str, size: float, price: float, tp_px: float, sl_px: float, venue_ctx: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    return _order_submit_protected(
        inst_id, side, pos_side, size, price, tp_px, sl_px, venue_ctx,
        confirm_signal_reservation=confirm_signal_reservation,
        record_open_intent=record_open_intent,
        release_signal_reservation=release_signal_reservation,
        route_and_reserve_signal=route_and_reserve_signal,
        MAX_LEVERAGE=MAX_LEVERAGE,
        MIN_LEVERAGE=MIN_LEVERAGE,
        canonical_base=canonical_base,
        current_environment=current_environment,
        fetch_ticker=fetch_ticker,
        okx_rest=okx_rest,
        quantize_size=quantize_size,
        venue_registry=venue_registry,
        confirm_filled_protection=_confirm_filled_protection,
        stop_cooldown_file=STOP_COOLDOWN_FILE)


def _confirm_filled_protection(inst_id, pos_side, size, tp_px, sl_px, status, detail):
    from scripts.trader.cloud_protection import confirm_filled_entry_protection

    def close_remaining_position(symbol, side, _filled):
        ok, rows, error = query_positions()
        if not ok:
            return False, f"安全平仓前无法核验仓位: {error}"
        remaining = 0.0
        for row in rows:
            if row.get("instId") != symbol:
                continue
            size = float(row.get("pos") or 0)
            actual_side = row.get("posSide")
            if actual_side == "net":
                actual_side = "long" if size > 0 else "short"
            if actual_side == side:
                remaining += abs(size)
        if remaining <= 0:
            return True, "交易所已无同向持仓"
        return close_position_confirmed(symbol, side, remaining)

    return confirm_filled_entry_protection(
        inst_id, pos_side, size, tp_px, sl_px, status, detail,
        okx_rest=okx_rest, close_position_confirmed=close_remaining_position)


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
        inst_id, pos_side, size, tp_px, sl_px,
        okx_rest=okx_rest, _live_oco_coverage=_live_oco_coverage,
        tp1_px=tp1_px, scale_out_ratio=scale_out_ratio, leg_min_sz=leg_min_sz,
        prec=prec, px_prec=px_prec,
        legs_state=legs_state, simulated=simulated, split_enabled=split_enabled,
        reconcile_stop=reconcile_stop)

def build_signal_snapshot(f: dict) -> dict:
    return _signal_snapshot_build(f, data_dir=DATA_DIR)

#: 平仓证据归档路径（调用期解析 DATA_DIR 以尊重配置隔离）
def _close_evidence_file() -> str:
    return os.path.join(DATA_DIR, "closed_trade_evidence.json")

def resolve_decision_attribution(inst_id: str) -> tuple:
    """从 per-symbol 决策缓存解析 (decision_source, adopted_role)。"""
    return _resolve_decision_attribution(inst_id, cache_path=AI_DECISION_CACHE_FILE)

def build_close_evidence(*args, **kwargs):
    """组装平仓证据记录（实现见 scripts/trader/close_evidence.py）。"""
    return _close_evidence_build(*args, **kwargs)

def append_close_evidence(record) -> bool:
    """原子追加平仓证据记录（调用期解析路径，实现见 scripts/trader/close_evidence.py）。"""
    return _close_evidence_append(_close_evidence_file(), record)

def _signal_journal_file() -> str:
    """在调用期解析 signal_journal.json 路径，确保配置隔离重定向生效。"""
    return os.path.join(DATA_DIR, "signal_journal.json")


def record_signal_snapshot(snap: dict) -> None:
    """原子追加开仓信号快照到 signal_journal.json，保留最近 500 条供复盘关联。"""
    try:
        journal_file = _signal_journal_file()
        journal = []
        if os.path.exists(journal_file):
            with open(journal_file, "r", encoding="utf-8") as handle:
                journal = json.load(handle)
        journal.append(snap)
        _atomic_write_json(journal_file, journal[-500:])
    except Exception as e:
        print(f"Failed to record signal snapshot: {e}")


def record_trade(trade_data):
    return _ledger_writer_trade(
        trade_data,
        LEDGER_JSON_FILE=LEDGER_JSON_FILE,
        _atomic_write_json=_atomic_write_json,
        record_trade_sqlite=record_trade_sqlite,
        current_environment=current_environment,
        __version__=__version__)


def _archive_snapshot_and_shadow_eval(
    all_factors,
    brain_cache,
    timestamp_full: str = "",
    *,
    db_path: Optional[str] = None,
    shadow_log_path: Optional[str] = None,
) -> dict:
    """Fail-soft point-in-time market snapshot archival and Layer-3 shadow evaluation."""
    summary = {"archived": 0, "shadow_logged": 0}
    try:
        factors_list = [f for f in (all_factors or []) if isinstance(f, dict) and f.get("instId")]
        if not factors_list:
            return summary
        import time as _time
        from pathlib import Path as _Path
        from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
        from scripts import risk_constants as rc
        from scripts.backtest.shadow_entries import build_entry_comparison

        ts_ms = int(_time.time() * 1000)
        target_db = _Path(db_path) if db_path else (_Path(DATA_DIR) / "candle_warehouse.db")
        wh = MarketReplayWarehouse(target_db)
        cache = brain_cache if isinstance(brain_cache, dict) else {}
        environment = current_environment().mode
        comparisons = {}
        for f in factors_list:
            inst_id = str(f.get("instId") or "")
            if not inst_id:
                continue
            evidence = cache.get(inst_id) or {}
            model = evidence.get("decision") or evidence
            context = evidence.get("market_context") or {}
            model_anchors = context.get("structural_anchors")
            anchors = model_anchors or f.get("structural_anchors")
            regime = context.get("market_regime") or f.get("market_regime") or f.get("regime")
            comparison = None
            if model.get("action") in {"BUY_LONG", "SELL_SHORT"}:
                comparison = build_entry_comparison(
                    model, model_anchors or {}, price=context.get("price"), min_rr=rc.MIN_RISK_REWARD_RATIO,
                    min_stop_atr=rc.minimum_stop_loss_atr_multiplier(),
                    atr=max(float(context.get("atr") or 0), float(f.get("atr") or 0),
                            float(f.get("atr_1h") or 0)),
                    atr_floor_ratio=rc.effective_atr_floor_ratio(f.get("tier")),
                    precision=f.get("precision", 6), market_regime=regime,
                )
            comparisons[inst_id] = comparison
            compact_payload = {
                "timestamp": timestamp_full,
                "environment": environment,
                "price": f.get("price"),
                "bidPx": f.get("bidPx"),
                "askPx": f.get("askPx"),
                "atr": f.get("atr"),
                "regime": regime,
                "fundingRate": f.get("fundingRate"),
                "oiChange24hPct": f.get("oiChange24hPct"),
                "structural_anchors": anchors,
                "structure_source": "model_input" if model_anchors else "factor" if anchors else None,
                "relative_strength": context.get("relative_strength") or f.get("relative_strength"),
                "brain_decision": cache.get(inst_id),
                "entry_comparison": comparison,
            }
            wh.save_market_snapshot(ts_ms, inst_id, compact_payload)
            closed = f.get("range_bars_15m")
            if closed:
                wh.ingest_candles(_active_venue(), inst_id, "15m", closed)
            summary["archived"] += 1

        shadow_on = rc.trading_parameter("ASTRA_SHADOW_EVAL_ENABLED")
        if shadow_on:
            log_path = shadow_log_path or os.path.join(DATA_DIR, "shadow_eval_log.jsonl")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            entries = []
            for f in factors_list:
                inst_id = str(f.get("instId") or "")
                dec = cache.get(inst_id) if isinstance(cache.get(inst_id), dict) else {}
                model = dec.get("decision") or dec
                entries.append({
                    "ts_ms": ts_ms,
                    "environment": environment,
                    "timestamp": timestamp_full,
                    "instId": inst_id,
                    "price": f.get("price"),
                    "regime": (dec.get("market_context") or {}).get("market_regime")
                    or f.get("market_regime") or f.get("regime"),
                    "brain_action": model.get("action", "WAIT"),
                    "brain_confidence": model.get("confidence", 0),
                    "baseline_score": f.get("score"),
                    "entry_comparison": comparisons.get(inst_id),
                })
            with open(log_path, "a", encoding="utf-8") as fh:
                for row in entries:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    summary["shadow_logged"] += 1
        try:
            from astra_backend.shadow_runner import step_shadow_for_account
            from astra_backend.strategy_workbench import account_key

            shadow_step = step_shadow_for_account(
                account_key(),
                all_factors=factors_list,
                live_brain_cache=cache,
                as_of_ms=ts_ms,
            )
            if shadow_step is not None:
                summary["shadow_runner"] = shadow_step
        except Exception as shadow_exc:
            print(f"[ShadowRunner] fail-soft skip: {shadow_exc}")
    except Exception as exc:
        print(f"[SnapshotWarehouse] fail-soft skip: {exc}")
    return summary
# =============================================================================
# 🧮 Enhanced Quantitative Technical Indicators Math Engine
# =============================================================================
from astra_backend.execution import (
    calc_ema,
    calc_rsi,
    calc_atr,
    calc_macd_histogram_acceleration,
    calc_obv_trend,
    calc_bollinger_squeeze,
)

# =============================================================================
# 🚀 High-Alpha Multi-Factor Extraction & Quantitative Feature Assembly
# =============================================================================
def fetch_single_instrument_data(item, all_positions, usdt_available):
    """装配单个标的的多因子特征（实现见 scripts/trader/factors.py，依赖在调用期注入）。"""
    return _fetch_single_instrument_data(
        item, all_positions, usdt_available,
        news_sentiment_file=NEWS_SENTIMENT_FILE,
        fetch_candles_direct=fetch_candles_direct,
        instrument_profile=instrument_profile,
        load_adaptive_config=load_adaptive_config,
    )

# =============================================================================
# Trailing Stop & Risk Management
# =============================================================================
def sync_cloud_algo_stop(inst_id: str, pos_side: str, new_sl: float, reason: str = "", *, verify=False, tracker=None) -> bool:
    return _cloud_protection_sync_stop(
        inst_id, pos_side, new_sl, reason, okx_rest=okx_rest, tighten_only=True, verify=verify, tracker=tracker)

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
    try:
        from scripts.trader.scale_out import execute_scale_out_if_eligible
        _so_result = execute_scale_out_if_eligible(
            f, curr_pos, trackers, timestamp_full, executed_actions,
            okx_rest=okx_rest,
            venue_registry=venue_registry,
            record_trade=record_trade,
            notify_trade_close=notify_trade_close,
            close_fee=_close_fee,
            close_trade_payload=_close_trade_payload,
            TAKER_FEE_RATE=TAKER_FEE_RATE,
            ensure_cloud_position_protection=ensure_cloud_position_protection,
        )
        _so_scaled = (
            isinstance(_so_result, tuple) and len(_so_result) >= 1 and bool(_so_result[0])
        ) or (isinstance(_so_result, dict) and bool(_so_result.get("scaled")))
        if _so_scaled and isinstance(curr_pos, dict):
            _pos_key = f"{f.get('instId', '')}_{curr_pos.get('side', '')}"
            _rem_sz = (
                _so_result.get("remaining_sz")
                if isinstance(_so_result, dict)
                else (trackers or {}).get(_pos_key, {}).get("currentSz")
            )
            if _rem_sz is not None:
                curr_pos = dict(curr_pos)
                curr_pos["pos"] = str(_rem_sz)
    except Exception as _so_err:
        print(f"[Scale-Out] 分批止盈判定跳过: {_so_err}")

    return _position_exit_manage(
        f, curr_pos, trackers, timestamp_full, executed_actions,
        _float_or_zero=_float_or_zero,
        add_stop_cooldown=add_stop_cooldown,
        build_signal_snapshot=build_signal_snapshot,
        close_position_confirmed=close_position_confirmed,
        ensure_cloud_position_protection=ensure_cloud_position_protection,
        evaluate_asset_signal=evaluate_asset_signal,
        record_signal_snapshot=record_signal_snapshot,
        record_trade=record_trade,
        sync_cloud_algo_stop=sync_cloud_algo_stop,
        venue_registry=venue_registry,
        ASSET_CLASS_PROFILES=ASSET_CLASS_PROFILES,
        TAKER_FEE_RATE=TAKER_FEE_RATE,
        TIME_STOP_ATR_BAND=TIME_STOP_ATR_BAND,
        TIME_STOP_HOURS=TIME_STOP_HOURS,
        _close_fee=_close_fee,
        _close_trade_payload=_close_trade_payload,
        notify_trade_close=notify_trade_close,
        protection_signals=protection_signals,
        ratcheted_trailing_stop=ratcheted_trailing_stop,
        resolve_decision_attribution=resolve_decision_attribution,
        load_position_entry_plan=_load_position_entry_plan,
        verify_trailing_stop=lambda *args, **kwargs: sync_cloud_algo_stop(*args, **kwargs, verify=True))

def execute_ai_position_management(real_pos_dict, trackers, timestamp_full, executed_actions):
    """执行主脑下发的持仓管理指令（实现见 scripts/trader/position_mgmt.py）。"""
    return _execute_ai_position_management_impl(
        real_pos_dict, trackers, timestamp_full, executed_actions,
        ai_position_management_file=AI_POSITION_MANAGEMENT_FILE,
        ai_tightens_stop=ai_tightens_stop,
        close_position_confirmed=close_position_confirmed,
        okx_rest=okx_rest,
        venue_registry=venue_registry,
        current_environment=current_environment,
        ensure_cloud_position_protection=ensure_cloud_position_protection,
    )

# =============================================================================
# 🧠 AstraQuant Multi-Factor Scoring & Strategy Setup Classifier
# =============================================================================
def evaluate_asset_signal(f):
    """连续多因子量化评分（-5.0 ~ +5.0，实现见 scripts/trader/signals.py）。"""
    return _evaluate_asset_signal(
        f,
        asset_class_profiles=ASSET_CLASS_PROFILES,
        is_in_stop_cooldown=is_in_stop_cooldown,
        load_adaptive_config=load_adaptive_config,
    )

def trading_session_state(now_bj=None):
    """解析当前交易时段状态（ASTRA_SESSION_FORCE=1 时强制按 full 运行）。"""
    return _session_resolve(_load_trading_session(), now_bj=now_bj,
                            force=os.getenv("ASTRA_SESSION_FORCE", "") == "1")


def _slot_guard_should_skip(now_slot: int) -> bool:
    """同槽重复触发守卫：原子记录并在同 15m 槽短时重复时返回 True。"""
    if os.path.exists(TRADER_SLOT_FILE):
        try:
            with open(TRADER_SLOT_FILE, "r", encoding="utf-8") as f:
                slot_state = json.load(f)
            same_slot = int(slot_state.get("slot", -1)) == now_slot
            recently_started = int(time.time()) - int(slot_state.get("started_at", 0) or 0) < 120
            if same_slot and recently_started:
                print("[Trader] Skip: duplicate trigger detected in this 15-minute slot")
                return True
        except Exception as _slot_exc:
            print(f"[Trader] warn 同槽去重状态不可读（{_slot_exc!r}）——本轮**无法判定**是否"
                  f"同槽重复触发，仍按正常流程执行（请检查 "
                  f"{os.path.basename(TRADER_SLOT_FILE)}）")
    _atomic_write_json(TRADER_SLOT_FILE,
                       {"slot": now_slot, "started_at": int(time.time()), "pid": os.getpid()})
    return False


def single_trader_cycle(func):
    """Prevent cron/manual overlap across the complete order-management cycle."""
    def wrapped(*args, **kwargs):
        from astra_backend.file_locks import NonBlockingFileLock
        os.makedirs(DATA_DIR, exist_ok=True)
        lock_guard = NonBlockingFileLock(TRADER_LOCK_FILE, mode=0o644)
        if not lock_guard.try_acquire():
            print("[Trader] Skip: another portfolio cycle is still running")
            return None
        try:
            now_slot = int(time.time()) // 900
            # ASTRA_SESSION_FORCE=1（后台立即运行）时仅刷新槽文件但不拦截本轮
            if os.getenv("ASTRA_SESSION_FORCE", "") == "1":
                _atomic_write_json(TRADER_SLOT_FILE,
                                   {"slot": now_slot, "started_at": int(time.time()), "pid": os.getpid()})
            elif _slot_guard_should_skip(now_slot):
                return None
            lock_guard.write_text(str(os.getpid()))
            cycle_environment = freeze_okx_environment()
            print(f"[Trader] OKX environment frozen for cycle: {cycle_environment.mode.upper()} / {cycle_environment.identity}")
            return func(*args, **kwargs)
        finally:
            unfreeze_okx_environment()
            lock_guard.release()
    return wrapped


# 观望与拦单明细渲染
def _clean_diagnostic_reason(reason: str) -> str:
    """清洗观望原因文本，去除尾部重复冗余的'观望'词缀及标点符号。"""
    if not reason:
        return ""
    r = str(reason).strip()
    redundant_suffixes = (
        "，观望", "。观望", "；观望", "、观望",
        "故观望", "保持观望", "暂观望", "，保持观望",
        "观望", "保持等待", "等待"
    )
    for sfx in redundant_suffixes:
        if r.endswith(sfx):
            r = r[:-len(sfx)].rstrip("，。；、 ")
            break
    return r


def _format_entry_diagnostics(diag) -> str:
    """把 `entry_execution.ENTRY_DIAGNOSTICS` 渲染成清晰优雅的日志文本。

    三态：`模型` = 大模型自己输出 WAIT；`风控` = 物理层拦下了它的开仓意图；
    `未作答` = 该标的未出现在模型响应里（契约允许省略，按 fail-closed 兜底）。
    纯展示函数：任何异常都由调用方吞掉，**绝不影响交易**。
    """
    parts = []
    for d in diag:
        source = str(d.get("source") or "model")
        name = str(d.get("name") or "?")
        reason = _clean_diagnostic_reason(d.get("reason") or "")
        if source == "model":
            conf = f"{float(d.get('confidence') or 0.0):.0f}%"
            parts.append(f"{name} [模型 {conf}]: {reason}")
        elif source == "gate":
            parts.append(f"{name} [风控拦截]: {reason}")
        else:
            parts.append(f"{name} [未作答]: {reason or '无新鲜决策，兜底观望'}")
    return " | ".join(parts)


def _evaluate_event_wakeup(all_factors, all_positions, trackers, strategy=None):
    """在决策周期节流槽（如 :15/:45）内运行确定性事件扫描，命中高优先级事件则突破节流唤醒主脑。"""
    wp = (
        strategy.get("wakeup_policy")
        if isinstance(strategy, dict) and isinstance(strategy.get("wakeup_policy"), dict)
        else {}
    )
    if wp.get("enabled") is False:
        return False, []
    try:
        from scripts.risk_constants import trading_parameter
        if wp.get("enabled") is not True and not int(trading_parameter("ASTRA_EVENT_WAKEUP_ENABLED") or 0):
            return False, []
    except Exception:
        return False, []
    try:
        from scripts.trader.trigger_scanner import scan_factor_triggers
    except ImportError:
        from trader.trigger_scanner import scan_factor_triggers
    state_path = os.path.join(DATA_DIR, "trigger_scanner_state.json")
    prev_state = {}
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                prev_state = loaded
        except Exception:
            prev_state = {}
    watch_path = os.path.join(DATA_DIR, "reversal_watch.json")
    if os.path.exists(watch_path):
        try:
            with open(watch_path, "r", encoding="utf-8") as wfh:
                w_data = json.load(wfh)
            now_s = time.time()
            active_w = []
            items = list(w_data.values()) if isinstance(w_data, dict) else (w_data if isinstance(w_data, list) else [])
            for row in items:
                if not isinstance(row, dict) or row.get("reeval_done"):
                    continue
                w_ts = float(row.get("ts") or 0.0)
                w_ttl = float(row.get("ttl_s") or 1800.0)
                if w_ts > 0 and 0.0 <= (now_s - w_ts) <= w_ttl:
                    active_w.append(row)
            if active_w:
                prev_state = dict(prev_state)
                prev_state["reversal_watch"] = active_w
        except Exception:
            pass
    raw_cd = wp.get("cooldown_seconds") if wp.get("cooldown_seconds") is not None else wp.get("cooldown_s")
    scan_kwargs = {
        "active_positions": all_positions,
        "trackers": trackers,
        "prev_state": prev_state,
    }
    if raw_cd is not None:
        try:
            scan_kwargs["cooldown_s"] = float(raw_cd)
        except (TypeError, ValueError):
            pass
    res = scan_factor_triggers(
        {"instruments": all_factors or []},
        **scan_kwargs,
    )
    try:
        _atomic_write_json(state_path, res.get("state") or {})
    except Exception:
        pass
    return bool(res.get("should_wake")), list(res.get("triggers") or [])


def _should_throttle_ai_cadence(now_bj=None, *, cadence_minutes=None):
    """AI 决策周期节流判定（ASTRA_AI_DECISION_INTERVAL_MINUTES>=30 时非触发窗口降级为 manage_only）。"""
    if os.getenv("ASTRA_SESSION_FORCE", "") == "1":
        return False, ""
    try:
        interval = cadence_minutes if cadence_minutes is not None else int(
            float(os.getenv("ASTRA_AI_DECISION_INTERVAL_MINUTES", "0") or 0))
    except (TypeError, ValueError):
        interval = 0
    if interval < 30:
        return False, ""
    if now_bj is None:
        now_bj = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    mins_since_day = int(now_bj.hour) * 60 + int(now_bj.minute)
    if (mins_since_day % interval) >= 15:
        return True, (
            f"[决策周期节流] ASTRA_AI_DECISION_INTERVAL_MINUTES={interval}m "
            f"(当前 {now_bj.strftime('%H:%M')} BJT) -> manage_only"
            "（本轮跳过 AI 推演与新开仓，仅执行机械止损/移动止盈/云端保护）"
        )
    return False, ""


# =============================================================================
# Master Portfolio Execution Loop
# =============================================================================
@single_trader_cycle
def execute_portfolio():
    from astra_gateway.decision_outcome import emit_decision_outcome

    # 0a. 交易时段闸门（在任何网络调用之前读取本地配置判定）
    _session = trading_session_state()
    print(_session_summary(_session))
    session_restricted = _session["mode"] == "manage_only"
    restriction_label = "非交易时段"
    from contextlib import ExitStack
    from astra_backend.strategy_workbench import applied_strategy_risk, online_strategy

    strategy = None
    try:
        strategy = online_strategy(current_environment().identity)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        session_restricted = True
        restriction_label = "策略配置读取失败"
        print(f"[Strategy] {restriction_label}: {exc}")
    with ExitStack() as _strategy_risk_stack:
        try:
            _applied_risk = _strategy_risk_stack.enter_context(
                applied_strategy_risk(current_environment().identity, strategy)
            )
            if _applied_risk:
                print(f"[Strategy] 已注入策略/账户级风控覆盖 ({len(_applied_risk)} 项): {', '.join(sorted(_applied_risk))}")
        except Exception as _risk_ov_exc:
            print(f"[Strategy] warn 策略风控覆盖加载失败（沿用基础风控）: {_risk_ov_exc}")
        return _execute_portfolio_body(
            _session=_session,
            session_restricted=session_restricted,
            restriction_label=restriction_label,
            strategy=strategy,
            emit_decision_outcome=emit_decision_outcome,
        )


def _execute_portfolio_body(*, _session, session_restricted, restriction_label, strategy, emit_decision_outcome):
    _is_event_wakeup = bool(os.getenv("ASTRA_EVENT_WAKEUP_REASON", "").strip())
    _trading_paused = (
        os.getenv("ASTRA_TRADING_PAUSED", "0").strip().lower() in ("1", "true", "yes", "on")
        and (os.getenv("ASTRA_SESSION_FORCE", "") != "1" or _is_event_wakeup)
    )
    if _trading_paused:
        print("[TRADING_PAUSED] ASTRA_TRADING_PAUSED=1 -> manage_only（已有持仓止损止盈照常维护，暂停新开仓）")
        session_restricted = True
        restriction_label = "开仓总闸暂停"
    _cadence_throttled = False
    if not session_restricted:
        from scripts.trader.confidence_sizing import confidence_tier_plan

        if confidence_tier_plan():
            from scripts.risk_constants import trading_parameter

            cadence = int(trading_parameter("ASTRA_AI_DECISION_INTERVAL_MINUTES"))
        else:
            cadence = strategy["cadence_minutes"] if strategy else None
        _cadence_skip, _cadence_msg = _should_throttle_ai_cadence(
            **({"cadence_minutes": cadence} if cadence is not None else {}))
        if _cadence_skip:
            print(_cadence_msg)
            session_restricted = True
            restriction_label = "决策周期节流"
            _cadence_throttled = True

    # 使用冻结周期的 current_environment 进行 fail-closed 入场凭证校验
    _preflight = preflight_reconcile_and_housekeeping(
        WORKSPACE_DIR=WORKSPACE_DIR,
        _run_captured=_run_captured,
        clean_stale_open_orders=clean_stale_open_orders,
        current_environment=current_environment,
        datetime=datetime,
        load_trackers=load_trackers,
        os=os,
        reconcile_pending_orders=reconcile_pending_orders    )
    if _preflight is None:
        emit_decision_outcome("skipped", "preflight_unavailable")
        return None
    entries_blocked, timestamp_full = _preflight

    # 0b. 交易时段 = `off`：相位 0/0a 已经跑完（就绪闸 + 挂单对账 + **超时挂单回收**），
    #     随后立即退出 —— 不查持仓、不动追踪止损、不叫大模型。
    #
    #     ⚠️ 为什么不是"一步都不跑"：`clean_stale_open_orders` 的陈旧判据是 4 分钟
    #     （`scripts/trader/order_lifecycle.py::STALE_MS`）。若整段休市窗口一次都不跑，
    #     窗口关闭瞬间仍未成交的**入场限价单会一直挂在交易所**。相位 0/0a 只有 3 次
    #     只读接口 + 一次撤单机会、零 token，用它换掉"陌生挂单过夜"是划算的。
    #     ⚠️ 刻意**不**改写 `data/trading_state.json`：那会用一份空状态覆盖看板上的好数据。
    if _session["mode"] == "off":
        emit_decision_outcome("skipped", "session_off")
        _disc = cycle_disclosure_payload(
            broken_venues=_BROKEN_VENUES,
            entries_blocked=entries_blocked,
            session=_session)
        print(cycle_disclosure_summary(_disc))
        write_cycle_disclosure_snapshot(
            path=CYCLE_DISCLOSURE_FILE, payload=_disc,
            _atomic_write_json=_atomic_write_json)
        return None

    # 0.5 只读形状预检：把"读得到但会被静默忽略"的形状问题**尽早指名道姓**
    #     （只警告、不阻断 —— 行为判定在加载侧：意图 fail-closed、追踪器拒绝覆盖）
    _shape_violations = data_shape_preflight_stage(
        intents_path=OPEN_INTENT_FILE,
        trackers_path=POSITION_TRACKER_FILE,
        validate_intents_file=validate_intents_file,
        validate_trackers_file=validate_trackers_file)

    # 1. Fetch Real Positions. A failed account query aborts the complete cycle.
    _phase1 = fetch_positions_and_reconcile(
        entries_blocked=entries_blocked,
        current_environment=current_environment,
        okx_rest=okx_rest,
        query_positions=query_positions,
        reconcile_reservation_ledger=reconcile_reservation_ledger)
    if _phase1 is None:
        emit_decision_outcome("skipped", "positions_unavailable")
        return None
    (active_pos_count, all_positions, entries_blocked, long_count, pending_inst_ids, real_pos_dict, reserved_long_count, reserved_short_count, reserved_slot_count, short_count, usdt_available) = _phase1

    _venue_spec = _EDITIONS.get(_active_venue())
    if _venue_spec is not None and not _venue_spec.supports_attached_tp_sl and not entries_blocked:
        from scripts.trader.cloud_protection import cleanup_flat_protection_orders

        cleanup_flat_protection_orders(all_positions, pending_inst_ids, okx_rest=okx_rest)

    # 2. Parallel fetch for the configured crypto universe
    all_factors, executed_actions, trackers = fetch_universe_and_manage_positions(
        all_positions=all_positions,
        real_pos_dict=real_pos_dict,
        timestamp_full=timestamp_full,
        usdt_available=usdt_available,
        TARGET_INSTRUMENTS=TARGET_INSTRUMENTS,
        ThreadPoolExecutor=ThreadPoolExecutor,
        build_close_evidence=build_close_evidence,
        append_close_evidence=append_close_evidence,
        fetch_single_instrument_data=fetch_single_instrument_data,
        load_trackers=load_trackers,
        manage_position_tp_and_trailing=manage_position_tp_and_trailing,
        prune_trackers=prune_trackers,
        save_trackers=save_trackers    )
    _sentinel_wake_reason = os.getenv("ASTRA_EVENT_WAKEUP_REASON", "").strip()
    if _sentinel_wake_reason:
        executed_actions.append(f"[事件哨兵唤醒] {_sentinel_wake_reason}")
    if executed_actions or len(trackers) != active_pos_count:
        _refreshed_p3 = refresh_cycle_account_state(
            query_balance=okx_rest.balances,
            query_positions=query_positions,
            pending_orders_fn=okx_rest.pending_orders,
            all_factors=all_factors,
        )
        if _refreshed_p3.get("ok"):
            all_positions = _refreshed_p3["all_positions"]
            real_pos_dict = _refreshed_p3["real_pos_dict"]
            active_pos_count = _refreshed_p3["active_pos_count"]
            long_count = _refreshed_p3["long_count"]
            short_count = _refreshed_p3["short_count"]
            usdt_available = _refreshed_p3["usdt_available"]
            if "pending_inst_ids" in _refreshed_p3:
                pending_inst_ids = _refreshed_p3["pending_inst_ids"]
                reserved_slot_count = _refreshed_p3["reserved_slot_count"]
                reserved_long_count = _refreshed_p3["reserved_long_count"]
                reserved_short_count = _refreshed_p3["reserved_short_count"]

    _cancelled_limits = []
    if pending_inst_ids and any(isinstance(x, dict) for x in (all_factors or [])):
        try:
            open_intents = load_open_intents()
        except Exception as exc:
            print(f"[限价单生命周期] 读取箱体入场意图失败: {exc}")
            open_intents = []
        _cancelled_limits = cancel_expired_or_drifted_limit_orders(
            all_factors=all_factors, okx_rest=okx_rest, executed_actions=executed_actions,
            open_intents=open_intents, account=current_environment().identity,
        )
        if _cancelled_limits:
            for _co in _cancelled_limits:
                reserved_slot_count = max(0, reserved_slot_count - 1)
                if _order_pos_side(_co.get("side", "")) == "long":
                    reserved_long_count = max(0, reserved_long_count - 1)
                else:
                    reserved_short_count = max(0, reserved_short_count - 1)
            try:
                _still_pending = {
                    str(o.get("instId") or "")
                    for o in (okx_rest.pending_orders() or [])
                    if isinstance(o, dict) and o.get("instId")
                }
                pending_inst_ids = {iid for iid in pending_inst_ids if iid in _still_pending}
            except Exception:
                pass

    # 2.5 盘中确定性事件驱动唤醒（仅在被周期节流跳过、且非人工暂停/休市时运行，零额外 LLM 成本）
    if _cadence_throttled and session_restricted and not _trading_paused and _session["mode"] == "full":
        _wake_ok, _wake_triggers = _evaluate_event_wakeup(all_factors, all_positions, trackers, strategy=strategy)
        if _wake_ok:
            _trig_summary = "; ".join(
                f"{t.get('instId', '?')}:{t.get('type', '?')}({t.get('detail', '')})"
                for t in _wake_triggers[:3]
            )
            print(f"[事件唤醒] ⚡ 命中盘中事件触发器 ({_trig_summary}) -> 突破节流立即唤醒 AI 主脑")
            executed_actions.append(f"[事件唤醒] {_trig_summary}")
            session_restricted = False
            restriction_label = "事件唤醒"

    # 4. Check Circuit Breaker & Batch AI Brain Scan (Including Active Positions Detail)
    _actions_before_p4 = len(executed_actions)
    ASSET_MARGIN_CAP, brain_cache, cb_active, cb_reason = scan_risk_gates_and_ai_brain(
        venue_position_span=venue_position_span,
        active_pos_count=active_pos_count,
        all_factors=all_factors,
        executed_actions=executed_actions,
        long_count=long_count,
        short_count=short_count,
        timestamp_full=timestamp_full,
        trackers=trackers,
        usdt_available=usdt_available,
        MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
        _collect_okx_position_payloads=_collect_okx_position_payloads,
        effective_single_asset_margin=effective_single_asset_margin,
        execute_ai_position_management=execute_ai_position_management,
        execute_batch_ai_brain_cycle=execute_batch_ai_brain_cycle,
        is_circuit_breaker_active=is_circuit_breaker_active,
        pool_is_trustworthy=pool_is_trustworthy,
        pool_state=pool_state,
        query_positions=query_positions,
        read_cycle_health=read_cycle_health,
        real_pos_dict=real_pos_dict,
        save_trackers=save_trackers,
        session_restricted=session_restricted,
        restriction_label=restriction_label,
        strategy=strategy,
    )
    if len(executed_actions) > _actions_before_p4:
        _refreshed_p4 = refresh_cycle_account_state(
            query_balance=okx_rest.balances,
            query_positions=query_positions,
            pending_orders_fn=okx_rest.pending_orders,
            all_factors=all_factors,
        )
        if _refreshed_p4.get("ok"):
            all_positions = _refreshed_p4["all_positions"]
            real_pos_dict = _refreshed_p4["real_pos_dict"]
            active_pos_count = _refreshed_p4["active_pos_count"]
            long_count = _refreshed_p4["long_count"]
            short_count = _refreshed_p4["short_count"]
            usdt_available = _refreshed_p4["usdt_available"]
            if "pending_inst_ids" in _refreshed_p4:
                pending_inst_ids = _refreshed_p4["pending_inst_ids"]
                reserved_slot_count = _refreshed_p4["reserved_slot_count"]
                reserved_long_count = _refreshed_p4["reserved_long_count"]
                reserved_short_count = _refreshed_p4["reserved_short_count"]

    # Stage 5: 平仓后同周期轻量反转重评（最多 1 次/周期，防已平仓标的错过即时反转机会）
    if not cb_active and not session_restricted and not entries_blocked and pool_is_trustworthy():
        try:
            from scripts.brain.stage5_reeval import load_fresh_reversal_watches, run_stage5_reversal_reeval

            _watch_file = os.path.join(DATA_DIR, "reversal_watch.json")
            _fresh_watches = load_fresh_reversal_watches(
                _watch_file,
                real_pos_dict=real_pos_dict,
                pending_inst_ids=pending_inst_ids,
            )
            if _fresh_watches and isinstance(brain_cache, dict):
                # This focused re-evaluation cannot replace a conditional entry from the main brain.
                _conditional_insts = {
                    iid for iid, row in brain_cache.items()
                    if isinstance(row, dict) and (
                        row.get("entry_watches")
                        or (row.get("decision") or {}).get("entry_watch_guard")
                        or str((row.get("decision") or {}).get("gate_reason") or "").startswith("entry_watch_")
                    )
                }
                _fresh_watches = [watch for watch in _fresh_watches if watch["instId"] not in _conditional_insts]
            if _fresh_watches:
                _s5_cycle_id = ""
                if isinstance(brain_cache, dict):
                    for _row in brain_cache.values():
                        if isinstance(_row, dict) and isinstance(_row.get("decision"), dict):
                            _s5_cycle_id = str(_row["decision"].get("cycle_id") or "")
                            if _s5_cycle_id:
                                break
                _s5_updates = run_stage5_reversal_reeval(
                    watched_items=_fresh_watches,
                    all_factors=all_factors,
                    active_positions=all_positions,
                    usdt_available=usdt_available,
                    strategy=strategy,
                    cycle_id=_s5_cycle_id,
                    watch_path=_watch_file,
                )
                if _s5_updates:
                    brain_cache = dict(brain_cache or {})
                    brain_cache.update(_s5_updates)
                    _s5_summary = ", ".join(
                        f"{k}:{v['decision']['action']}" for k, v in _s5_updates.items()
                    )
                    executed_actions.append(f"[Stage5重评] 平仓确认空仓后重评候选: {_s5_summary}")
        except Exception as _s5_exc:
            print(f"[Stage 5 Re-eval] warn: {_s5_exc}")

    # 非交易时段降级为 manage_only 时，brain_cache 必为空，跳过入场扫描
    entry_scan_ran = False
    if not cb_active and pool_is_trustworthy() and not session_restricted:
        entry_scan_ran = True
        execute_entry_scan(
            all_factors=all_factors,
            brain_cache=brain_cache,
            cb_active=cb_active,
            entries_blocked=entries_blocked,
            executed_actions=executed_actions,
            pending_inst_ids=pending_inst_ids,
            trackers=trackers,
            usdt_available=usdt_available,
            ASSET_MARGIN_CAP=ASSET_MARGIN_CAP,
            reserved_long_count=reserved_long_count,
            reserved_short_count=reserved_short_count,
            reserved_slot_count=reserved_slot_count,
            ASSET_CLASS_PROFILES=ASSET_CLASS_PROFILES,
            MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
            MAX_LEVERAGE=MAX_LEVERAGE,
            MAX_SAME_DIRECTION_POSITIONS=MAX_SAME_DIRECTION_POSITIONS,
            MAX_SCALE_IN_COUNT=MAX_SCALE_IN_COUNT,
            MIN_ENTRY_CONFIDENCE=MIN_ENTRY_CONFIDENCE,
            MIN_LEVERAGE=MIN_LEVERAGE,
            MIN_SCALE_IN_CONFIDENCE=MIN_SCALE_IN_CONFIDENCE,
            MIN_SCALE_IN_PROFIT_RATIO=MIN_SCALE_IN_PROFIT_RATIO,
            build_order_intent=build_order_intent,
            clamp_ai_leverage=clamp_ai_leverage,
            entry_action_message=entry_action_message,
            entry_failure_message=entry_failure_message,
            equity_margin_cap=equity_margin_cap,
            evaluate_asset_signal=evaluate_asset_signal,
            instrument_profile=instrument_profile,
            is_tradfi_market_liquid=is_tradfi_market_liquid,
            load_adaptive_config=load_adaptive_config,
            max_size_within_margin=max_size_within_margin,
            normalize_bracket_prices=normalize_bracket_prices,
            notify_trade_open=notify_trade_open,
            order_margin_gate=order_margin_gate,
            pyramiding_gate=pyramiding_gate,
            quantize_size=quantize_size,
            resolve_entry_prices=resolve_entry_prices,
            save_trackers=save_trackers,
            size_for_decision=size_for_decision,
            submit_protected_limit_order=submit_protected_limit_order,
            trade_open_kwargs=trade_open_kwargs,
            venue_executed_facts=venue_executed_facts,
        )

    # 4a-bis. 入场扫描执行后将逐标的观望/风控拦截明细写入日志（fail-soft）
    try:
        from scripts.trader.entry_execution import ENTRY_DIAGNOSTICS as _entry_diag, ENTRY_OUTCOMES
        _omitted = 0
        if isinstance(brain_cache, dict):
            _omitted = sum(1 for f in all_factors if f.get("instId") not in brain_cache)
        # 只有在**入场扫描真的跑了**时才写这一行（与上面调用点的守卫同一条件）：
        # 行存在 ⇒ 逐标的裁决已审计；行缺失 ⇒ 本轮根本没扫（熔断/池不可信/非交易时段）。
        # 否则"没有这行"会被误读成"没有观望"，而两者含义完全相反。
        if entry_scan_ran:
            _detail = _format_entry_diagnostics(_entry_diag) or "全标的均未产生观望"
            total_symbols = len(all_factors)
            if _omitted == 0:
                _audit_scope = f"全量 {total_symbols} 标的已审"
            else:
                _audit_scope = f"{total_symbols} 标的 · {_omitted} 漏答兜底"
            _line = f"[{timestamp_full}] 🔍 标的观望归因 ({_audit_scope}): {_detail}\n"
            with open(LOG_FILE, "a", encoding="utf-8") as _fh:
                _fh.write(_line)
            print(_line.strip())
        _entry_diag.clear()
    except Exception as _diag_err:
        print(f"[观望明细] 落盘失败（不影响交易）: {_diag_err}")

    entry_cycles = []
    try:
        entry_cycles = record_entry_outcomes(
            DATA_DIR, decisions=brain_cache if entry_scan_ran else {},
            outcomes=ENTRY_OUTCOMES if entry_scan_ran else {}, cancellations=_cancelled_limits,
            env=current_environment(), write_json=_atomic_write_json)
    except Exception as exc:
        print(f"[entry outcomes] Could not record cycle: {type(exc).__name__}")

    # 4b. 落盘行情取数健康快照供 /metrics 读取（fail-soft）
    write_market_data_health_snapshot(path=MARKET_DATA_HEALTH_FILE)

    # 4c. Point-in-Time 快照归档与 Layer-3 Shadow Virtual Evaluator（fail-soft）
    _archive_snapshot_and_shadow_eval(all_factors, brain_cache, timestamp_full)

    # 5. Persist Latest State for Web Monitoring Dashboard
    persist_state_and_sync_ledger(
        venue_position_span=venue_position_span,
        active_pos_count=active_pos_count,
        all_factors=all_factors,
        cb_active=cb_active,
        cb_reason=cb_reason,
        executed_actions=executed_actions,
        long_count=long_count,
        short_count=short_count,
        timestamp_full=timestamp_full,
        DATA_DIR=DATA_DIR,
        LEDGER_AUTOSYNC_ENABLED=LEDGER_AUTOSYNC_ENABLED,
        LOG_FILE=LOG_FILE,
        MAX_CONCURRENT_POSITIONS=MAX_CONCURRENT_POSITIONS,
        WORKSPACE_DIR=WORKSPACE_DIR,
        __version__=__version__,
        _atomic_write_json=_atomic_write_json,
        _run_captured=_run_captured,
        build_state_payload=build_state_payload,
        evaluate_asset_signal=evaluate_asset_signal,
        os=os    )

    # 6. 周期披露汇总与 /metrics 快照落盘
    _disc = cycle_disclosure_payload(
        broken_venues=_BROKEN_VENUES,
        entries_blocked=entries_blocked,
        shape_violations=_shape_violations,
        session=_session)
    print(cycle_disclosure_summary(_disc))
    write_cycle_disclosure_snapshot(
        path=CYCLE_DISCLOSURE_FILE, payload=_disc,
        _atomic_write_json=_atomic_write_json)

    try:
        reconcile_entry_outcomes(
            DATA_DIR, cycles=entry_cycles, env=current_environment(), okx_rest=okx_rest,
            write_json=_atomic_write_json)
    except Exception as exc:
        print(f"[entry outcomes] Could not reconcile orders: {type(exc).__name__}")

if __name__ == "__main__":
    if not selected_environment().configured:
        print("[Engine NOT READY] OKX API Key 未配置（LIVE/DEMO）——退出，不执行任何交易。")
        sys.exit(3)
    execute_portfolio()
