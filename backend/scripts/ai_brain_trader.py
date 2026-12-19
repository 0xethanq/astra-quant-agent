#!/usr/bin/env python3
"""
ASTRA AI Brain Quantitative Trading Decision Engine (ai_brain_trader.py)
Batch ingests crypto perpetuals from the instrument pool into one macro-context LLM call.
Maintains a validated live decision cache and durable Web audit history.
"""

import os
import sys
from pathlib import Path

from astra_backend.math_utils import safe_float as _shared_safe_float

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = Path(PROJECT_ROOT)
SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "scripts")
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import scripts.okx_rest as okx_rest
# 风控提示词与执行层共用单一事实源，防止「提示词口径 vs 代码口径」漂移
from scripts.risk_constants import (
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
    effective_single_asset_margin,    MAX_TOTAL_EXPOSURE_USDT,
)
import json
import time
import datetime
import urllib.request
import subprocess
import tempfile
import functools
from typing import Dict, Any, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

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
from scripts.brain.dispatch import (
    dispatch_llm_and_persist_decisions,
)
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
        print(f"[AI Brain Batch] warn ai_health 旁车写入失败: {exc}")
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
            print("[AI Brain Batch] Skip: another inference cycle is still running")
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
    except OSError:
        pass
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
    except (TypeError, ValueError):
        pass
    name = str((package or {}).get("name") or "").strip().upper()
    for item in (TARGET_INSTRUMENTS if isinstance(TARGET_INSTRUMENTS, list) else []):
        if str((item or {}).get("name") or "").strip().upper() == name:
            try:
                pooled = float((item or {}).get("sl_atr_mult"))
                if pooled > 0:
                    return pooled
            except (TypeError, ValueError):
                pass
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
    except Exception:
        pass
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

# 只读输出 JSON Schema（由代码维护并与 dispatch.py 解析器对齐，提示词工坊只读不可改）
# READONLY_OUTPUT_SCHEMA_TITLE 与 data/prompt_library.json 的 source="base" 模块按标题对齐。
READONLY_OUTPUT_SCHEMA_TITLE = "严格 JSON 规范契约与完整输出骨架 (JSON Schema)"
READONLY_OUTPUT_SCHEMA = """==== 【严格 JSON 规范契约与完整输出骨架 (JSON Schema)】 ====
你必须直接输出一个严格合法的 JSON 对象，禁止输出任何 Markdown 代码围栏、前缀或额外文字。结构必须严格完全符合以下 JSON Schema 骨架：

{
  "schema_version": "llm_portfolio_v2",
  "macro_assessment": "30字内全市场宏观流动性与大盘走势总结",
  "regime_conflicts": [],
  "position_management": [
    {
      "instId": "BTC-USDT-SWAP",
      "action": "HOLD",
      "reduce_pct": 0.0,
      "suggested_sl_price": 0.0,
      "suggested_tp1_price": 0.0,
      "suggested_tp2_price": 0.0,
      "confidence": 0.0,
      "reason": "30字内持仓调整原因与动能简述"
    }
  ],
  "pending_orders_management": [
    {
      "ordId": "在途挂单ID",
      "instId": "BTC-USDT-SWAP",
      "action": "KEEP",
      "reason": "30字内维持或撤单原因"
    }
  ],
  "decisions": {
    "BTC-USDT-SWAP": {
      "action": "BUY_LONG",
      "playbook": "trend_continuation",
      "portfolio_rank": 1,
      "risk_weight_r": 0.75,
      "execution_style": "pullback_limit",
      "confidence": 73.5,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 79500.0,
      "take_profit_price": 83000.0,
      "stop_loss_price": 77800.0,
      "summary_reason": "顺势回踩支撑企稳限价做多",
      "market_structure": "4H大势多头，1H均线回踩企稳",
      "factor_evidence": "1H MACD柱=45.2加速度+12.8，RSI=61.5，CVD=+680万U，OBI=+28.5%，VWAP上方0.44%，费率0.0036%，R:R=2.5",
      "volume_and_oi": "量能缩量企稳，主力净流入",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "PULLBACK_CONTINUATION",
        "thesis": "4H多头延续下1H回踩VWAP价值区企稳吸筹",
        "invalidation_condition": "1H收盘跌破EMA55且CVD持续净流出或4H转BEAR",
        "expected_horizon_hours": 12
      }
    },
    "ETH-USDT-SWAP": {
      "action": "SELL_SHORT",
      "playbook": "shock_reclaim_reversal",
      "portfolio_rank": 2,
      "risk_weight_r": 0.65,
      "execution_style": "pullback_limit",
      "confidence": 76.0,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 2720.0,
      "take_profit_price": 2600.0,
      "stop_loss_price": 2780.0,
      "summary_reason": "顶背离遇阻承压放量做空",
      "market_structure": "4H震荡偏弱，1H反弹遇阻承压",
      "factor_evidence": "1H MACD柱=-8.5加速度-1.2，RSI=68.2，CVD=-420万U，OBI=-35.0%，VWAP下方0.52%，费率0.0082%，R:R=2.0",
      "volume_and_oi": "反弹缩量受阻，主力净流出",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "MEAN_REVERSION_SHORT",
        "thesis": "顶背离叠加主动卖盘流出触发阻力区做空",
        "invalidation_condition": "放量突破前高VAH且4H转BULL",
        "expected_horizon_hours": 8
      }
    }
  }
}

▍字段审计说明：
- schema_version 固定填 "llm_portfolio_v2"；regime_conflicts 在 4H 与 1H 矛盾或冲击行情时填写冲突分析数组，无冲突填 []；
- confidence 请按独立胜率概率诚实打分（50~95），严禁套用固定示例数字；
- playbook ∈ {"trend_continuation", "squeeze_breakout", "shock_continuation", "shock_reclaim_reversal", "wide_range_repricing"}；execution_style ∈ {"market_ioc", "pullback_limit", "post_only_maker"}；portfolio_rank 为正整数优先级，risk_weight_r ∈ [0.25, 1.0]；
- wide_range_repricing 仅限行情中宿主明确给出同方向 range_setup_15m 价位时选用；当 range_setup_15m 显示「无有效收回信号」或方向不匹配时，严禁选择 wide_range_repricing（普通 1H/4H 阻力反抽或结构反转请改用 trend_continuation / shock_reclaim_reversal 或 WAIT）；
- thesis_card 为可选结构化建仓卡片，用于后续持仓监控识别入场核心假设与失效触发条件；
- position_management.action 只允许: "HOLD" | "CLOSE_MARKET" | "REDUCE_PARTIAL" | "UPDATE_SL" | "UPDATE_TP" | "UPDATE_SL_TP"；严禁微利或持仓未成熟时频繁 CLOSE_MARKET，持仓无推进、结构有效破位，或显著回吐且 1H 动能反转失效时评估 CLOSE_MARKET（confidence ≥ 85.0）；action 为 REDUCE_PARTIAL 时 reduce_pct 填 0.25~0.75、否则填 0.0；action 为 UPDATE_SL 或 UPDATE_SL_TP 时 suggested_sl_price 填目标价格、否则必须填 0.0；action 为 UPDATE_TP 或 UPDATE_SL_TP 时 suggested_tp1_price/suggested_tp2_price 填目标止盈价（分批已发生时只填 tp2）、否则两者必须填 0.0；
- pending_orders_management.action 只允许: "KEEP" | "CANCEL"；挂单已大幅偏离盘口或入场逻辑失效时必须 CANCEL；
- decisions[标的].action 只允许: "BUY_LONG" | "SELL_SHORT" | "WAIT"；action 为 WAIT 时 entry_price/take_profit_price/stop_loss_price 填 0.0；
- decisions **必须覆盖标的池全部标的**；无结论也要显式输出 WAIT 并写明缺什么
  （漏答会被宿主按 fail-closed 兜底为 WAIT，并在看板上标为「未作答」，会污染你的复盘归因）；
- 每个决策的 factor_evidence 必须明确引用具体因子数值（MACD 柱/加速度、RSI、CVD、Taker 买卖比、OBI、VWAP/POC、资金费率与 ΔOI），严禁只写空泛定性词句！"""

# 兼容别名（既有引用/测试面按旧名解析；内容与上面**同一份**，不是第二份副本）。
_SYSTEM_JSON_CONTRACT = READONLY_OUTPUT_SCHEMA
# 代码基座 = 只此一段。其余正文全部来自 JSON（见 _BASE_TEMPLATE_SOURCES）。
SYSTEM_PROMPT = READONLY_OUTPUT_SCHEMA

READONLY_OUTPUT_SCHEMA_EN_TITLE = "Strict JSON Output Contract & Schema Skeleton (JSON Schema)"
READONLY_OUTPUT_SCHEMA_EN = """==== [Strict JSON Output Contract & Schema Skeleton (JSON Schema)] ====
Output a single strictly valid JSON object ONLY. No markdown code fences, prose prefix, or trailing commentary. Follow this exact JSON Schema:

{
  "schema_version": "llm_portfolio_v2",
  "macro_assessment": "Concise <=30-word market macro & liquidity summary",
  "regime_conflicts": [],
  "position_management": [
    {
      "instId": "BTC-USDT-SWAP",
      "action": "HOLD",
      "reduce_pct": 0.0,
      "suggested_sl_price": 0.0,
      "suggested_tp1_price": 0.0,
      "suggested_tp2_price": 0.0,
      "confidence": 0.0,
      "reason": "Concise position management rationale"
    }
  ],
  "pending_orders_management": [
    {
      "ordId": "pending-order-id",
      "instId": "BTC-USDT-SWAP",
      "action": "KEEP",
      "reason": "Concise rationale to keep or cancel"
    }
  ],
  "decisions": {
    "BTC-USDT-SWAP": {
      "action": "BUY_LONG",
      "playbook": "trend_continuation",
      "portfolio_rank": 1,
      "risk_weight_r": 0.75,
      "execution_style": "pullback_limit",
      "confidence": 74.0,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 79500.0,
      "take_profit_price": 83000.0,
      "stop_loss_price": 77800.0,
      "summary_reason": "4H uptrend pullback limit long at VWAP support",
      "market_structure": "4H bullish impulse, 1H EMA pullback holding support",
      "factor_evidence": "1H MACD_hist=45.2 accel=+12.8, RSI=61.5, CVD=+6.8M, OBI=+28.5%, VWAP +0.44%, funding=0.0036%, R:R=2.5",
      "volume_and_oi": "Pullback contraction with net spot/taker absorption",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "PULLBACK_CONTINUATION",
        "thesis": "4H bullish continuation pullback absorbing above VWAP value area",
        "invalidation_condition": "1H close below EMA55 with net CVD outflow or 4H flip BEAR",
        "expected_horizon_hours": 12
      }
    }
  }
}

Field Audit Rules:
- schema_version must be "llm_portfolio_v2". Cover EVERY instrument in the pool inside decisions (output explicit WAIT with missing/blocking reason when not trading).
- position_management.action: "HOLD" | "CLOSE_MARKET" | "REDUCE_PARTIAL" | "UPDATE_SL" | "UPDATE_TP" | "UPDATE_SL_TP".
- pending_orders_management.action: "KEEP" | "CANCEL".
- decisions[symbol].action: "BUY_LONG" | "SELL_SHORT" | "WAIT" (0.0 for prices when WAIT).
- playbook in {"trend_continuation", "squeeze_breakout", "shock_continuation", "shock_reclaim_reversal", "wide_range_repricing"}; execution_style in {"market_ioc", "pullback_limit", "post_only_maker"}.
- Only use wide_range_repricing when the host explicitly supplies a same-direction closed range_setup_15m reclaim signal; when range_setup_15m has no valid reclaim or points the opposite direction, NEVER output wide_range_repricing (use trend_continuation, shock_reclaim_reversal, or WAIT instead)."""


def build_risk_budget_text(usdt_available: float = None, *, strategy: Dict[str, Any] | None = None) -> str:
    """【本周期风险预算】小节。

    现在两个封顶值直接取 `risk_constants.effective_*`（与执行层同一函数对象），
    并把此前对模型完全不可见的 5 个旋钮一并披露：组合风险总预算、并发持仓上限、
    单标的绝对封顶、日亏绝对封顶、时间止损带宽。
    """
    if usdt_available is None or usdt_available < 0:
        return "[MISSING_CONTEXT:risk_budget]"
    # 动态取单一事实源对象（支持后台热重载与多用例隔离）
    import scripts.risk_constants as rc
    from scripts.trader.confidence_sizing import confidence_tier_plan, describe_tier

    param = rc.trading_parameter
    tiers = confidence_tier_plan()
    total_slots, same_side_slots = rc.effective_max_positions(len(TARGET_INSTRUMENTS))
    chandelier_enabled = (strategy["exit_policy"] == "chandelier" if strategy
                          else param("ASTRA_CHANDELIER_4H_EXIT"))
    macro_gate = "- 大盘逆势过滤已关闭。\n"
    if rc.macro_counter_filter_enabled():
        macro_gate = (
            f"- 逆 BTC/ETH 大盘 4H 的山寨币入场: 置信度 >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}%"
            f"，风险缩放 {rc.COUNTER_4H_RISK_SCALE:g}x。"
            "顺标的自身 4H 趋势的首次开仓"
            f"可按 {rc.macro_counter_min_confidence():g}% 门槛评估，仍使用上述风险缩放。\n"
        )

    # 风险预算按「实际可用余额」自适应推导：预设绝不写死绝对金额，避免与小资金账户(如 80U)冲突。
    _eq = float(usdt_available)
    _max_ratio = float(rc.MAX_MARGIN_EQUITY_RATIO or 0.20)
    _m_lo = round(_eq * 0.03, 2)
    # 动态常规区间上限：基准模式下保持 12% 稳健仓位（与历史基准对齐），激进模式下跟随 MAX_MARGIN_EQUITY_RATIO 放宽至 20%~25%
    _regular_hi_ratio = min(0.25, round(_max_ratio * 0.70, 3)) if _max_ratio > 0.20 else min(0.12, _max_ratio)
    _m_hi = round(_eq * _regular_hi_ratio, 2)
    _m_strong = round(_eq * _max_ratio, 2)
    # 单标的累计 = min(绝对封顶 600U, 权益×30%)；日亏熔断 = min(绝对封顶 150U, 权益×5%)
    _asset_cap = rc.effective_single_asset_margin(_eq)
    _daily_stop = rc.effective_daily_loss_limit(_eq)
    _daily_stop_note = (f"min({rc.MAX_DAILY_LOSS_USDT:g} 绝对封顶, 可用余额 {rc.DAILY_LOSS_EQUITY_RATIO:.0%})"
                        if _daily_stop < round(max(_eq * rc.DAILY_LOSS_EQUITY_RATIO, 1.0), 2) else f"可用余额 {rc.DAILY_LOSS_EQUITY_RATIO:.0%}")
    # 单笔上限：若配置绝对封顶则受其约束，0=不设绝对硬顶纯按可用余额比例推导
    if rc.MAX_SINGLE_ASSET_MARGIN and rc.MAX_SINGLE_ASSET_MARGIN > 0:
        _m_strong_cap = min(_m_strong, _asset_cap)
        _strong_cap_note = f"(min(权益 {_max_ratio:.0%}={_m_strong}, 单标的封顶 {round(_asset_cap, 2)})，执行层硬顶)"
        _asset_cap_note = (f"min({rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶, 可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%})"
                           if _asset_cap < round(_eq * rc.SINGLE_ASSET_EQUITY_RATIO, 2)
                           else f"可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} (按比例计算，低于 {rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶)")
    else:
        _m_strong_cap = _m_strong
        _strong_cap_note = f"(可用余额 {_max_ratio:.0%}={_m_strong}，纯按比例动态推导，不设绝对金额硬顶)"
        _asset_cap_note = f"可用余额 {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} ({rc.MAX_SINGLE_ASSET_MARGIN:g} 绝对封顶=不设绝对硬顶，纯按比例动态推导)"
    if getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) and rc.MAX_RISK_PER_TRADE_USDT > 0:
        _risk_1r_note = f"min({rc.MAX_RISK_PER_TRADE_USDT:g} 绝对封顶, 可用余额 {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%})"
    else:
        _risk_1r_note = f"可用余额 {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} (纯按比例动态推导，不设绝对金额硬顶)"
    min_stop_atr = rc.minimum_stop_loss_atr_multiplier()
    stop_floor = (
        f"- 初始止损硬下限: 入场价与止损的距离 ≥ {min_stop_atr:g} × max(标的 ATR, 1H ATR, 入场价 × 波动分层地板)。"
        f"地板比例为 {', '.join(f'{tier}={ratio:.1%}' for tier, ratio in rc.ATR_FLOOR_RATIOS.items())}，"
        f"缺省 {rc.effective_atr_floor_ratio():.1%}。"
        "止损放在交易结构失效位之外。若到最近合理止盈位的盈亏比仍不足，输出 WAIT。\n"
        if min_stop_atr > 0 else ""
    )
    if tiers and min_stop_atr > 0:
        stop_floor = (f"- 分档止损硬下限: 入场价与结构止损距离 ≥ {min_stop_atr:g} × max(真实 1H ATR, 入场价 × 0.3%)。"
                      "到最近合理目标的扣费后空间不足时输出 WAIT。\n")
    text = (
        f"【本周期风险预算｜按实际可用余额 {_eq:.2f} USDT 与后台风控配置自适应推导，严禁套用任何固定绝对金额】:\n"
        f"- 常规单笔保证金: {_m_lo} ~ {_m_hi} USDT (可用余额 3%~{_regular_hi_ratio:.0%})\n"
        f"- 强信号单笔保证金上限: {round(_m_strong_cap, 2)} USDT {_strong_cap_note}\n"
        f"- 单标的累计保证金上限(含金字塔加仓): {_asset_cap} USDT ({_asset_cap_note}，执行层已按同一 min() 硬夹)\n"
        f"- 单笔最大可承受亏损: 基准 1.0R ({_risk_1r_note})。新标的首仓最多 {rc.max_initial_entry_risk_r():g}R，再按风险缩放与组合余量定仓。\n"
        f"- 当日累计亏损熔断线: -{_daily_stop} USDT ({_daily_stop_note}，执行层已按同一 min() 硬夹)\n"
        f"- 全系统同向持仓上限: {same_side_slots} 笔 (多/空各自封顶，含在途开仓挂单)\n"
        f"- 全系统并发持仓上限: {total_slots} 笔 (按标的池容量与配置计算，含在途开仓挂单)\n"
        + (
            f"- 组合风险总预算: {rc.PORTFOLIO_RISK_BUDGET_USDT:.2f} USDT (执行层按总名义敞口强制)\n"
            if rc.PORTFOLIO_RISK_BUDGET_USDT > 0 else
            "- 组合风险总预算: 未配置额外的 USDT 总名义敞口上限，仍执行下方的组合在途止损风险预算。\n"
        )
        # 同向敞口上限现已真执行（下单前入场闸门拒开），
        # 这里必须同源披露，否则"提示词口径 == 代码口径"又多一处例外。
        + (
            f"- 同向敞口上限: {rc.MAX_TOTAL_EXPOSURE_USDT:.2f} USDT (同一标同方向合计名义额，含本单；超出执行层拒开)\n"
            if rc.MAX_TOTAL_EXPOSURE_USDT > 0 else
            "- 同向敞口上限: 未设上限 (0=不限制；仍受单标的/同向/并发上限约束)\n"
        )
        + f"- 最长持仓时间: {rc.TIME_STOP_HOURS:g} 小时 (以无进展为条件，当前有利位移不超过 {rc.TIME_STOP_ATR_BAND:g}×真实 ATR 时触发，包含亏损仓)\n"
        f"- 单笔杠杆区间: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (在区间内按信号强度自主裁决；区间外执行层自动钳制)\n"
        f"- 盈亏比 R:R 硬底线: {rc.MIN_RISK_REWARD_RATIO:.1f} (低于此值的报价执行层物理拒绝；高置信度高期望满足 ≥1.2 绝对底线可弹性放行)\n"
        # 宪法里的"目标 R:R ≥2.2/2.5"与"置信度 78%~88%"是硬编码，
        # 与可配的硬底线/门禁冲突（稳健套件门禁 85 → 78~88 一带整片必拒）。
        # 目标与标定带统一在此派生，宪法只指向本节。
        f"- 目标盈亏比 R:R: {max(1.5, float(rc.MIN_RISK_REWARD_RATIO or 0.0)):.1f} ~ {rc.MAX_RISK_REWARD_RATIO:.1f} "
        f"(上限 {rc.MAX_RISK_REWARD_RATIO:.1f}；低于硬底线一律被拒，超出上限执行层自动平滑收窄钳制，防止止盈过远)\n"
        f"- 单笔止盈止损宽度: 基准止损 {rc.STOP_LOSS_ATR_MULT:g}x 1H ATR，最大止盈宽度 ≤ {rc.MAX_TAKE_PROFIT_ATR:g}x 1H ATR (超出上限执行层自动平滑收窄至合理波段)\n"
        + stop_floor
        + f"- 置信度标定带: {float(rc.MIN_ENTRY_CONFIDENCE or 0.0):.0f}% ~ "
        f"{float(rc.MIN_ENTRY_CONFIDENCE or 0.0) + 8.0:.0f}% "
        f"(下沿=执行层新开仓门禁 {rc.MIN_ENTRY_CONFIDENCE:.0f}%，低于下沿必被物理拦截)\n"
        f"- 新开仓最低置信度门禁: {rc.MIN_ENTRY_CONFIDENCE:g}% (低于此值禁止新开仓)\n"
        + (
            "- 金字塔加仓: 已禁用 (最大加仓次数 0，在途持仓仅可 HOLD/UPDATE_SL/CLOSE_MARKET)\n"
            if rc.MAX_SCALE_IN_COUNT <= 0 else
            f"- 金字塔加仓门禁: 最多 {rc.MAX_SCALE_IN_COUNT} 次 · 底仓浮盈 ≥ {rc.MIN_SCALE_IN_PROFIT_RATIO:.1%} 且已保本 · 置信度 ≥ {rc.MIN_SCALE_IN_CONFIDENCE:g}%\n"
        )
        + (
            f"- 分批止盈机制: 【已启用】(底仓浮盈达到 {rc.SCALE_OUT_TRIGGER_ATR:g}x ATR 时，执行层自动市价平仓 {rc.SCALE_OUT_RATIO:.0%} 锁定现金利润并提损保本；模型可让剩余仓位充分奔跑博取大波段)\n"
            if rc.SCALE_OUT_ENABLED and not chandelier_enabled else
            "- 分批止盈机制: 【已禁用】(全仓奔跑至目标止盈位或触发动态追踪止损)\n"
        )
        + f"- 止损后同标的冷静期: {rc.STOP_COOLDOWN_MINUTES} 分钟 · 反手防洗盘冷静期: {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)} 分钟\n"
        + f"- 组合在途风险预算上限: Σ open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R (含在途开仓订单，已保本/锁利仓位计 0R)\n"
        + f"- 组合相关性联合在险风险上限: sqrt(r^T Σ r) <= {rc.MAX_CORRELATED_RISK_R:g}R (防高相关标的同向集中踩踏)\n"
        + f"- 逆标的自身 4H 趋势: 置信度 >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% 且风险缩放 {rc.COUNTER_4H_RISK_SCALE:g}x\n"
        + macro_gate
        + f"- AI 主动平仓冷却 {param('ASTRA_AI_CLOSE_MIN_HOLD_MINUTES'):g} 分钟，AI 主动止盈最低浮盈 {param('ASTRA_AI_CLOSE_MIN_PROFIT_R'):g}R，紧急豁免门槛 {param('ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE'):g}%。\n"
        f"- 不利资金费率硬上限: 单期绝对值 > {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h 自动拒开逆费率方向新单（含模拟盘畸形费率）。\n"
        f"- 智能委托看距市价 {param('ASTRA_SMART_MARKET_DIST_PCT'):.2%} 和高置信度 {param('ASTRA_SMART_MARKET_CONFIDENCE'):g}%。"
        f"限价穿价上限 {param('ASTRA_MAX_PRICE_CROSS_PCT'):.2%}、偏离上限 {param('ASTRA_MAX_PRICE_FAR_PCT'):.2%}。"
        f"执行盘口偏离上限 {param('ASTRA_MAX_VENUE_PRICE_DRIFT_PCT'):.2%}、点差上限 {param('ASTRA_MAX_VENUE_SPREAD_PCT'):.2%}（盘口两项 0 为关闭）。\n"
        f"- 止盈调整至少 {param('ASTRA_TP_AMEND_MIN_STEP_ATR'):g}×ATR，"
        f"收紧止盈目标{'开启' if param('ASTRA_TP_ALLOW_ADVERSE') else '关闭'}，"
        f"交易所双腿保护{'开启' if param('ASTRA_SCALE_OUT_LEGS_ENABLED') else '关闭'}。\n"
        + f"- 限价挂单生命周期: TTL {rc.LIMIT_ORDER_TTL_MINUTES} 分钟 / 偏离现价 > {rc.LIMIT_ORDER_DRIFT_ATR:g}x ATR 自动撤单\n"
        + f"- 纯 4H 吊灯追踪退出: {'已开启 (全仓 4H ATR 吊灯追踪，禁用提前分批，仍执行已配置的无进展退出)' if chandelier_enabled else '未开启 (沿用 1H 阶梯棘轮)'}"
    )
    if tiers:
        text += "\n- 置信度分档由执行层计算，最高档仍受组合余量、结构、成本及标的杠杆上限约束。"
        text += "".join(f"\n  - {describe_tier(row)}" for row in tiers)
    else:
        text += "\n- 置信度分档关闭，常规档门槛、主攻档门槛及试探档风险上限停用。"
    if rc.TIME_STOP_HOURS > 0 and param("ASTRA_TIME_DECAY_STOP_R") > 0:
        text += (f"\n- 持仓半程无推进时，已配置的保护线为 -{param('ASTRA_TIME_DECAY_STOP_R'):g}R，"
                 "执行层仅在止损仍位于价格安全侧时单向收紧。")
    else:
        text += "\n- 半程无进展保护关闭。"
    text += ("\n- 持仓复评关注 position_stagnation、adverse_reversal_warning 和 profit_giveback_warning；"
             "确认滞涨或结构失效后，可在满足持仓指令置信度与云端保护校验时减仓、收紧止损或退出。")
    if _eq < 200.0:
        text += (
            "\n- ⚠️ 小资金账户提示: 可用余额偏小，按百分比推导的保证金可能低于部分永续合约的交易所最小下单名义价值"
            "（如高单价币种 BTC 一张合约的名义价值就可能超过账户余额）。"
            "优先选择最小名义价值与账户风险预算匹配的标的，允许保留空余仓位；"
            "绝不允许通过压缩止损距离或降低盈亏比来迁就资金规模。"
            f"若某标的在当前余额下无法同时满足最小下单量、止损呼吸空间与 R:R≥{rc.MIN_RISK_REWARD_RATIO:.1f}，该标的必须输出 WAIT 并说明资金不匹配。"
        )
    try:
        from scripts.prompt_library import active_ai_locale as _active_ai_locale
        _is_en_ai = (_active_ai_locale() == "en-US")
    except Exception:
        _ai_loc_raw = str(os.environ.get("ASTRA_AI_LOCALE") or "").strip().lower()
        _is_en_ai = not _ai_loc_raw.startswith("zh")
    if _is_en_ai:
        _cap_1r = float(getattr(rc, "MAX_RISK_PER_TRADE_USDT", 0.0) or 0.0)
        _eff_risk_fn = getattr(rc, "effective_risk_per_trade", None)
        _raw_1r = round(_eq * rc.RISK_PER_TRADE_EQUITY_RATIO, 2)
        if callable(_eff_risk_fn):
            _risk_1r_usdt = round(float(_eff_risk_fn(0.0, _eq)), 2)
        else:
            _risk_1r_usdt = round(min(_raw_1r, _cap_1r), 2) if _cap_1r > 0 else _raw_1r
        _risk_1r_en = (
            f"min({_cap_1r:g} hard cap, {rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} equity)"
            if _cap_1r > 0 else f"{rc.RISK_PER_TRADE_EQUITY_RATIO:.1%} equity (unbounded proportional)"
        )
        _asset_cap_en = (
            f"min({rc.MAX_SINGLE_ASSET_MARGIN:g} hard cap, {rc.SINGLE_ASSET_EQUITY_RATIO:.0%} equity)"
            if rc.MAX_SINGLE_ASSET_MARGIN and rc.MAX_SINGLE_ASSET_MARGIN > 0
            else f"{rc.SINGLE_ASSET_EQUITY_RATIO:.0%} equity (unbounded proportional)"
        )
        _daily_en = (
            f"min({rc.MAX_DAILY_LOSS_USDT:g} hard cap, {rc.DAILY_LOSS_EQUITY_RATIO:.0%} equity)"
            if _daily_stop < round(max(_eq * rc.DAILY_LOSS_EQUITY_RATIO, 1.0), 2)
            else f"{rc.DAILY_LOSS_EQUITY_RATIO:.0%} equity"
        )
        _portfolio_budget_en = (
            f"- Portfolio Risk Budget: {rc.PORTFOLIO_RISK_BUDGET_USDT:.2f} USDT (enforced on total notional exposure)\n"
            if rc.PORTFOLIO_RISK_BUDGET_USDT > 0 else
            "- Portfolio Risk Budget: UNBOUNDED (0=no extra USDT notional cap; open_risk_R budget still applies)\n"
        )
        _exposure_cap_en = (
            f"- Same-Direction Exposure Cap: {rc.MAX_TOTAL_EXPOSURE_USDT:.2f} USDT (per-symbol same-side notional incl. order; hard reject)\n"
            if rc.MAX_TOTAL_EXPOSURE_USDT > 0 else
            "- Same-Direction Exposure Cap: UNBOUNDED (0=no cap; subject to asset/side/concurrent caps)\n"
        )
        _macro_gate_en = (
            f"- Macro Counter-Trend Filter: alt entries against BTC/ETH 4H require confidence >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% "
            f"(first aligned own-4H leg >= {rc.macro_counter_min_confidence():g}%) & risk scale {rc.COUNTER_4H_RISK_SCALE:g}x\n"
            if rc.macro_counter_filter_enabled() else
            "- Macro Counter-Trend Filter: DISABLED\n"
        )
        _pyramid_en = (
            "- Scale-In Pyramiding: DISABLED (max scale-ins 0; open positions allow HOLD/UPDATE_SL/CLOSE_MARKET only)\n"
            if rc.MAX_SCALE_IN_COUNT <= 0 else
            f"- Scale-In Pyramiding: max {rc.MAX_SCALE_IN_COUNT}x · base PnL >= {rc.MIN_SCALE_IN_PROFIT_RATIO:.1%} & at breakeven · confidence >= {rc.MIN_SCALE_IN_CONFIDENCE:g}%\n"
        )
        _scale_en = (
            f"- Scale-Out Partial TP: ENABLED (at +{rc.SCALE_OUT_TRIGGER_ATR:g}x ATR, realize {rc.SCALE_OUT_RATIO:.0%} and move SL to breakeven)\n"
            if rc.SCALE_OUT_ENABLED and not chandelier_enabled else
            "- Scale-Out Partial TP: DISABLED (trail full size via OCO / ratchet)\n"
        )
        _en_text = (
            f"[Current Cycle Risk Budget | Derived dynamically from available equity {_eq:.2f} USDT; never assume fixed dollar limits]:\n"
            f"- Standard Single-Order Margin: {_m_lo} ~ {_m_hi} USDT (3%~{_regular_hi_ratio:.0%} equity)\n"
            f"- High-Conviction Margin Cap: {round(_m_strong_cap, 2)} USDT\n"
            f"- Single-Asset Cumulative Margin Cap: {_asset_cap} USDT ({_asset_cap_en}, execution-clamped)\n"
            f"- Max Loss per Trade: {_risk_1r_usdt} USDT / 1.0R ({_risk_1r_en}; initial leg <= {rc.max_initial_entry_risk_r():g}R)\n"
            f"- Daily Loss Circuit Breaker: -{_daily_stop} USDT ({_daily_en}, execution-clamped)\n"
            f"- Max Positions: {same_side_slots} same-side / {total_slots} concurrent (including pending open orders)\n"
            + _portfolio_budget_en
            + _exposure_cap_en
            + f"- Time Stop Horizon: {rc.TIME_STOP_HOURS:g} hours (triggers when favorable excursion <= {rc.TIME_STOP_ATR_BAND:g}x ATR)\n"
            f"- Leverage Range: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (execution-clamped)\n"
            f"- Minimum R:R Floor: {rc.MIN_RISK_REWARD_RATIO:.1f} (target {max(1.5, float(rc.MIN_RISK_REWARD_RATIO or 0.0)):.1f} ~ {rc.MAX_RISK_REWARD_RATIO:.1f})\n"
            f"- SL / TP Width Baseline: SL {rc.STOP_LOSS_ATR_MULT:g}x 1H ATR (floor >= {min_stop_atr:g}x ATR), max TP <= {rc.MAX_TAKE_PROFIT_ATR:g}x 1H ATR\n"
            f"- Minimum Entry Confidence Gate: {rc.MIN_ENTRY_CONFIDENCE:g}% (calibration band {float(rc.MIN_ENTRY_CONFIDENCE or 0.0):.0f}%~{float(rc.MIN_ENTRY_CONFIDENCE or 0.0) + 8.0:.0f}%)\n"
            + _pyramid_en
            + _scale_en
            + f"- Cooldowns: post-stop {rc.STOP_COOLDOWN_MINUTES}m · reverse-whipsaw {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)}m\n"
            f"- Portfolio Risk Limits: sum open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R | correlated sqrt(r^T Sigma r) <= {rc.MAX_CORRELATED_RISK_R:g}R\n"
            f"- Counter-4H Rule: confidence >= {rc.COUNTER_4H_MIN_CONFIDENCE:g}% & scale {rc.COUNTER_4H_RISK_SCALE:g}x\n"
            + _macro_gate_en
            + f"- AI Active Close Gates: cooldown {param('ASTRA_AI_CLOSE_MIN_HOLD_MINUTES'):g}m · min profit {param('ASTRA_AI_CLOSE_MIN_PROFIT_R'):g}R · emergency bypass >= {param('ASTRA_AI_CLOSE_EMERGENCY_CONFIDENCE'):g}%\n"
            f"- Adverse Funding Hard Gate: |funding| > {param('ASTRA_MAX_ADVERSE_FUNDING_PCT'):.3%}/8h blocks counter-funding entries\n"
            f"- Limit TTL: {rc.LIMIT_ORDER_TTL_MINUTES}m / drift > {rc.LIMIT_ORDER_DRIFT_ATR:g}x ATR\n"
            f"- 4H Chandelier Exit: {'ENABLED' if chandelier_enabled else 'DISABLED (1H ratchet)'}"
        )
        if tiers:
            _en_text += "\n- Confidence Tiers: " + " | ".join(
                f"{row.get('name', 'tier')}>={row.get('min_confidence', 0)}%" for row in tiers
            )
        if _eq < 200.0:
            _en_text += (
                "\n- Small-Account Notice: available balance is small vs some min contract notionals; "
                f"pick instruments fitting R:R >= {rc.MIN_RISK_REWARD_RATIO:.1f} cleanly or output WAIT without shrinking stops."
            )
        return _en_text
    return text


def construct_full_market_prompt(
    packages: List[Dict[str, Any]],
    pos_summary: str = "[MISSING_CONTEXT:account_positions]",
    active_positions_detail: List[Dict[str, Any]] = None,
    pending_orders_detail: List[Dict[str, Any]] = None,
    current_time_str: str = "",
    usdt_available: float = None,
    runtime_context_out: Dict[str, Any] = None,
    policy_snapshot: Dict[str, Any] = None,
    *, strategy: Dict[str, Any] | None = None,
) -> str:
    """把本轮全市场数据渲染成用户提示词。实现见 scripts/brain/prompt.py。

    15 项依赖在**调用时**从门面全局取名 —— 其中风控常量必须与执行层同源
    （`risk_constants` 改参后由门面重载刷新），文件路径与 `safe_float` 则是
    既有测试缝。理由逐一列在 scripts/brain/prompt.py 的 docstring。

    注：不要把默认值写成同名形参（`safe_float=None` 之类）—— 那会让函数体里的
    裸名解析到形参、静默关掉这些缝。
    """
    profile = None
    if strategy:
        try:
            from astra_backend.strategy_workbench import resolve_strategy_prompt_profile
            profile, _ = resolve_strategy_prompt_profile(strategy)
        except Exception:
            profile = strategy.get("prompt_snapshot")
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
    """计算挂单所需保证金（USDT），缺失面值或杠杆时返回 None（不回退张数）。"""
    try:
        sz = abs(float(o.get("sz") or 0))
        px = float(o.get("px") or 0)
        lev = float(str(o.get("lever") or "").replace("x", "") or 0)
    except (TypeError, ValueError):
        return None
    if sz <= 0 or px <= 0 or lev <= 0:
        return None
    inst = str(o.get("instId") or "")
    ct = 0.0
    for item in TARGET_INSTRUMENTS or []:
        if item.get("instId") == inst:
            try:
                ct = float(item.get("ctVal") or 0.0)
            except (TypeError, ValueError):
                ct = 0.0
            break
    if ct <= 0:
        return None
    return round(sz * ct * px / lev, 2)


def fetch_pending_orders_list() -> Optional[List[Dict[str, Any]]]:
    """拉取交易所当前 SWAP 挂单并附加保证金估算（fail-closed：失败或未配置时返回 None）。"""
    try:
        fetched = okx_rest.pending_orders()
    except Exception as e:
        print(f"[AI Brain Batch] Pending orders fetch warning: {e}")
        return None
    if not isinstance(fetched, list):
        return None
    for _o in fetched:
        if isinstance(_o, dict):
            _o["margin_usdt"] = _pending_order_margin_usdt(_o)
    return fetched


def execute_brain_pending_cancels(pending_mgmt_list: List[Any]) -> List[Dict[str, Any]]:
    """通过直签 REST 执行 AI 决策的 CANCEL 撤单清单，返回逐笔执行结果。"""
    log: List[Dict[str, Any]] = []
    for p_order in pending_mgmt_list or []:
        if not isinstance(p_order, dict):
            continue
        p_act = str(p_order.get("action", "")).upper()
        p_ord_id = str(p_order.get("ordId", ""))
        raw_inst = str(p_order.get("instId", ""))
        p_inst_id = canonical_position_inst_id(raw_inst) or raw_inst
        p_reason = str(p_order.get("reason", "模型指示撤销该挂单"))
        if p_act == "CANCEL" and p_ord_id and p_inst_id:
            try:
                okx_rest.cancel_order(p_inst_id, p_ord_id)
                print(f"[AI Brain Batch] 🛑 AI自主撤回失效/过时限价单: {p_inst_id} (ordId={p_ord_id}, 原因={p_reason})")
                log.append({"ok": True, "instId": p_inst_id, "ordId": p_ord_id, "reason": p_reason})
            except Exception as exc:
                print(f"[AI Brain Batch] ⚠️ 撤单失败（直签 REST fail-closed，不做假成功，待下一周期重试）: {p_inst_id} ordId={p_ord_id}: {exc}")
                log.append({"ok": False, "instId": p_inst_id, "ordId": p_ord_id, "reason": p_reason, "error": str(exc)})
    return log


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
    model_runtime = None
    model_skipped = False
    eff_mode = ""
    if strategy is not None:
        from astra_backend.llm_manager import execute_llm_request as pinned_request
        from astra_backend.strategy_workbench import (
            QUANT_PURE_STRATEGY_MODE,
            V3_STRATEGY_MODE,
            require_online_strategy,
            resolve_strategy_model,
        )

        try:
            resolved_strategy = require_online_strategy(strategy)
            eff_mode = str(resolved_strategy.get("mode") or "")
            veto_mode = str(resolved_strategy.get("veto_mode") or "").strip().lower()
            model_skipped = eff_mode == QUANT_PURE_STRATEGY_MODE or (
                eff_mode == V3_STRATEGY_MODE and veto_mode == "deterministic"
            )
            model_runtime = resolve_strategy_model(resolved_strategy)
        except (ValueError, RuntimeError) as exc:
            _record_cycle_health("failed", str(exc))
            return None
        if model_runtime:
            base_url, api_key = model_runtime["base_url"], model_runtime["api_key"]
        else:
            base_url, api_key = "", ""
    else:
        base_url, api_key = get_cpa_client_config()
    if not api_key and not model_skipped:
        print("[AI Brain Batch] Error: CPA API Key not found")
        _record_cycle_health("failed", "CPA API Key 未配置")
        return None

    from astra_backend.time_utils import get_business_timezone
    tz_biz = get_business_timezone()
    now_bj = datetime.datetime.now(tz_biz)
    time_str = now_bj.isoformat(timespec="seconds")

    # Capture immutable Policy Snapshot at start of decision cycle
    (policy_hash, policy_snapshot, policy_summary, policy_version) = capture_policy_snapshot(
        _get_system_version_tag=_get_system_version_tag,
        policy_snapshot=policy_snapshot    )
    print(f"[AI Brain Batch] 📌 当前决策策略快照: {policy_version} ({policy_hash})")

    # 优先确保因子库快照处于新鲜窗口内（若 1 分钟后台因子任务刚写入，快照函数自动毫秒级复用）
    update_factor_library_snapshot(
        WORKSPACE_DIR=WORKSPACE_DIR,
        os=os,
        sys=sys    )

    try:
        from scripts.brain.packages import (
            QUANT_FACTOR_TIERS,
            build_package_from_cached_sources,
            load_factor_snapshot_index,
        )
    except ImportError:
        from brain.packages import (
            QUANT_FACTOR_TIERS,
            build_package_from_cached_sources,
            load_factor_snapshot_index,
        )

    snapshot_index = load_factor_snapshot_index(max_age_seconds=300.0)
    prefetched_by_id = {
        str(f.get("instId")): f
        for f in (prefetched_factors or [])
        if isinstance(f, dict) and f.get("instId")
    }

    cached_slots: List[Optional[Dict[str, Any]]] = [None] * len(TARGET_INSTRUMENTS)
    missing_items: List[Tuple[int, Dict[str, Any]]] = []
    for idx, item in enumerate(TARGET_INSTRUMENTS):
        iid = item.get("instId") if isinstance(item, dict) else None
        prefetched = prefetched_by_id.get(str(iid)) if iid else None
        cached_pkg = build_package_from_cached_sources(
            item,
            prefetched_factor=prefetched,
            snapshot_entry=snapshot_index.get(str(iid)) if iid else None,
        )
        if cached_pkg is not None:
            cached_slots[idx] = cached_pkg
        else:
            missing_items.append((idx, item))

    reused_count = len(TARGET_INSTRUMENTS) - len(missing_items)
    if missing_items:
        print(f"[AI Brain Batch] 复用本周期预取与因子快照 {reused_count}/{len(TARGET_INSTRUMENTS)} 标的，并发补采 {len(missing_items)} 标的...")
        with ThreadPoolExecutor(max_workers=min(4, len(missing_items))) as executor:
            fetched_list = list(executor.map(fetch_single_instrument_package, [it for _, it in missing_items]))
        for (idx, _), pkg in zip(missing_items, fetched_list):
            cached_slots[idx] = pkg
    else:
        print(f"[AI Brain Batch] 零冗余复用本周期预取行情与新鲜因子快照 ({reused_count}/{len(TARGET_INSTRUMENTS)} 标的)")
    packages = [p for p in cached_slots if p is not None]

    # 顶级聪明钱与大户持仓数据接入（若快照已携带可用 smart_money 则直接复用）
    try:
        try:
            from scripts.factors.smart_money import fetch_smart_money_for_symbol
        except ImportError:
            from factors.smart_money import fetch_smart_money_for_symbol
        for pkg in packages:
            if isinstance(pkg.get("smart_money"), dict) and pkg["smart_money"].get("available"):
                continue
            ccy = pkg.get("ccy") or pkg.get("name") or ""
            if not ccy and "-" in pkg.get("instId", ""):
                ccy = pkg["instId"].split("-")[0]
            sm_data = fetch_smart_money_for_symbol(ccy, price=float(pkg.get("price") or 0.0))
            if sm_data:
                if pkg.get("lsRatio") == "N/A" and sm_data.get("lsRatio"):
                    pkg["lsRatio"] = sm_data["lsRatio"]
                if pkg.get("takerNetUsd") == "N/A" and sm_data.get("takerNetUsd"):
                    pkg["takerNetUsd"] = sm_data["takerNetUsd"]
                pkg["smart_money"] = {
                    "available": True,
                    "weighted_long_pct": sm_data.get("weighted_long_pct", "--"),
                    "net_flow_usdt": sm_data.get("takerNetUsd", "--"),
                    "avg_long_entry": "--",
                    "avg_short_entry": "--",
                    "top_win_rate": "--",
                }
    except Exception as exc:
        print(f"[AI Brain Batch] 聪明钱数据注入降级: {exc}")

    positions_context = active_positions_detail
    active_positions_detail = active_positions_detail or []

    # 2026 前缀防抖归一化：将持仓浮盈 upl 等浮点数规范化为 2 位定点数，消除微末浮点抖动
    for _p in active_positions_detail:
        if isinstance(_p, dict) and "upl" in _p:
            try:
                _p["upl"] = round(float(_p["upl"] or 0.0), 2)
            except (TypeError, ValueError):
                pass

    # 跨所 id 归一（模块级 canonical_position_inst_id，含单元测试）
    def _canonical_inst_id(raw: Any) -> str:
        return canonical_position_inst_id(raw)

    active_inst_ids = {
        _canonical_inst_id(p.get("instId")) for p in active_positions_detail if p.get("instId")
    }
    active_inst_ids.discard("")
    active_position_sides = {
        _canonical_inst_id(p.get("instId")): str(p.get("side", p.get("posSide", ""))).lower()
        for p in active_positions_detail if p.get("instId")
    }
    active_position_sides.pop("", None)

    # 为回退补采的包一次性填充 7 梯队因子（免循环重复读盘）
    try:
        _refresh_idx = snapshot_index or load_factor_snapshot_index()
        for _pkg in packages:
            _inst_key = str(_pkg.get("instId", ""))
            _entry = _refresh_idx.get(_inst_key)
            if isinstance(_entry, dict):
                if not _pkg.get("quant_factors"):
                    _fresh_tiers = {
                        _t_name: _entry[_t_name]
                        for _t_name in QUANT_FACTOR_TIERS
                        if isinstance(_entry.get(_t_name), dict)
                    }
                    if _fresh_tiers:
                        _pkg["quant_factors"] = _fresh_tiers
                for _mk in ("composite_alpha_score", "signal_recommendation"):
                    if _pkg.get(_mk) is None and _entry.get(_mk) is not None:
                        _pkg[_mk] = _entry[_mk]
    except Exception as _qf_err:
        print(f"[AI Brain Batch] Quant factor refresh warning: {_qf_err}")

    # Fetch live pending limit orders from exchange（V5 直签 REST，行为契约见 fetch_pending_orders_list）
    runtime_context = {}
    pending_orders_list = fetch_pending_orders_list()
    pinned_profile = None
    pinned_override = None
    if strategy:
        try:
            from astra_backend.strategy_workbench import resolve_strategy_prompt_profile
            pinned_profile, pinned_override = resolve_strategy_prompt_profile(strategy)
        except Exception:
            pinned_profile = (strategy or {}).get("prompt_snapshot")
            pinned_override = (strategy or {}).get("prompt_override")
    prompt = construct_full_market_prompt(
        packages, pos_summary, positions_context, pending_orders_detail=pending_orders_list,
        current_time_str=time_str, usdt_available=usdt_available, runtime_context_out=runtime_context,
        policy_snapshot=policy_snapshot, **({"strategy": strategy} if strategy else {}),
    )
    try:
        from astra_backend.strategy_workbench import account_key as _wb_account_key
        runtime_context.setdefault("account_key", _wb_account_key())
    except Exception:
        runtime_context.setdefault("account_key", "default")
    try:
        from astra_backend.editions import active_venue as _ed_active_venue
        runtime_context.setdefault("venue", _ed_active_venue())
    except Exception:
        runtime_context.setdefault("venue", "okx")
    try:
        from scripts.okx_runtime import current_environment as _okx_cur_env
        runtime_context.setdefault("environment", str(getattr(_okx_cur_env(), "mode", None) or "unknown"))
    except Exception:
        runtime_context.setdefault("environment", "unknown")
    try:
        import scripts.risk_constants as _rc
        runtime_context.setdefault("min_leverage", max(1, int(round(float(_rc.MIN_LEVERAGE or MIN_LEVERAGE or 1)))))
        runtime_context.setdefault("max_leverage", max(runtime_context["min_leverage"], int(round(float(_rc.MAX_LEVERAGE or MAX_LEVERAGE or 5)))))
        # PortfolioPlanV2 applies cost-adjusted hard floor (1.2); order_risk enforces full dynamic EV & MIN_RISK_REWARD_RATIO
        runtime_context.setdefault("min_net_rr", round(min(1.2, max(1.0, float(_rc.MIN_RISK_REWARD_RATIO or MIN_RISK_REWARD_RATIO or 1.2))), 2))
    except Exception:
        runtime_context.setdefault("min_net_rr", 1.2)
    effective_system_prompt = get_effective_system_prompt(
        profile=pinned_profile or active_profile(), context=runtime_context,
        **({"override_text": pinned_override} if pinned_profile is not None and pinned_override is not None else {}),
    )

    # Save Realtime Prompt Snapshot for Web Transparent Inspection
    write_prompt_snapshot(
        AI_LAST_PROMPT_FILE=AI_LAST_PROMPT_FILE,
        _build_effective_prompt_text=_build_effective_prompt_text,
        effective_system_prompt=effective_system_prompt,
        os=os,
        prompt=prompt,
        time_str=time_str    )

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
            api_key=api_key, base_url=base_url, os=os)

    telemetry = ModelCallTelemetry(
        "trading_brain", model_name, str(effort), effective_system_prompt, prompt
    )
    return dispatch_llm_and_persist_decisions(
        AI_DECISION_CACHE_FILE=AI_DECISION_CACHE_FILE,
        AI_DECISION_HISTORY_FILE=AI_DECISION_HISTORY_FILE,
        AI_POSITION_MANAGEMENT_FILE=AI_POSITION_MANAGEMENT_FILE,
        Any=Any,
        Dict=Dict,
        _build_effective_prompt_text=_build_effective_prompt_text,
        _build_history_record=_build_history_record,
        _normalize_position_management=_normalize_position_management,
        _record_cycle_health=_record_cycle_health,
        active_inst_ids=active_inst_ids,
        active_position_sides=active_position_sides,
        api_format=api_format,
        api_key=api_key,
        assemble_decision_cache=assemble_decision_cache,
        atomic_write_json=atomic_write_json,
        base_url=base_url,
        effective_system_prompt=effective_system_prompt,
        effort=effort,
        execute_brain_pending_cancels=execute_brain_pending_cancels,
        execute_llm_request=execute_llm_request,
        json=json,
        model_name=model_name,
        os=os,
        packages=packages,
        policy_hash=policy_hash,
        policy_snapshot=policy_snapshot,
        policy_summary=policy_summary,
        policy_version=policy_version,
        prompt=prompt,
        repair_json_object=repair_json_object,
        runtime_context=runtime_context,
        safe_float=safe_float,
        telemetry=telemetry,
        thinking_timeout=thinking_timeout,
        time=time,
        time_str=time_str,
        urllib=urllib,
        strategy=strategy,
    )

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
        except Exception:
            pass
    return None

if __name__ == "__main__":
    res = execute_batch_ai_brain_cycle("当前无持仓")
    if res:
        print("\n--- 示例标的 AI 决策结果 ---")
        for k in ["BTC-USDT-SWAP", "SOL-USDT-SWAP", "LINK-USDT-SWAP"]:
            if k in res:
                print(f"[{k}]", json.dumps(res[k]["decision"], ensure_ascii=False))
