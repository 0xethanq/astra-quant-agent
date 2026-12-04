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
from risk_constants import (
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
import fcntl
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

WORKSPACE_DIR = PROJECT_ROOT
DATA_DIR = os.path.join(WORKSPACE_DIR, "data")
from market_data_service import fetch_single_indicator, fetch_ticker, fetch_candles
# 结构优化阶段4·B3：单标的数据包装配已搬入 scripts/brain/packages.py（门面保留薄壳）
from scripts.brain.packages import fetch_single_instrument_package as _fetch_single_instrument_package
from scripts.brain.prompt import (
    construct_full_market_prompt as _construct_full_market_prompt_impl,
)
# 第三十刀：在途持仓/挂单文本装配搬入 account_text，按调用期注入（同名参数解析陷阱见
# construct_full_market_prompt 的 docstring）。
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
# 容错 JSON 解析（2026-09-30）：与自进化复盘共用同一份实现。
# 动机：模型输出里"字符串内裸换行 / 尾逗号 / 前后散文"极常见，而主脑解析失败会走到
# 外层 except ⇒ `_record_cycle_health("failed")` + 返回 None ⇒ **整个交易周期没有决策**。
# 一枚裸换行不该有这个代价。修不动时仍抛异常（fail-closed，行为与修复前一致）。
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
    """审计监控面：trader 为 15 分钟短驻进程，内存计数跨轮即失忆——连续失败
    计数持久化到 data/ai_health.json。04:45 起 14 轮 LLM 停摆但巡检 rc=0 全绿
    的根因就是失败终态没有任何跨进程可查痕迹。>=2 连续失败由 data_health 降
    PARTIAL、由 trader 在 executed_actions 显式告警。"""
    prev = read_cycle_health()
    now_iso = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat()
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
from instrument_pool import load_instruments
from prompt_library import active_profile, append_layer, apply_module_layout
from astra_gateway.telemetry import ModelCallTelemetry
from llm_credentials import get_cpa_client_config as _get_cpa_client_config  # noqa: E402

TARGET_INSTRUMENTS = load_instruments()

try:  # 符号归一（审计 P2-12）：把历史合成 id / 原生命中写法统一成 OKX 形态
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
        os.makedirs(DATA_DIR, exist_ok=True)
        lock_handle = open(AI_BRAIN_LOCK_FILE, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_handle.close()
            print("[AI Brain Batch] Skip: another inference cycle is still running")
            return None
        try:
            lock_handle.seek(0)
            lock_handle.truncate()
            lock_handle.write(str(os.getpid()))
            lock_handle.flush()
            return func(*args, **kwargs)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()
    return wrapped


def safe_float(value: Any, default: float = 0.0) -> float:
    """薄壳：转调单一事实源（`astra_backend.math_utils.safe_float`，第一百五十刀）。

    语义与既有实现逐条一致（`nan`/`±inf`/不可转 ⇒ `default`；`bool` 按 `float()`）——
    只是不再各写一份（三份等价实现的漂移代价是"因子与风控静默算出不同的数"）。
    """
    return _shared_safe_float(value, default)


def is_same_direction_scale_request(position_side: str, action: str) -> bool:
    """Allow only same-direction scale-in requests to reach execution hard gateways."""
    side = str(position_side or "").lower()
    decision = str(action or "").upper()
    return (side == "long" and decision == "BUY_LONG") or (side == "short" and decision == "SELL_SHORT")


def get_cpa_client_config() -> Tuple[str, str]:
    """薄壳：调用时解析门面全局，使测试的 patch / 直接赋值生效。

    实现已迁往 astra_backend.llm.credentials（结构优化阶段 4·B3 第四十六刀）。
    ⚠️ `standalone_settings` 必须**在这里**读取后传入 —— 门面全局会被测试
    patch / 原地 reload，子模块 import 期绑定会读到陈旧副本。
    """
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


# 止损基准（审计 P2-5）：池条目 per-instrument 值优先——与 ai_factor_trader.instrument_profile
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
    """跨所持仓符号 → OKX 形态（审计 P2-12，模块级便于直接测试）。

    规则：池内币种映射回池内 instId；标准 USDT 永续写法补齐成 OKX 形态；
    其余（日期合约/币本位/不认识的写法）原样保留——绝不假装认识。
    """
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    bare = text.split(":")[-1]
    # 第一百八十三刀：这里原本是 `pool_by_base.setdefault(base, iid)` —— **首值优先**，
    # 于是"同一个币有多个池内合约"时选哪个**取决于 TARGET_INSTRUMENTS 的顺序**（静默的
    # 任意选择；增删一个条目就会换合约，进而换下单标的）。真机核对：当前 9 个目标合约
    # **同币重复为 0**，所以这是潜在风险而非现行错误。改成**与顺序无关的确定性优选**：
    #   1) 优先标准 USDT 永续（`BASE-USDT-SWAP`）；
    #   2) 其余按字典序取最小。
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
    # 第一百八十五刀：`canonical_base` 修好"非 USDT 计价"的提取后（`BTC-USDC` → `BTC`、
    # `BTC-USD-SWAP` → `BTC`），**池查找必须加一道"标准形态"闸**，否则币本位/日期合约
    # 会因为币种相同而被映射到池内的 **USDT 永续**（`BTC-USD-SWAP` → `BTC-USDT-SWAP`）——
    # 那是**换了下单标的**，直接违背本函数"其余原样保留，绝不假装认识"的契约
    # （既有用例 `test_unknown_forms_are_preserved_verbatim` 当场判红，救回一刀）。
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


def get_effective_system_prompt(profile: Dict[str, Any] = None, context: Dict[str, Any] = None) -> str:
    """模型真正收到的 System Prompt = 模块布局(SYSTEM_PROMPT) → **之后**再追加管理员覆盖层。

    审计 P1-3(2026-09-13)：旧实现把覆盖层拼在 SYSTEM_PROMPT 尾部再交给
    `apply_module_layout(..., "trading_system", ...)`——而该布局只输出被列名的模块，
    未列名的 base 段（正是这段覆盖层）被直接丢弃，且 fail-closed 只对 trading_user 生效。
    于是 UI 承诺"下一次 AI 推演循环将自动叠加此提示词覆盖层"，模型却从未收到过。
    现在覆盖层在布局**之后**拼接，顺序与 UI 呈现一致；接口侧同样调用本函数，
    保证「看到的」= 「模型收到的」。
    """
    prof = profile if isinstance(profile, dict) and profile else active_profile()
    effective = apply_module_layout(
        SYSTEM_PROMPT, prof, "trading_system", f"{prof.get('name', '稳健')}交易系统提示词模板", context=context
    )
    override = read_prompt_override()
    if override:
        effective = f"{effective}\n\n【管理员提示词覆盖层（同样必须遵守上述风控和 JSON 约束）】\n{override}"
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

# ── 只读输出 JSON Schema（代码所有，工坊只读不可改）──────────────────────────
# 2026-09-30 提示词体系重构（用户批准）：除本 Schema 外，**所有提示词正文已迁出
# Python**，只存 `data/prompt_library.json`（可在提示词工坊里编辑）。
#
# 为什么只留它：Schema 是模型输出的**机器契约** —— 字段名/取值枚举必须与
# `scripts/brain/dispatch.py` 的解析器逐字对齐，用户改一个字就可能让整轮决策
# 解析失败（实测一次"字符串裸换行"就足以打掉一个交易周期）。故它归代码所有、
# 在工坊里标记只读，`validate_profile` 会拒绝任何改动。
#
# 标题是**接口**：`data/prompt_library.json` 里那条 `source="base"` 的只读模块
# 按标题与本常量对齐（`normalize_base_modules` 按标题认亲）。
READONLY_OUTPUT_SCHEMA_TITLE = "严格 JSON 规范契约与完整输出骨架 (JSON Schema)"
READONLY_OUTPUT_SCHEMA = """==== 【严格 JSON 规范契约与完整输出骨架 (JSON Schema)】 ====
你必须直接输出一个严格合法的 JSON 对象，禁止输出任何 Markdown 代码围栏、前缀或额外文字。结构必须严格完全符合以下 JSON Schema 骨架：

{
  "macro_assessment": "30字内全市场宏观流动性与大盘走势总结",
  "position_management": [
    {
      "instId": "BTC-USDT-SWAP",
      "action": "HOLD",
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
      "thesis_card": {
        "setup_type": "PULLBACK_CONTINUATION",
        "thesis": "4H多头延续下1H回踩VWAP价值区企稳吸筹",
        "invalidation_condition": "1H收盘跌破EMA55且CVD持续净流出或4H转BEAR",
        "expected_horizon_hours": 12
      }
    },
    "ETH-USDT-SWAP": {
      "action": "SELL_SHORT",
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
- confidence 请按独立胜率概率诚实打分（50~95），严禁套用固定示例数字；
- thesis_card 为可选结构化建仓卡片，用于后续持仓监控识别入场核心假设与失效触发条件；
- position_management.action 只允许: "HOLD" | "CLOSE_MARKET" | "UPDATE_SL" | "UPDATE_TP" | "UPDATE_SL_TP"；严禁微利或持仓未成熟时频繁 CLOSE_MARKET，仅在盈利超过 +0.65R 后出现显著峰值回撤且 1H 动能反转失效、或持仓成熟且 1H 结构有效破位时输出 CLOSE_MARKET（confidence ≥ 85.0）；action 为 UPDATE_SL 或 UPDATE_SL_TP 时 suggested_sl_price 填目标价格、否则必须填 0.0；action 为 UPDATE_TP 或 UPDATE_SL_TP 时 suggested_tp1_price/suggested_tp2_price 填目标止盈价（分批已发生时只填 tp2）、否则两者必须填 0.0；
- pending_orders_management.action 只允许: "KEEP" | "CANCEL"；挂单已大幅偏离盘口或入场逻辑失效时必须 CANCEL；
- decisions[标的].action 只允许: "BUY_LONG" | "SELL_SHORT" | "WAIT"；action 为 WAIT 时 entry_price/take_profit_price/stop_loss_price 填 0.0；
- decisions **必须覆盖标的池全部标的**；无结论也要显式输出 WAIT 并写明缺什么
  （漏答会被宿主按 fail-closed 兜底为 WAIT，并在看板上标为「未作答」，会污染你的复盘归因）；
- 每个决策的 factor_evidence 必须明确引用具体因子数值（MACD 柱/加速度、RSI、CVD、Taker 买卖比、OBI、VWAP/POC、资金费率与 ΔOI），严禁只写空泛定性词句！"""

# 兼容别名（既有引用/测试面按旧名解析；内容与上面**同一份**，不是第二份副本）。
_SYSTEM_JSON_CONTRACT = READONLY_OUTPUT_SCHEMA
# 代码基座 = 只此一段。其余正文全部来自 JSON（见 _BASE_TEMPLATE_SOURCES）。
SYSTEM_PROMPT = READONLY_OUTPUT_SCHEMA


def build_risk_budget_text(usdt_available: float = None) -> str:
    """【本周期风险预算】小节（审计 P1-1，2026-09-13）。

    旧实现自己算「权益×5% / 权益×30%」，漏掉了绝对封顶，于是模型看到
    单标的 1496.82U / 日亏 −249.47U，而引擎执行 `min(600, 1496.82)`=600U、
    `min(150, 249.47)`=150U（虚高 2.49× / 1.66×）——偏偏 SYSTEM PROMPT 要求模型
    "一切金额类参数一律以【本周期风险预算】小节为准"，模型据此规划的是不存在的空间。

    现在两个封顶值直接取 `risk_constants.effective_*`（与执行层同一函数对象），
    并把此前对模型完全不可见的 5 个旋钮一并披露：组合风险总预算、并发持仓上限、
    单标的绝对封顶、日亏绝对封顶、时间止损带宽。
    """
    if usdt_available is None or usdt_available < 0:
        return "[MISSING_CONTEXT:risk_budget]"
    # 动态取单一事实源对象（支持后台热重载与多用例隔离）
    import scripts.risk_constants as rc
    param = rc.trading_parameter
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
    text = (
        f"【本周期风险预算｜按实际可用余额 {_eq:.2f} USDT 与后台风控配置自适应推导，严禁套用任何固定绝对金额】:\n"
        f"- 常规单笔保证金: {_m_lo} ~ {_m_hi} USDT (可用余额 3%~{_regular_hi_ratio:.0%})\n"
        f"- 强信号单笔保证金上限: {round(_m_strong_cap, 2)} USDT {_strong_cap_note}\n"
        f"- 单标的累计保证金上限(含金字塔加仓): {_asset_cap} USDT ({_asset_cap_note}，执行层已按同一 min() 硬夹)\n"
        f"- 单笔最大可承受亏损: 以 1.0R 为基准 ({_risk_1r_note}，执行层已按同一 min() 硬夹)\n"
        f"- 当日累计亏损熔断线: -{_daily_stop} USDT ({_daily_stop_note}，执行层已按同一 min() 硬夹)\n"
        f"- 全系统同向持仓上限: {rc.MAX_SAME_DIRECTION_POSITIONS} 笔 (多/空各自封顶，执行层硬拦截)\n"
        f"- 全系统并发持仓上限: "
        + (f"{rc.MAX_CONCURRENT_POSITIONS_CAP} 笔 (执行层硬拦截)\n" if rc.MAX_CONCURRENT_POSITIONS_CAP > 0
           else "未单独设限 (0=不额外收紧；实际受标的池容量与同向上限约束)\n")
        + (
            f"- 组合风险总预算: {rc.PORTFOLIO_RISK_BUDGET_USDT:.2f} USDT (执行层按总名义敞口强制)\n"
            if rc.PORTFOLIO_RISK_BUDGET_USDT > 0 else
            "- 组合风险总预算: 未设上限 (0=引擎不封顶，仅受单标的/同向/并发上限约束)\n"
        )
        # 审计 P2-1：同向敞口上限现已真执行（下单前入场闸门拒开），
        # 这里必须同源披露，否则"提示词口径 == 代码口径"又多一处例外。
        + (
            f"- 同向敞口上限: {rc.MAX_TOTAL_EXPOSURE_USDT:.2f} USDT (同一标同方向合计名义额，含本单；超出执行层拒开)\n"
            if rc.MAX_TOTAL_EXPOSURE_USDT > 0 else
            "- 同向敞口上限: 未设上限 (0=不限制；仍受单标的/同向/并发上限约束)\n"
        )
        + f"- 最长持仓时间: {rc.TIME_STOP_HOURS:g} 小时 (超时且横盘无突破将被时间止损离场；横盘判定带宽 ±{rc.TIME_STOP_ATR_BAND:.0%} ATR)\n"
        f"- 单笔杠杆区间: {rc.MIN_LEVERAGE:g}x ~ {rc.MAX_LEVERAGE:g}x (在区间内按信号强度自主裁决；区间外执行层自动钳制)\n"
        f"- 盈亏比 R:R 硬底线: {rc.MIN_RISK_REWARD_RATIO:.1f} (低于此值的报价执行层物理拒绝；高置信度高期望满足 ≥1.2 绝对底线可弹性放行)\n"
        # 审计 P3-4：宪法里的"目标 R:R ≥2.2/2.5"与"置信度 78%~88%"是硬编码，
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
            if rc.SCALE_OUT_ENABLED else
            "- 分批止盈机制: 【已禁用】(全仓奔跑至目标止盈位或触发动态追踪止损)\n"
        )
        + f"- 止损后同标的冷静期: {rc.STOP_COOLDOWN_MINUTES} 分钟 · 反手防洗盘冷静期: {int(param('ASTRA_WHIPSAW_REVERSE_COOLDOWN_MINUTES') or 0)} 分钟\n"
        + f"- 组合在途风险预算上限: Σ open_risk_R <= {rc.MAX_PORTFOLIO_OPEN_RISK_R:g}R (已保本/锁利仓位计 0R)\n"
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
        + f"- 4H 量化双引擎否决模式: {'已开启 (S4/S5b 确定性信号 + AI 风险否决官)' if param('ASTRA_QUANT_VETO_ENABLED') else '未开启 (全市场 AI 自主决策)'}\n"
        + f"- 纯 4H 吊灯追踪退出: {'已开启 (全仓 4H ATR 吊灯追踪，禁用提前分批与短线时间止损)' if param('ASTRA_CHANDELIER_4H_EXIT') else '未开启 (沿用 1H 阶梯棘轮)'}"
    )
    if _eq < 200.0:
        text += (
            "\n- ⚠️ 小资金账户提示: 可用余额偏小，按百分比推导的保证金可能低于部分永续合约的交易所最小下单名义价值"
            "（如高单价币种 BTC 一张合约的名义价值就可能超过账户余额）。此时应当【减少同时持有的标的数量】、"
            "优先选择最小名义价值与账户规模匹配的标的，或适度提高单笔保证金占比；"
            "绝不允许通过压缩止损距离或降低盈亏比来迁就资金规模。"
            f"若某标的在当前余额下无法同时满足最小下单量、止损呼吸空间与 R:R≥{rc.MIN_RISK_REWARD_RATIO:.1f}，该标的必须输出 WAIT 并说明资金不匹配。"
        )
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
) -> str:
    """把本轮全市场数据渲染成用户提示词。实现见 scripts/brain/prompt.py。

    15 项依赖在**调用时**从门面全局取名 —— 其中风控常量必须与执行层同源
    （`risk_constants` 改参后由门面重载刷新），文件路径与 `safe_float` 则是
    既有测试缝。理由逐一列在 scripts/brain/prompt.py 的 docstring。

    注：不要把默认值写成同名形参（`safe_float=None` 之类）—— 那会让函数体里的
    裸名解析到形参、静默关掉这些缝。
    """
    return _construct_full_market_prompt_impl(
        packages, pos_summary, active_positions_detail, pending_orders_detail,
        current_time_str, usdt_available, runtime_context_out, policy_snapshot,
        safe_float=safe_float,
        sl_atr_mult_for=_sl_atr_mult_for,
        build_risk_budget_text=build_risk_budget_text,
        active_profile=active_profile,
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
    """挂单的**保证金**（USDT）。

    用户 2026-09-28 拍板：全系统不再用「张」表达仓位 —— 各币种的合约面值
    算法都不一样（BTC 一张 0.01 币、XRP 一张 100 币），
    模型看到"5 张"根本无从判断规模。保证金是唯一跨场所、跨币种可比的量。

    取不到（缺面值/缺杠杆/数值非法）返回 `None`，由文案层写 `--` ——
    **绝不回落张数**。
    """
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
    """拉取交易所当前全部 SWAP 挂单（V5 直签 REST，US-003）。

    行为契约（对齐历史 CLI 挂单查询）：返回列表=成功；查询失败/未配置
    凭证（OKXNotConfigured）→ 告警并返回 None。fail-closed：绝不回退命令行子进程。

    每笔挂单额外附上 `margin_usdt`（保证金，钱口径）供提示词展示 ——
    消费方（`brain/account_text.build_pending_order_lines`）不得再显示张数。
    """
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
    """执行 AI 决策的 CANCEL 清单（V5 直签 REST，US-003）。

    仅当撤单真实成功才打印 🛑（旧 CLI 版失败也无条件打印成功，属假告警，已修正）；
    单笔失败打印 ⚠️ 并继续处理其余项，返回执行日志供测试与审计。
    """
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
) -> Optional[Dict[str, Any]]:
    """Fetch all symbols in the instrument pool, call the LLM once, then persist an auditable result."""
    base_url, api_key = get_cpa_client_config()
    if not api_key:
        print("[AI Brain Batch] Error: CPA API Key not found")
        _record_cycle_health("failed", "CPA API Key 未配置")
        return None

    tz_bj = datetime.timezone(datetime.timedelta(hours=8))
    now_bj = datetime.datetime.now(tz_bj)
    time_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")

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
        cached_pkg = build_package_from_cached_sources(
            item,
            prefetched_factor=prefetched_by_id.get(str(iid)) if iid else None,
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

    # 审计 P2-12：跨所 id 归一（模块级 canonical_position_inst_id，含单元测试）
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
    # 审计D(2026-09-13)：package_by_id 死构造清除（全函数无消费）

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
    pending_orders_list = fetch_pending_orders_list()

    runtime_context = {}
    prompt = construct_full_market_prompt(packages, pos_summary, positions_context, pending_orders_detail=pending_orders_list, current_time_str=time_str, usdt_available=usdt_available, runtime_context_out=runtime_context, policy_snapshot=policy_snapshot)

    profile = active_profile()
    # 审计 P1-3：覆盖层由 get_effective_system_prompt 在布局**之后**追加（此前被布局丢弃）
    effective_system_prompt = get_effective_system_prompt(profile=profile, context=runtime_context)

    # Save Realtime Prompt Snapshot for Web Transparent Inspection
    write_prompt_snapshot(
        AI_LAST_PROMPT_FILE=AI_LAST_PROMPT_FILE,
        _build_effective_prompt_text=_build_effective_prompt_text,
        effective_system_prompt=effective_system_prompt,
        os=os,
        prompt=prompt,
        time_str=time_str    )

    (api_format, api_key, base_url, effort, execute_llm_request, model_name, thinking_timeout) = resolve_llm_runtime(
        api_key=api_key,
        base_url=base_url,
        os=os    )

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
        urllib=urllib    )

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
