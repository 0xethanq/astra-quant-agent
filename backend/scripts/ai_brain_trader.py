#!/usr/bin/env python3
"""
ASTRA AI Brain Quantitative Trading Decision Engine (ai_brain_trader.py)
Batch ingests crypto perpetuals from the instrument pool into one macro-context LLM call.
Maintains a validated live decision cache and durable Web audit history.
"""

import logging
import os
import sys
from pathlib import Path

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.math_utils import safe_float as _shared_safe_float

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = Path(PROJECT_ROOT)
SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "scripts")
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import scripts.okx_rest as okx_rest
# 风控提示词与执行层共用单一事实源，防止「提示词口径 vs 代码口径」漂移
from scripts.risk_constants import (  # noqa: F401
    DAILY_LOSS_EQUITY_RATIO,
    MAX_CONCURRENT_POSITIONS_CAP,
    MAX_DAILY_LOSS_USDT,
    MAX_LEVERAGE,
    MIN_LEVERAGE,
    MAX_MARGIN_EQUITY_RATIO,
    MAX_SAME_DIRECTION_POSITIONS,
    MAX_SCALE_IN_COUNT,
    MAX_SINGLE_ASSET_MARGIN,
    MIN_ENTRY_CONFIDENCE,
    MIN_RISK_REWARD_RATIO,
    MIN_SCALE_IN_CONFIDENCE,
    MIN_SCALE_IN_PROFIT_RATIO,
    PORTFOLIO_RISK_BUDGET_USDT,
    RISK_PER_TRADE_EQUITY_RATIO,
    SINGLE_ASSET_EQUITY_RATIO,
    STOP_COOLDOWN_MINUTES,
    TIME_STOP_ATR_BAND,
    TIME_STOP_HOURS,
    effective_daily_loss_limit,
    effective_single_asset_margin,
    MAX_TOTAL_EXPOSURE_USDT,
)
import json
import time
import datetime
import urllib.request
import subprocess
import tempfile
import functools
from typing import Dict, Any, List, Optional, Tuple

try:
    from astra_backend.config import settings as standalone_settings
except ImportError:
    standalone_settings = None

try:
    from astra_backend.version import __version__
except Exception:
    __version__ = "7.6.0"


def _get_system_version_tag() -> str:
    return f"v{__version__}"

from astra_backend.config import resolve_data_dir

WORKSPACE_DIR = PROJECT_ROOT
DATA_DIR = str(resolve_data_dir(Path(WORKSPACE_DIR)))
from scripts.market_data_service import fetch_single_indicator, fetch_ticker, fetch_candles
from scripts.brain.packages import fetch_single_instrument_package as _fetch_single_instrument_package
from scripts.brain.prompt import (
    construct_full_market_prompt as _construct_full_market_prompt_impl,
)
from scripts.brain.account_text import (
    build_position_lines as _build_position_lines,
    build_pending_order_lines as _build_pending_order_lines,
)
from scripts.brain.runtime import (
    capture_policy_snapshot,
    resolve_llm_runtime,
)
from scripts.brain.snapshots import (
    update_factor_library_snapshot,
    write_prompt_snapshot,
)
from scripts.brain.cycle_runner import (
    collect_cycle_packages as _runner_collect_cycle_packages,
    execute_brain_pending_cancels_impl as _runner_execute_cancels,
    fetch_pending_orders_list_impl as _runner_fetch_pending_orders,
    pending_order_margin_usdt_impl as _runner_pending_margin_usdt,
    populate_runtime_context as _runner_populate_runtime_context,
    resolve_cycle_llm_credentials as _runner_resolve_creds,
)
from astra_backend.brain.shared_signal import (
    clear_publisher_inflight as _clear_shared_inflight, effective_shared_signal_config as _get_shared_signal_config,
    is_publisher_active as _is_shared_publisher, is_subscriber_active as _is_shared_subscriber,
    mark_publisher_inflight as _mark_shared_inflight,
)
from scripts.brain.shared_signal_cycle import (
    publish_cycle_shared_signal as _publish_cycle_shared_signal, read_llm_cost_total_usd as _read_llm_cost_total_usd,
    run_subscriber_shared_signal_cycle as _run_subscriber_shared_signal_cycle,
)
from scripts.brain.dispatch import (
    dispatch_llm_and_persist_decisions,
)
from scripts.brain.risk_budget import build_risk_budget_text  # noqa: F401
# 容错 JSON 解析；解析失败仍抛异常以维持 fail-closed
from scripts.evolution.review_context import repair_json_object
from scripts.brain.cycle_parts import (
    normalize_position_management as _normalize_position_management,
    build_effective_prompt_text as _build_effective_prompt_text,
    build_history_record as _build_history_record,
)
from scripts.brain.decisions import (
    validate_and_filter_decision as _validate_and_filter_decision_impl,
    assemble_decision_cache as _assemble_decision_cache_impl,
)
AI_DECISION_CACHE_FILE = os.path.join(DATA_DIR, "ai_brain_decisions.json")
AI_DECISION_HISTORY_FILE = os.path.join(DATA_DIR, "ai_brain_history.json")


def _ai_health_path() -> str:
    # 调用时解析 DATA_DIR——测试 patch 模块属性即封闭（律①）
    return os.path.join(DATA_DIR, "ai_health.json")


def read_cycle_health() -> dict:
    """供 trader/面板读取最近批次健康；缺文件=无记录（不误伤）。"""
    try:
        p = _ai_health_path()
        if not os.path.exists(p):
            return {}
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _record_cycle_health(status: str, reason: str = "") -> None:
    """持久化跨轮 AI 调用健康状态至 `data/ai_health.json`，连续失败时触发状态降级与告警。"""
    prev = read_cycle_health()
    from astra_backend.time_utils import now_business_iso
    now_iso = now_business_iso()
    if status == "ok":
        payload = {
            "last_status": "ok", "last_at": now_iso, "consecutive_failures": 0,
            "last_ok_at": now_iso, "last_error": None,
            "total_failures": int(prev.get("total_failures", 0) or 0),
        }
    else:
        payload = {
            "last_status": "failed", "last_at": now_iso,
            "consecutive_failures": int(prev.get("consecutive_failures", 0) or 0) + 1,
            "last_error": str(reason)[:300], "last_ok_at": prev.get("last_ok_at"),
            "total_failures": int(prev.get("total_failures", 0) or 0) + 1,
        }
    try:
        atomic_write_json(_ai_health_path(), payload)
    except Exception as exc:
        _out_log.warning("[AI Brain Batch] warn ai_health 旁车写入失败: %s", exc)
AI_POSITION_MANAGEMENT_FILE = os.path.join(DATA_DIR, "ai_position_management.json")
AI_LAST_PROMPT_FILE = os.path.join(DATA_DIR, "ai_brain_last_prompt.txt")
VENUE_HEALTH_FILE = os.path.join(DATA_DIR, "venue_health.json")
FACTOR_LIBRARY_FILE = os.path.join(DATA_DIR, "factor_library_snapshot.json")
NEWS_SENTIMENT_FILE = os.path.join(DATA_DIR, "news_sentiment.json")
AI_MEMORY_MD_FILE = os.path.join(DATA_DIR, "AI_TRADING_MEMORY.md")
AI_MEMORY_FILE = os.path.join(DATA_DIR, "ai_trading_memory.json")
PROMPT_OVERRIDE_FILE = os.path.join(DATA_DIR, "system_prompt_override.txt")
AI_BRAIN_LOCK_FILE = os.path.join(DATA_DIR, ".ai_brain_cycle.lock")
DECISION_MAX_AGE_SECONDS = 300

from astra_backend.version import __version__
from scripts.instrument_pool import load_instruments
from scripts.prompt_library import active_profile, append_layer, apply_module_layout
from astra_gateway.telemetry import ModelCallTelemetry
from scripts.llm_credentials import get_cpa_client_config as _get_cpa_client_config  # noqa: E402

TARGET_INSTRUMENTS = load_instruments()

try:  # 符号归一：把历史合成 id / 原生命中写法统一成 OKX 形态
    from astra_backend.exchanges.base import canonical_base as _canonical_base_name
except Exception:  # pragma: no cover - scripts/ 直接运行时走兜底
    try:
        from exchanges.base import canonical_base as _canonical_base_name  # type: ignore
    except Exception:
        def _canonical_base_name(symbol: str) -> str:
            s = str(symbol or "").strip().upper()
            for marker in ("-USDT-SWAP", "USDT", "_USDT", "-USDT"):
                if s.endswith(marker):
                    s = s[: -len(marker)]
                    break
            return s.replace("-", "").replace("_", "")


def atomic_write_json(path: str, payload: Any) -> None:
    """Replace JSON atomically so readers never observe a partial cache."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ai-brain-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def single_brain_cycle(func):
    """Prevent overlapping cron runs from overwriting the shared decision cache."""
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        from astra_backend.file_locks import NonBlockingFileLock
        os.makedirs(DATA_DIR, exist_ok=True)
        lock_guard = NonBlockingFileLock(AI_BRAIN_LOCK_FILE, mode=0o644)
        if not lock_guard.try_acquire():
            _out_log.info("[AI Brain Batch] Skip: another inference cycle is still running")
            return None
        try:
            lock_guard.write_text(str(os.getpid()))
            return func(*args, **kwargs)
        finally:
            lock_guard.release()
    return wrapped


def safe_float(value: Any, default: float = 0.0) -> float:
    return _shared_safe_float(value, default)


def is_same_direction_scale_request(position_side: str, action: str) -> bool:
    """Allow only same-direction scale-in requests to reach execution hard gateways."""
    side = str(position_side or "").lower()
    decision = str(action or "").upper()
    return (side == "long" and decision == "BUY_LONG") or (side == "short" and decision == "SELL_SHORT")


def get_cpa_client_config() -> Tuple[str, str]:
    return _get_cpa_client_config(standalone_settings)

def read_prompt_override() -> str:
    """读取管理员提示词覆盖层（不存在/不可读 → 空串，绝不抛）。"""
    try:
        if os.path.exists(PROMPT_OVERRIDE_FILE):
            with open(PROMPT_OVERRIDE_FILE, "r", encoding="utf-8") as handle:
                return handle.read().strip()
    except OSError as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    return ""


# 止损基准：池条目 per-instrument 值优先——与 ai_factor_trader.instrument_profile
# 同一优先级；TRADFI 等不在池内的标的回落到资产类别档（数值与 ai_factor_trader.
# ASSET_CLASS_PROFILES 逐项对齐，tests/audit/test_audit_config_p4_cleanup.py 有源码钉守着）。
_SL_ATR_BY_ASSET_CLASS = {"commodity": 1.3, "index": 1.2, "stock": 1.3, "crypto": 1.4}


def _prefer_pool_inst(candidate: str, current: str) -> bool:
    """同币多合约时的**确定性**优选（顺序无关）：USDT 永续优先，其次字典序更小。

    为什么需要它：`setdefault` 的"首值优先"会把选择权交给 `TARGET_INSTRUMENTS` 的排列顺序，
    那是**静默的任意选择**（改一行配置就换了合约）。本函数让它可解释、可复现。
    """
    cand_swap = str(candidate).endswith("-USDT-SWAP")
    curr_swap = str(current).endswith("-USDT-SWAP")
    if cand_swap != curr_swap:
        return cand_swap
    return str(candidate) < str(current)


def canonical_position_inst_id(raw: Any) -> str:
    """跨所持仓符号 → OKX 形态。

    规则：池内币种映射回池内 instId；标准 USDT 永续写法补齐成 OKX 形态；
    其余（日期合约/币本位/不认识的写法）原样保留——绝不假装认识。
    """
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    bare = text.split(":")[-1]
    # 这里原本是 `pool_by_base.setdefault(base, iid)` —— **首值优先**，
    # 按标准化基名确定性优选池内标准 USDT 永续合约（忽略列表顺序）
    pool_by_base: Dict[str, str] = {}
    for item in (TARGET_INSTRUMENTS if isinstance(TARGET_INSTRUMENTS, list) else []):
        iid = str((item or {}).get("instId") or "").strip().upper()
        if not iid:
            continue
        base = _canonical_base_name(iid)
        current = pool_by_base.get(base)
        if current is None or _prefer_pool_inst(iid, current):
            pool_by_base[base] = iid
    base = _canonical_base_name(bare)
    # 仅对标准 USDT 永续形态执行池内映射；币本位或交割合约保持原样不改写下单标的
    standard = bool(base) and bare in (base, f"{base}USDT", f"{base}_USDT",
                                       f"{base}-USDT", f"{base}-USDT-SWAP")
    if standard and base in pool_by_base:
        return pool_by_base[base]
    if standard:
        try:
            from astra_backend.editions import get_edition

            return get_edition().format_symbol(base)
        except Exception:
            return f"{base}-USDT-SWAP"
    return text


def _sl_atr_mult_for(package: Dict[str, Any]) -> float:
    """提示词里展示的止损基准＝执行层真正会用的那个数（不再硬编码 1.5~2.0x）。"""
    raw = (package or {}).get("sl_atr_mult")
    try:
        value = float(raw)
        if value > 0:
            return value
    except (TypeError, ValueError) as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    name = str((package or {}).get("name") or "").strip().upper()
    for item in (TARGET_INSTRUMENTS if isinstance(TARGET_INSTRUMENTS, list) else []):
        if str((item or {}).get("name") or "").strip().upper() == name:
            try:
                pooled = float((item or {}).get("sl_atr_mult"))
                if pooled > 0:
                    return pooled
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            break
    return float(_SL_ATR_BY_ASSET_CLASS.get(str((package or {}).get("type") or "crypto"), 1.4))


def _is_english_profile(prof: Dict[str, Any] | None) -> bool:
    if not isinstance(prof, dict):
        return False
    pid = str(prof.get("id") or "").strip().lower()
    if pid.endswith("_en"):
        return True
    if str(prof.get("locale") or "").strip().lower().startswith("en"):
        return True
    ts_mods = ((prof.get("pipelines") or {}).get("trading_system") or [])
    if isinstance(ts_mods, list):
        for mod in ts_mods:
            if isinstance(mod, dict) and str(mod.get("title") or "") == READONLY_OUTPUT_SCHEMA_EN_TITLE:
                return True
    return False


def get_effective_system_prompt(profile: Dict[str, Any] = None, context: Dict[str, Any] = None,
                                *, override_text: str | None = None) -> str:
    """模型真正收到的 System Prompt = 模块布局(SYSTEM_PROMPT) → **之后**再追加管理员覆盖层。"""
    prof = profile if isinstance(profile, dict) and profile else active_profile()
    is_en = _is_english_profile(prof)
    base_schema = READONLY_OUTPUT_SCHEMA_EN if is_en else SYSTEM_PROMPT
    label = f"{prof.get('name', 'Swing')} Trading System Prompt" if is_en else f"{prof.get('name', '稳健')}交易系统提示词模板"
    effective = apply_module_layout(
        base_schema, prof, "trading_system", label, context=context
    )
    if is_en:
        effective += (
            "\n\n[Portfolio Entry Evaluation]\n"
            "Evaluate each candidate independently on structure, net room-to-target after fees, and liquidity. "
            "Then compare same-direction exposure against active positions and pending orders; correlated assets driven "
            "by the same macro leg count as concentrated exposure. When budget is tight, keep setups with cleaner "
            "structure, lower cost, and minimal exposure overlap. Position count is a hard cap; multiple qualifying "
            "candidates may be submitted, with initial leg sizing computed by the executor from stop distance and remaining "
            "budget. If min lot size fails, skip and output WAIT — never tighten stops arbitrarily, boost leverage, or relax entry gates."
        )
    else:
        effective += (
            "\n\n【组合入场评估】\n"
            "先独立评估各候选的标的结构、扣除成本后的可达空间和流动性。"
            "再结合已有仓位与挂单比较同向敞口。同方向、同一市场驱动的多个标的视为集中暴露。"
            "预算紧张时优先保留结构更清晰、成本更低、敞口重叠更少的候选。"
            "持仓数量是上限。可以同时提交多个各自达标的候选，首仓由执行层按止损距离与剩余预算定仓。"
            "手数不足时跳过该标的并说明原因，禁止压窄止损、提高杠杆或放宽入场标准来凑仓。"
        )
    override = read_prompt_override() if override_text is None else override_text
    if override:
        header = (
            "[Admin Prompt Override (must still obey all risk and JSON constraints above)]"
            if is_en else
            "【管理员提示词覆盖层（同样必须遵守上述风控和 JSON 约束）】"
        )
        effective = f"{effective}\n\n{header}\n{override}"
    try:
        from astra_backend.editions import localize_prompt_example_symbols
        effective = localize_prompt_example_symbols(effective)
    except Exception as exc:
        _logger.debug("Prompt example symbol localization skipped: %s", exc)
    return effective


def fetch_single_instrument_package(item: Dict[str, Any]) -> Dict[str, Any]:
    """装配单标的数据包。实现见 scripts/brain/packages.py。

    门面保留同名壳：调用点（`execute_batch_ai_brain_cycle` 里的线程池提交）
    与其他模块的引用都按全局名查找，故调用点无需改动。
    两个行情函数在**调用时**注入，而不是被子模块 import 期烘焙 ——
    `pin_baseline_risk_env()` 的重载名单不含子模块，import 期绑定会让
    `patch.object(门面, "fetch_candles")` 失效。详见该模块 docstring。
    """
    return _fetch_single_instrument_package(
        item,
        fetch_candles=fetch_candles,
        fetch_single_indicator=fetch_single_indicator,
    )

from scripts.brain.output_schema import (  # noqa: F401
    READONLY_OUTPUT_SCHEMA,
    READONLY_OUTPUT_SCHEMA_EN,
    READONLY_OUTPUT_SCHEMA_EN_TITLE,
    READONLY_OUTPUT_SCHEMA_TITLE,
    SYSTEM_PROMPT,
    _SYSTEM_JSON_CONTRACT,
)


def construct_full_market_prompt(
    packages: List[Dict[str, Any]],
    pos_summary: str = "[MISSING_CONTEXT:account_positions]",
    active_positions_detail: List[Dict[str, Any]] = None,
    pending_orders_detail: List[Dict[str, Any]] = None,
    current_time_str: str = "",
    usdt_available: float = None,
    runtime_context_out: Dict[str, Any] = None,
    policy_snapshot: Dict[str, Any] = None,
    *, strategy: Dict[str, Any] | None = None, profile: Dict[str, Any] | None = None,
) -> str:
    """把本轮全市场数据渲染成用户提示词。实现见 scripts/brain/prompt.py。

    15 项依赖在**调用时**从门面全局取名 —— 其中风控常量必须与执行层同源
    （`risk_constants` 改参后由门面重载刷新），文件路径与 `safe_float` 则是
    既有测试缝。理由逐一列在 scripts/brain/prompt.py 的 docstring。

    注：不要把默认值写成同名形参（`safe_float=None` 之类）—— 那会让函数体里的
    裸名解析到形参、静默关掉这些缝。
    """
    if strategy and profile is None:
        from astra_backend.strategy_workbench import resolve_strategy_prompt_profile
        profile, _ = resolve_strategy_prompt_profile(strategy)
    return _construct_full_market_prompt_impl(
        packages, pos_summary, active_positions_detail, pending_orders_detail,
        current_time_str, usdt_available, runtime_context_out, policy_snapshot,
        safe_float=safe_float,
        sl_atr_mult_for=_sl_atr_mult_for,
        build_risk_budget_text=(lambda balance: build_risk_budget_text(balance, strategy=strategy))
        if strategy else build_risk_budget_text,
        active_profile=active_profile if profile is None else lambda: profile,
        apply_module_layout=apply_module_layout,
        system_version=__version__,
        ai_memory_md_file=AI_MEMORY_MD_FILE,
        ai_memory_file=AI_MEMORY_FILE,
        news_sentiment_file=NEWS_SENTIMENT_FILE,
        max_leverage=MAX_LEVERAGE,
        min_leverage=MIN_LEVERAGE,
        max_scale_in_count=MAX_SCALE_IN_COUNT,
        min_scale_in_confidence=MIN_SCALE_IN_CONFIDENCE,
        max_margin_equity_ratio=MAX_MARGIN_EQUITY_RATIO,
        _build_position_lines=_build_position_lines,
        _build_pending_order_lines=_build_pending_order_lines,
    )


def validate_and_filter_decision(p: Dict[str, Any], d_item: Dict[str, Any],
                                 active_inst_ids: set,
                                 active_position_sides: Dict[str, str]) -> tuple[str, str, float]:
    """单条决策校验。实现见 scripts/brain/decisions.py。

    `safe_float` 在调用时注入（它定义在本门面，不是共享叶子函数）。
    """
    return _validate_and_filter_decision_impl(
        p, d_item, active_inst_ids, active_position_sides, safe_float=safe_float)


def assemble_decision_cache(
    packages: List[Dict[str, Any]],
    decisions_dict: Dict[str, Any],
    active_inst_ids: set,
    active_position_sides: Dict[str, str],
    time_str: str,
    macro_summary: str,
    policy_snapshot: Optional[Dict[str, Any]] = None,
    council_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把已验证决策装配成标准缓存契约。实现见 scripts/brain/decisions.py。

    依赖一律在**调用时**从门面全局取名，以便既有测试缝继续生效：
    - `patch.object(abt, "DATA_DIR", …)`（test_ai_health_sidecar）
    - `patch.object(abt, "MAX_LEVERAGE"/"MIN_LEVERAGE", …)`（test_leverage_range_and_council
      断言"模型给 3 被下限抬到 5"，夹取必须读到补丁值）
    - `safe_float` / `_get_system_version_tag` 定义在本门面。

    注：不要把默认值写成同名形参 —— 那会让函数体里的裸名解析到形参、
    静默关掉补丁缝。
    """
    return _assemble_decision_cache_impl(
        packages, decisions_dict, active_inst_ids, active_position_sides,
        time_str, macro_summary,
        policy_snapshot=policy_snapshot, council_status=council_status,
        data_dir=DATA_DIR,
        max_leverage=MAX_LEVERAGE,
        min_leverage=MIN_LEVERAGE,
        safe_float=safe_float,
        get_system_version_tag=_get_system_version_tag,
        validate=lambda p_, d_, ids_, sides_: _validate_and_filter_decision_impl(
            p_, d_, ids_, sides_, safe_float=safe_float),
    )


def _pending_order_margin_usdt(o: Dict[str, Any]) -> Optional[float]:
    """计算挂单所需保证金（USDT），缺失面值或杠杆时返回 None。"""
    return _runner_pending_margin_usdt(o, TARGET_INSTRUMENTS or [])


def fetch_pending_orders_list() -> Optional[List[Dict[str, Any]]]:
    """拉取交易所当前 SWAP 挂单并附加保证金估算（fail-closed：失败或未配置时返回 None）。"""
    return _runner_fetch_pending_orders(
        okx_rest=okx_rest,
        margin_fn=_pending_order_margin_usdt,
        out_log=_out_log,
    )


def execute_brain_pending_cancels(pending_mgmt_list: List[Any]) -> List[Dict[str, Any]]:
    """通过直签 REST 执行 AI 决策的 CANCEL 撤单清单，返回逐笔执行结果。"""
    return _runner_execute_cancels(
        pending_mgmt_list,
        canonical_id_fn=canonical_position_inst_id,
        okx_rest=okx_rest,
        out_log=_out_log,
    )


@single_brain_cycle
def execute_batch_ai_brain_cycle(
    pos_summary: str = "[MISSING_CONTEXT:account_positions]",
    active_positions_detail: List[Dict[str, Any]] = None,
    usdt_available: float = None,
    policy_snapshot: Optional[Dict[str, Any]] = None,
    prefetched_factors: Optional[List[Dict[str, Any]]] = None,
    strategy: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch all symbols in the instrument pool, call the LLM once, then persist an auditable result."""
    shared_cfg = _get_shared_signal_config()
    sub_active, pub_active = _is_shared_subscriber(shared_cfg), _is_shared_publisher(shared_cfg)
    resolved = None
    if not sub_active:
        resolved = _runner_resolve_creds(
            strategy=strategy, record_cycle_health_fn=_record_cycle_health,
            get_cpa_client_config_fn=get_cpa_client_config,
        )
        if resolved is None:
            return None
        if not resolved[4] and not resolved[1]:
            _out_log.error("[AI Brain Batch] Error: CPA API Key not found")
            _record_cycle_health("failed", "CPA API Key 未配置")
            return None

    from astra_backend.time_utils import get_business_timezone

    time_str = datetime.datetime.now(get_business_timezone()).isoformat(timespec="seconds")
    (policy_hash, policy_snapshot, policy_summary, policy_version) = capture_policy_snapshot(
        _get_system_version_tag=_get_system_version_tag, policy_snapshot=policy_snapshot,
    )
    _out_log.info("[AI Brain Batch] 📌 当前决策策略快照: %s (%s)", policy_version, policy_hash)
    update_factor_library_snapshot(WORKSPACE_DIR=WORKSPACE_DIR, os=os, sys=sys)

    packages, _ = _runner_collect_cycle_packages(
        target_instruments=TARGET_INSTRUMENTS, prefetched_factors=prefetched_factors,
        fetch_single_package_fn=fetch_single_instrument_package, out_log=_out_log,
    )

    positions_context = active_positions_detail
    active_positions_detail = active_positions_detail or []
    for _p in active_positions_detail:
        if isinstance(_p, dict) and "upl" in _p:
            try:
                _p["upl"] = round(float(_p["upl"] or 0.0), 2)
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    _canonical_inst_id = canonical_position_inst_id
    active_inst_ids = {_canonical_inst_id(p.get("instId")) for p in active_positions_detail if p.get("instId")}
    active_inst_ids.discard("")
    active_position_sides = {
        _canonical_inst_id(p.get("instId")): str(p.get("side", p.get("posSide", ""))).lower()
        for p in active_positions_detail if p.get("instId")
    }
    active_position_sides.pop("", None)

    runtime_context: Dict[str, Any] = {}
    if sub_active:
        runtime_context.update(usdt_available=usdt_available, active_positions=list(active_positions_detail), as_of_ms=int(time.time() * 1000))
        if policy_snapshot is not None:
            runtime_context["policy_snapshot"] = policy_snapshot
        _runner_populate_runtime_context(
            runtime_context, min_leverage_default=MIN_LEVERAGE, max_leverage_default=MAX_LEVERAGE,
            min_rr_default=MIN_RISK_REWARD_RATIO, packages=packages,
            active_positions_detail=active_positions_detail, usdt_available=usdt_available, data_dir=DATA_DIR,
        )
        handled, sub_cache = _run_subscriber_shared_signal_cycle(
            shared_cfg=shared_cfg, packages=packages, active_inst_ids=active_inst_ids,
            active_position_sides=active_position_sides, usdt_available=usdt_available,
            runtime_context=runtime_context, policy_hash=policy_hash, policy_snapshot=policy_snapshot,
            policy_summary=policy_summary, policy_version=policy_version, time_str=time_str,
            min_leverage=int(round(MIN_LEVERAGE)), max_leverage=int(round(MAX_LEVERAGE)),
            risk_per_trade_ratio=float(RISK_PER_TRADE_EQUITY_RATIO),
            max_margin_equity_ratio=float(MAX_MARGIN_EQUITY_RATIO),
            assemble_decision_cache=assemble_decision_cache, atomic_write_json=atomic_write_json,
            normalize_position_management=_normalize_position_management,
            build_history_record=_build_history_record, record_cycle_health=_record_cycle_health,
            safe_float=safe_float, ai_decision_cache_file=AI_DECISION_CACHE_FILE,
            ai_decision_history_file=AI_DECISION_HISTORY_FILE,
            ai_position_management_file=AI_POSITION_MANAGEMENT_FILE,
            json_mod=json, os_mod=os, time_mod=time, strategy=strategy,
        )
        if handled:
            return sub_cache
        resolved = _runner_resolve_creds(
            strategy=strategy, record_cycle_health_fn=_record_cycle_health,
            get_cpa_client_config_fn=get_cpa_client_config,
        )
        if resolved is None:
            return None

    model_runtime, model_skipped, eff_mode, base_url, api_key, pinned_request = resolved
    if not api_key and not model_skipped:
        _out_log.error("[AI Brain Batch] Error: CPA API Key not found")
        _record_cycle_health("failed", "CPA API Key 未配置")
        return None

    pending_orders_list = fetch_pending_orders_list()
    _is_v3_or_pure_mode = eff_mode in {"quant_pure", "candidate_portfolio_v3"}
    if _is_v3_or_pure_mode:
        if policy_snapshot is not None:
            runtime_context["policy_snapshot"] = policy_snapshot
        runtime_context["usdt_available"] = usdt_available
        runtime_context["active_positions"] = list(active_positions_detail or [])
        runtime_context["pending_orders"] = list(pending_orders_list or [])
        runtime_context["as_of_ms"] = int(time.time() * 1000)
        prompt = ""
        effective_system_prompt = ""
    else:
        from astra_backend.strategy_workbench import resolve_strategy_prompt_profile
        try:
            pinned_profile, pinned_override = resolve_strategy_prompt_profile(strategy)
        except (ValueError, OSError, RuntimeError):
            _record_cycle_health("failed", "策略提示词加载失败")
            return None
        prompt = construct_full_market_prompt(
            packages,
            pos_summary,
            positions_context,
            pending_orders_detail=pending_orders_list,
            current_time_str=time_str,
            usdt_available=usdt_available,
            runtime_context_out=runtime_context,
            policy_snapshot=policy_snapshot,
            **({"strategy": strategy, "profile": pinned_profile} if strategy else {}),
        )
    _runner_populate_runtime_context(
        runtime_context,
        min_leverage_default=MIN_LEVERAGE,
        max_leverage_default=MAX_LEVERAGE,
        min_rr_default=MIN_RISK_REWARD_RATIO,
        packages=packages,
        active_positions_detail=active_positions_detail,
        usdt_available=usdt_available,
        data_dir=DATA_DIR,
    )
    if not _is_v3_or_pure_mode:
        effective_system_prompt = get_effective_system_prompt(
            profile=pinned_profile or active_profile(),
            context=runtime_context,
            **({"override_text": pinned_override} if pinned_profile is not None and pinned_override is not None else {}),
        )

        from astra_backend.direction_review.guard import direction_prompt_feedback
        from astra_backend.direction_review.prompt_experiment import verify_p_binding

        try:
            verify_p_binding((strategy or {}).get("prompt_profile_id"), pinned_profile, effective_system_prompt)
        except ValueError:
            _record_cycle_health("failed", "方向复核 P 提示词校验失败")
            return None
        feedback = direction_prompt_feedback(
            packages, runtime_context, str((strategy or {}).get("id") or ""), data_dir=DATA_DIR,
        )
        if feedback:
            prompt += "\n\n" + feedback
        write_prompt_snapshot(
            AI_LAST_PROMPT_FILE=AI_LAST_PROMPT_FILE,
            _build_effective_prompt_text=_build_effective_prompt_text,
            effective_system_prompt=effective_system_prompt,
            os=os,
            prompt=prompt,
            time_str=time_str,
        )

    if model_runtime:
        api_format = model_runtime["api_format"]
        effort = model_runtime["reasoning_effort"]
        execute_llm_request = pinned_request
        model_name = model_runtime["model"]
        thinking_timeout = model_runtime["thinking_timeout"]
    elif model_skipped:
        api_format = "deterministic"
        effort = "none"
        execute_llm_request = None
        model_name = eff_mode or "quant_pure"
        thinking_timeout = 0
    else:
        (api_format, api_key, base_url, effort, execute_llm_request, model_name, thinking_timeout) = resolve_llm_runtime(
            api_key=api_key, base_url=base_url, os=os,
        )

    telemetry = ModelCallTelemetry("trading_brain", model_name, str(effort), effective_system_prompt, prompt)
    _pub_cost_before = _read_llm_cost_total_usd() if pub_active else 0.0
    if pub_active:
        try:
            _mark_shared_inflight(shared_cfg["signal_file"])
        except Exception as exc:
            _out_log.warning("[SharedSignal] ⚠️ 写入 inflight 标记失败（不影响主站交易）: %s", exc)
    try:
        result = dispatch_llm_and_persist_decisions(
            AI_DECISION_CACHE_FILE=AI_DECISION_CACHE_FILE,
            AI_DECISION_HISTORY_FILE=AI_DECISION_HISTORY_FILE,
            AI_POSITION_MANAGEMENT_FILE=AI_POSITION_MANAGEMENT_FILE,
            Any=Any, Dict=Dict,
            _build_effective_prompt_text=_build_effective_prompt_text,
            _build_history_record=_build_history_record,
            _normalize_position_management=_normalize_position_management,
            _record_cycle_health=_record_cycle_health,
            active_inst_ids=active_inst_ids, active_position_sides=active_position_sides,
            api_format=api_format, api_key=api_key,
            assemble_decision_cache=assemble_decision_cache, atomic_write_json=atomic_write_json,
            base_url=base_url, effective_system_prompt=effective_system_prompt, effort=effort,
            execute_brain_pending_cancels=execute_brain_pending_cancels,
            execute_llm_request=execute_llm_request, json=json, model_name=model_name, os=os,
            packages=packages, policy_hash=policy_hash, policy_snapshot=policy_snapshot,
            policy_summary=policy_summary, policy_version=policy_version, prompt=prompt,
            repair_json_object=repair_json_object, runtime_context=runtime_context,
            safe_float=safe_float, telemetry=telemetry, thinking_timeout=thinking_timeout,
            time=time, time_str=time_str, urllib=urllib, strategy=strategy,
        )
    finally:
        if pub_active:
            _clear_shared_inflight(shared_cfg["signal_file"])
    if pub_active and isinstance(result, dict) and result:
        _publish_cycle_shared_signal(
            signal_file=shared_cfg["signal_file"], standard_cache=result, packages=packages,
            active_position_sides=active_position_sides, ai_position_management_file=AI_POSITION_MANAGEMENT_FILE,
            policy_version=policy_version, policy_hash=policy_hash, time_str=time_str, json_mod=json, os_mod=os,
            cycle_llm_cost_usd=max(0.0, _read_llm_cost_total_usd() - _pub_cost_before), publisher_health={"ok": True},
        )
    return result


def get_latest_ai_decision(inst_id: str, max_age_seconds: int = DECISION_MAX_AGE_SECONDS) -> Optional[Dict[str, Any]]:
    """Read a validated decision only while its cache timestamp is fresh."""
    if os.path.exists(AI_DECISION_CACHE_FILE):
        try:
            with open(AI_DECISION_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            item = data.get(inst_id)
            if not isinstance(item, dict):
                return None
            timestamp = int(item.get("timestamp", 0) or 0)
            if timestamp <= 0 or int(time.time()) - timestamp > max_age_seconds:
                return None
            return item
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            _logger.debug("Ignoring stale or unreadable decision cache for %s: %s", inst_id, exc)
    return None

if __name__ == "__main__":
    res = execute_batch_ai_brain_cycle("当前无持仓")
    if res:
        print("\n--- 示例标的 AI 决策结果 ---")  # noqa: T201
        for k in ["BTC-USDT-SWAP", "SOL-USDT-SWAP", "LINK-USDT-SWAP"]:
            if k in res:
                print(f"[{k}] {json.dumps(res[k]['decision'], ensure_ascii=False)}")  # noqa: T201
