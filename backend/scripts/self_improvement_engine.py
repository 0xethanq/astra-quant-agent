#!/usr/bin/env python3
"""
ASTRA AI LLM-Native Self-Improvement & Strategy Evolution Engine (self_improvement_engine.py)
Focuses purely on Crypto Alpha generation & dynamic quantitative risk adaptation.
Eliminates rigid cooldown bans in favor of dynamic volatility-adjusted thresholds,
asymmetric Kelly bet-sizing, and LLM cognitive post-mortem lessons.
"""

import os
import sys
import json
import logging

_logger = logging.getLogger(__name__)
import time
import datetime
import urllib.request
import tempfile
import hashlib
from typing import Dict, Any, List, Optional, Tuple

from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = Path(PROJECT_ROOT)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from astra_backend.config import env_bool, env_float, env_str, settings as standalone_settings
except ImportError:
    from astra_backend.env_loader import env_value
    standalone_settings = None

    def env_bool(key: str, default: bool = False) -> bool:
        raw = env_str(key, "").strip().lower()
        return default if not raw else raw in ("1", "true", "yes", "on")

    def env_str(key: str, default: str = "") -> str:
        raw = env_value(key)
        return str(raw) if raw is not None else default

    def env_float(key: str, default: float = 0.0) -> float:
        raw = env_value(key)
        if raw is None or not str(raw).strip():
            return default
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return default

WORKSPACE_DIR = PROJECT_ROOT
DATA_DIR = os.path.join(WORKSPACE_DIR, "data")
LOGS_DIR = os.path.join(WORKSPACE_DIR, "logs")

LEDGER_JSON_FILE = os.path.join(DATA_DIR, "trading_ledger.json")
REPORT_JSON_FILE = os.path.join(DATA_DIR, "self_improvement_report.json")
AI_DECISIONS_FILE = os.path.join(DATA_DIR, "ai_brain_decisions.json")
AI_MEMORY_FILE = os.path.join(DATA_DIR, "ai_trading_memory.json")
AI_MEMORY_MD_FILE = os.path.join(DATA_DIR, "AI_TRADING_MEMORY.md")
EVOLUTION_LAST_PROMPT_FILE = os.path.join(DATA_DIR, "self_improvement_last_prompt.txt")
LOG_FILE = os.path.join(LOGS_DIR, "self_improvement.log")
EVOLUTION_LOCK_FILE = os.path.join(DATA_DIR, ".self_improvement.lock")

from astra_backend.version import __version__
from scripts.instrument_pool import load_instruments
from scripts.prompt_library import active_profile, apply_module_layout
from astra_gateway.telemetry import ModelCallTelemetry

# 数理快照可观测性聚簇外提到 scripts/evolution/observability.py。
# 这里**再导出**（不是搬空）——外部 `from scripts.self_improvement_engine import
# EVOLUTION_SYSTEM_PROMPT` 式的引用与既有测试都按门面名解析，故门面必须继续提供。
# ⚠️ 注意：`SNAPSHOT_MAX_STALE_SECONDS` / `SIDE_ALIASES` **留在本文件** ——
# 它们属于 join 侧（`_match_snapshot`），不属于可观测性判定。
from scripts.evolution.memory_review import apply_memory_review
from scripts.evolution.cohort import (  # noqa: E402,F401
    DETERMINISTIC_MIN_SAMPLE,
    MIN_LLM_LESSON_SAMPLE,
    _DETERMINISTIC_PREFIX,
    archive_and_reset_poisoned_evolution_state_impl as _cohort_archive_reset,
    coerce_display_str as _coerce_display_str,
    derive_deterministic_insights_impl as _cohort_derive_insights,
    filter_lessons_by_observable_cohort_impl as _cohort_filter_lessons,
    time_stop_hours_default as _time_stop_hours_default,
)
from scripts.evolution.llm_review import (  # noqa: E402
    call_llm_evolution_review_impl as _llm_call_review,
    clear_model_cooldown_impl as _llm_clear_cooldown,
    compose_evolution_prompts_impl as _llm_compose_prompts,
    compute_multi_dimensional_breakdown_impl as _llm_breakdown,
    load_model_cooldowns_impl as _llm_load_cooldowns,
    note_model_billing_failure_impl as _llm_note_billing_failure,
)
from scripts.evolution.review_context import (
    normalize_asset_multipliers,
    parse_review_json,
)
from scripts.evolution.report import build_evolution_report
from scripts.evolution.ledger_join import (  # noqa: E402
    load_closed_trades_impl as _lj_load_closed_trades,
    load_signal_journal_impl as _lj_load_signal_journal,
    match_snapshot_impl as _lj_match_snapshot,
)
from scripts.evolution.observability import (  # noqa: E402,F401
    DYNAMICS_FIELDS,
    DYNAMICS_OBSERVED_MIN,
    RETIRED_DYNAMICS_FIELDS,
    _parse_bj,
    audit_snapshot_observability,
    classify_snapshot_observability,
    prune_snapshot,
    render_observability_brief,
)
from llm_credentials import get_cpa_client_config as _get_cpa_client_config  # noqa: E402
from astra_backend.math_utils import clamp as _clamp
TARGET_INSTRUMENTS = [item["name"] for item in load_instruments()]

def atomic_write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".evolution-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def clamp(value, lower, upper, default):
    """把 value 夹到 [lower, upper]；不可比较时返回 default。

    已收敛到 `astra_backend.math_utils.clamp`。

    ⚠️ 名字保留在本模块：调用点按全局名查找，且 `patch.object(模块, "clamp")`
    是既有接缝（别名赋值会让它失效）。
    """
    return _clamp(value, lower, upper, default)


def single_evolution_cycle(func):
    def wrapped(*args, **kwargs):
        from astra_backend.file_locks import NonBlockingFileLock
        lock_guard = NonBlockingFileLock(EVOLUTION_LOCK_FILE, mode=0o644)
        if not lock_guard.try_acquire():
            log_msg("Self-evolution skipped: another cycle is still running")
            return None
        try:
            return func(*args, **kwargs)
        finally:
            lock_guard.release()
    return wrapped


def _log_file() -> str:
    """在调用期解析日志路径，支持通过 `ASTRA_SELF_IMPROVEMENT_LOG` 环境变量覆盖默认位置。"""
    return env_str("ASTRA_SELF_IMPROVEMENT_LOG") or LOG_FILE


from astra_backend.logging_setup import get_stdout_logger

_out_log = get_stdout_logger(__name__)


def log_msg(msg: str):
    tz_bj = datetime.timezone(datetime.timedelta(hours=8))
    timestamp = datetime.datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {msg}"
    _out_log.info("%s", line)
    try:
        target = _log_file()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as exc:
        _logger.debug("Failed to append self_improvement log %s: %s", target, exc)

def get_cpa_client_config() -> Tuple[str, str]:
    return _get_cpa_client_config(standalone_settings)

# 快照可观测性与时间窗门槛
SNAPSHOT_MAX_STALE_SECONDS = 6 * 3600
#: 限价单撮合成交后、在下一个 15 分钟巡检周期首次被 trackers 建档捕获的最大时差（20分钟）
SNAPSHOT_MAX_POST_FILL_LAG_SECONDS = 1200
SIDE_ALIASES = {"多": "long", "空": "short", "long": "long", "short": "short"}


#: 复盘调用失败的分类标记（用于决定重试策略）。
_PARSE_ERROR_MARKERS = (
    "JSONDecodeError", "Expecting value", "Expecting ',' delimiter",
    "Expecting property name", "Expecting ':' delimiter", "Invalid control character",
    "Unterminated string", "Extra data", "Invalid \\escape",
)
_BILLING_AUTH_ERROR_MARKERS = (
    "402", "401", "403", "INSUFFICIENT_BALANCE", "insufficient_balance", "insufficient balance",
    "余额不足", "Unauthorized", "unauthorized", "invalid_api_key", "Invalid API key",
    "account_deactivated", "quota",
)

#: 同模型修复重试时追加到 **user** 消息的格式指令。
EVOLUTION_JSON_REPAIR_HINT = (
    "【格式修复要求】你上一次的回复不是合法 JSON（解析在字符层面失败）。"
    "现在请**只输出一个 JSON 对象**，并严格遵守："
    "① 字符串内部严禁出现裸换行或制表符 —— 需要换行时写成 \\n 转义；"
    "② 严禁尾逗号（数组/对象最后一项后面不要逗号）；"
    "③ 不要输出任何解释性文字、前后缀或 Markdown 代码围栏。"
)


def classify_evolution_llm_error(message: str) -> str:
    """把复盘调用失败分成 `parse` / `billing` / `transport` 三类。

    - `parse`：模型回复**语法**不合法（可零成本同模型修一次）；
    - `billing`：计费/鉴权不可用（换再多模型也没用，须跳过该候选）；
    - `transport`：网关/超时等其余情况（沿用既有"换一个模型试一次"策略）。
    """
    text = str(message or "")
    if any(marker in text for marker in _PARSE_ERROR_MARKERS):
        return "parse"
    if any(marker in text for marker in _BILLING_AUTH_ERROR_MARKERS):
        return "billing"
    return "transport"


#: 回退候选计费/鉴权冷却文件路径（仅作用于自进化回退选择，到期或单次成功即解除）。
EVOLUTION_MODEL_COOLDOWN_FILE = os.path.join(DATA_DIR, "evolution_model_cooldown.json")


def _cooldown_file() -> str:
    """在调用时解析冷却文件路径，支持测试环境变量重定向。"""
    return env_str("ASTRA_EVOLUTION_MODEL_COOLDOWN_FILE") or EVOLUTION_MODEL_COOLDOWN_FILE
#: 默认冷却 60 分钟：足够覆盖同一轮调度与相邻周期，又短于下一次 6 小时复盘。
EVOLUTION_MODEL_COOLDOWN_SECONDS = 3600.0


def _cooldown_window_seconds() -> float:
    """冷却窗口（秒）。`ASTRA_EVOLUTION_MODEL_COOLDOWN_SECONDS` 可覆盖（测试与运维用）。"""
    val = env_float("ASTRA_EVOLUTION_MODEL_COOLDOWN_SECONDS", EVOLUTION_MODEL_COOLDOWN_SECONDS)
    return max(0.0, val)


def load_model_cooldowns(now: Optional[float] = None) -> Dict[str, float]:
    """读取冷却表 `{model_id: 到期时间戳}`，顺带剔除已过期项。"""
    return _llm_load_cooldowns(cooldown_file=_cooldown_file(), now=now, logger=_logger)


def model_in_cooldown(model_id: str, now: Optional[float] = None) -> bool:
    """该模型是否仍在“计费/鉴权不可用”冷却窗口内。"""
    return str(model_id or "").strip() in load_model_cooldowns(now)


def note_model_billing_failure(model_id: str, reason: str = "", now: Optional[float] = None) -> float:
    """记一次“计费/鉴权不可用”，返回冷却到期时间戳；返回 0 表示没记成。"""
    return _llm_note_billing_failure(
        model_id,
        reason,
        now,
        cooldown_file=_cooldown_file(),
        window=_cooldown_window_seconds(),
        load_cooldowns_fn=load_model_cooldowns,
        atomic_write_json_fn=atomic_write_json,
    )


def clear_model_cooldown(model_id: str) -> bool:
    """解除某模型的冷却，返回是否真的清掉了。"""
    return _llm_clear_cooldown(
        model_id,
        cooldown_file=_cooldown_file(),
        load_cooldowns_fn=load_model_cooldowns,
        atomic_write_json_fn=atomic_write_json,
    )


def _evolution_fallback_candidates() -> List[str]:
    """按同网关优先顺序返回未冷却的候选回退模型列表（仅用于自进化复盘，不修改全局配置）。"""
    try:
        from astra_backend.llm_manager import init_llm_config
        cfg = init_llm_config() or {}
        active = str(cfg.get("active_model_id") or "").strip()
        models = [m for m in (cfg.get("models") or []) if isinstance(m, dict)]
        active_base = ""
        for m in models:
            if str(m.get("id") or "").strip() == active:
                active_base = str(m.get("base_url") or "").strip()
                break
        same_gw, other_gw = [], []
        for m in models:
            mid = str(m.get("id") or "").strip()
            if not mid or mid == active:
                continue
            (same_gw if str(m.get("base_url") or "").strip() == active_base else other_gw).append(mid)
        seen: List[str] = []
        for mid in same_gw + other_gw:
            if mid not in seen:
                seen.append(mid)
        cooled = load_model_cooldowns()
        if cooled:
            kept: List[str] = []
            for mid in seen:
                if mid in cooled:
                    remain = int(max(0.0, cooled[mid] - time.time()))
                    log_msg(f"⏭️ 回退候选 {mid} 处于计费/鉴权冷却中（剩余约 {remain}s），本轮不尝试")
                    continue
                kept.append(mid)
            return kept
        return seen
    except Exception as exc:
        log_msg(f"复盘回退模型解析失败: {exc}")
    return []


def evolution_fallback_model() -> Optional[str]:
    """返回首个可用的复盘回退模型，候选列表由 _evolution_fallback_candidates 生成。"""
    candidates = _evolution_fallback_candidates()
    return candidates[0] if candidates else None


def evolution_fallback_models(limit: int = 2) -> List[str]:
    """回退候选列表（同网关优先，去重），最多 `limit` 个。"""
    return _evolution_fallback_candidates()[:max(1, int(limit))]


def load_signal_journal():
    """读取开仓时刻的数理快照日志，按标的分组，供平仓台账 join 真实因果证据。"""
    return _lj_load_signal_journal(data_dir=DATA_DIR, log_msg_fn=log_msg)


def _match_snapshot(journal_by_inst, inst, open_time, side=None):
    """按方向与开仓时间容差 `[open_dt - 6h, open_dt + 20min]` 匹配开仓时刻快照。"""
    return _lj_match_snapshot(
        journal_by_inst,
        inst,
        open_time,
        side,
        side_aliases=SIDE_ALIASES,
        max_stale_seconds=SNAPSHOT_MAX_STALE_SECONDS,
        max_post_fill_lag_seconds=SNAPSHOT_MAX_POST_FILL_LAG_SECONDS,
    )


def load_closed_trades(start_time_override: str | None = None):
    """加载进化窗口内归属当前交易所且属于监控池的已平仓交易并关联开仓快照。"""
    return _lj_load_closed_trades(
        start_time_override,
        data_dir=DATA_DIR,
        ledger_json_file=LEDGER_JSON_FILE,
        target_instruments=TARGET_INSTRUMENTS,
        load_signal_journal_fn=load_signal_journal,
        match_snapshot_fn=_match_snapshot,
        log_msg_fn=log_msg,
        logger=_logger,
    )


# 自进化系统提示词正文由 data/prompt_library.json 维护；代码侧仅保留空基座并由宿主追加宪章约束
EVOLUTION_SYSTEM_PROMPT = ""

def resolve_memory_update(change_status: str, proposed_memory: Any, existing_memory: List[str]) -> Tuple[str, List[str], bool]:
    """Normalize LLM memory change and preserve existing lessons when evidence is insufficient."""
    status = str(change_status or "NO_CHANGE").upper()
    if status not in {"NO_CHANGE", "ADD", "REVISE", "INVALIDATE"}:
        status = "NO_CHANGE"
    proposed = proposed_memory if isinstance(proposed_memory, list) else []
    # 心法条目同受模型 schema 漂移影响，入库前统一压平为字符串
    proposed = [s for s in (_coerce_display_str(x) for x in proposed) if s]
    preserve = status == "NO_CHANGE" or not proposed
    return status, list(existing_memory if preserve else proposed), preserve


def merge_lesson_texts(change_status: str, proposed_texts: List[str],
                       existing_lessons: List[Dict[str, Any]]) -> List[str]:
    """心法合并。

    历史：本函数原名 `merge_memory_with_constitution`，会把模型省略的"基准心法"
    （`is_baseline`）原样补回，因为它们是宪法级、大模型无权删除。用户已要求系统
    不再预设任何心法，且基准机制整体拆除，故"补回"这一半逻辑没有对象了 ——
    函数只保留仍然需要的部分：

    - **ADD 为纯追加**：现有全部条目保留 + 新增条目去重后置；
    - 其余状态（REVISE/INVALIDATE/NO_CHANGE）：采用模型给出的清单（已去重）；
    被省略的启用条目由 `_review_candidates` 落成**停用存档**，不会蒸发。

    ⚠️ 这里**不再有任何**"宿主强制补回"的行为 —— 那是基准机制的遗迹。
    """
    def _text(lesson):
        return _coerce_display_str(lesson.get("rule_text") or "")

    enabled = [lesson for lesson in (existing_lessons or []) if isinstance(lesson, dict) and lesson.get("enabled")]
    existing_texts = [t for t in (_text(lesson) for lesson in enabled) if t]

    final: List[str] = []
    for p in proposed_texts or []:
        t = _coerce_display_str(p)
        if t and t not in final:
            final.append(t)
    if change_status == "ADD":
        final = existing_texts + [t for t in final if t not in existing_texts]
    return final


def _compute_multi_dimensional_breakdown(closed_trades: List[Dict[str, Any]]) -> str:
    """计算多维战绩归因矩阵（委托 `scripts/evolution/llm_review.py`）。"""
    return _llm_breakdown(closed_trades, data_dir=DATA_DIR, logger=_logger)


def compose_evolution_prompts(
    closed_trades: List[Dict[str, Any]],
    existing_memory_md: str = "",
    timestamp_str: str = "",
) -> Tuple[str, str, str, Dict[str, int]]:
    """组装自进化 System/User 提示词（保留门面 globals 注入面）。"""
    return _llm_compose_prompts(
        closed_trades,
        existing_memory_md=existing_memory_md,
        timestamp_str=timestamp_str,
        breakdown_fn=_compute_multi_dimensional_breakdown,
        target_instruments=TARGET_INSTRUMENTS,
        version_str=__version__,
        active_profile_fn=active_profile,
        apply_module_layout_fn=apply_module_layout,
        evolution_system_prompt=EVOLUTION_SYSTEM_PROMPT,
    )


def call_llm_evolution_review(
    closed_trades: List[Dict[str, Any]],
    existing_memory_md: str = "",
    timestamp_str: str = "",
    model_override: Optional[str] = None,
    repair_hint: str = "",
) -> Dict[str, Any]:
    """执行一次复盘 LLM 调用（委托 `scripts/evolution/llm_review.py`，保留门面 patch 缝）。"""
    return _llm_call_review(
        closed_trades,
        existing_memory_md=existing_memory_md,
        timestamp_str=timestamp_str,
        model_override=model_override,
        repair_hint=repair_hint,
        data_dir=DATA_DIR,
        last_prompt_file=EVOLUTION_LAST_PROMPT_FILE,
        get_cpa_client_config_fn=get_cpa_client_config,
        compose_prompts_fn=compose_evolution_prompts,
        telemetry_cls=ModelCallTelemetry,
        log_msg_fn=log_msg,
        urllib_request=urllib.request,
        parse_review_json_fn=parse_review_json,
        logger=_logger,
    )


def filter_lessons_by_observable_cohort(
    change_status: str,
    proposed_lessons: List[str],
    existing_lessons: List[Dict[str, Any]],
    closed_trades: List[Dict[str, Any]],
    *,
    min_sample: int = MIN_LLM_LESSON_SAMPLE,
    log_fn=None,
) -> Tuple[str, List[str]]:
    """校验 LLM 新提出的规则是否命中足够多可观测归并持仓。"""
    return _cohort_filter_lessons(
        change_status,
        proposed_lessons,
        existing_lessons,
        closed_trades,
        min_sample=min_sample,
        log_fn=log_fn,
    )


def archive_and_reset_poisoned_evolution_state(
    data_dir: Optional[str] = None,
    *,
    min_sample: int = MIN_LLM_LESSON_SAMPLE,
) -> Dict[str, Any]:
    """归档并重置未达标小样本心法与 asset_multipliers.json（全中性 1.0）。"""
    return _cohort_archive_reset(
        data_dir or DATA_DIR,
        min_sample=min_sample,
        target_instruments=TARGET_INSTRUMENTS,
        atomic_write_json_fn=atomic_write_json,
    )


def derive_deterministic_insights(
    closed_trades: List[Dict[str, Any]],
    snapshot_audit: Dict[str, Any] = None,
    *,
    time_stop_hours: float = None,
) -> List[str]:
    """LLM 全链失败时基于台账可观测事实生成兜底洞察。"""
    return _cohort_derive_insights(
        closed_trades,
        snapshot_audit,
        time_stop_hours=time_stop_hours,
        clamp_fn=clamp,
        log_msg_fn=log_msg,
        logger=_logger,
    )


@single_evolution_cycle
def run_self_evolution(force: bool = False):
    if not force and env_bool("ASTRA_SELF_IMPROVEMENT_DISABLED", False):
        log_msg("⏸ 自进化已被环境变量禁用（ASTRA_SELF_IMPROVEMENT_DISABLED=1），跳过本轮自动复盘")
        return {"status": "skipped", "reason": "disabled_by_env", "message": "ASTRA_SELF_IMPROVEMENT_DISABLED=1"}
    if not force:
        try:
            from astra_backend.evolution_config import load_evolution_config
            if not load_evolution_config().get("enabled", True):
                log_msg("⏸ 自进化开关已关闭（evolution_config.enabled=False），跳过本轮自动复盘")
                return {
                    "status": "skipped",
                    "reason": "evolution_disabled",
                    "message": "自进化已关闭，跳过本次自动复盘",
                }
        except Exception as exc:
            _logger.debug("Failed to check evolution_config enabled flag: %s", exc)
    tz_bj = datetime.timezone(datetime.timedelta(hours=8))
    now_bj = datetime.datetime.now(tz_bj)
    timestamp_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    log_msg(f"🧬 启动 AstraQuant AI 大脑自进化认知复盘与实战心法提炼 (v{__version__} Crypto Focus)...")

    closed_trades = load_closed_trades()
    total_trades = len(closed_trades)
    ledger_revision = hashlib.sha256(
        json.dumps(closed_trades, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if not force and os.path.exists(REPORT_JSON_FILE):
        try:
            with open(REPORT_JSON_FILE, "r", encoding="utf-8") as f:
                previous_report = json.load(f)
            if previous_report.get("ledger_revision") == ledger_revision:
                log_msg("No new closed-trade evidence; keeping the current adaptive configuration")
                return previous_report
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.debug("Failed to read previous evolution report: %s", exc)

    # 1. Base Stats
    win_trades = [t for t in closed_trades if t["net_pnl"] > 0]
    loss_trades = [t for t in closed_trades if t["net_pnl"] <= 0]
    win_count = len(win_trades)
    win_rate = round(win_count / total_trades * 100, 1) if total_trades > 0 else 0.0
    total_win_amt = sum(t["net_pnl"] for t in win_trades)
    total_loss_amt = abs(sum(t["net_pnl"] for t in loss_trades))
    profit_factor = round(total_win_amt / total_loss_amt, 2) if total_loss_amt > 0 else (99.0 if total_win_amt > 0 else 0.0)

    from scripts import evolution_shield as memory_service
    memory_snapshot, existing_memory_md, existing_core_lessons = memory_service.read_trading_context(
        AI_MEMORY_MD_FILE, AI_MEMORY_FILE)

    # 宿主确定性数理快照可观测性审计（写进报告，结论不依赖模型自数 null）
    snapshot_audit = audit_snapshot_observability(closed_trades)
    log_msg("🔬 数理快照可观测性审计: " + render_observability_brief(snapshot_audit))

    # 2. Call LLM for Cognitive Review & Memory Overwriting
    # 复盘预算守卫：调度器对子进程有 600s 硬超时，504 内部重试可达 ~560s。
    # 主调用超过 EVOLUTION_FALLBACK_BUDGET_SECONDS 后不再回退（回退大概率被腰斩，
    # 徒耗一池模型调用；本周期照常落 NO_CHANGE + 错误透传）。
    EVOLUTION_FALLBACK_BUDGET_SECONDS = 400.0
    cycle_t0 = time.time()
    llm_review = call_llm_evolution_review(closed_trades, existing_memory_md=existing_memory_md, timestamp_str=timestamp_str)
    if not isinstance(llm_review, dict):
        llm_review = {}
    # 复盘失败恢复链：格式错误优先同模型附提示重试，仍失败则按序尝试未欠费/未冷却候选模型
    if llm_review.get("__llm_error__"):
        failure_kind = classify_evolution_llm_error(str(llm_review.get("__llm_error__")))
        if failure_kind == "parse" and (time.time() - cycle_t0) <= EVOLUTION_FALLBACK_BUDGET_SECONDS:
            log_msg("⚠️ 复盘主模型输出不是合法 JSON（格式类失败），同模型带格式修复指令重试一次")
            repaired = call_llm_evolution_review(
                closed_trades, existing_memory_md=existing_memory_md,
                timestamp_str=timestamp_str, repair_hint=EVOLUTION_JSON_REPAIR_HINT)
            if isinstance(repaired, dict) and repaired and not repaired.get("__llm_error__"):
                llm_review = repaired
                log_msg("✅ 同模型格式修复重试成功（未消耗回退位）")
    if llm_review.get("__llm_error__"):
        fallback_model = evolution_fallback_model()
        elapsed = time.time() - cycle_t0
        if fallback_model and elapsed > EVOLUTION_FALLBACK_BUDGET_SECONDS:
            log_msg(f"⏳ 复盘主模型已耗时 {elapsed:.0f}s 超预算 {EVOLUTION_FALLBACK_BUDGET_SECONDS:.0f}s，"
                    f"放弃回退避免调度器 600s 腰斩（NO_CHANGE + 错误透传）")
        elif fallback_model:
            # 首个候选取 `evolution_fallback_model()`（保持既有打桩面），其后候选按需补足。
            chain = [fallback_model]
            for candidate in evolution_fallback_models(limit=2):
                if candidate != fallback_model:
                    chain.append(candidate)
            attempts: List[str] = []
            for candidate in chain:
                log_msg(f"⚠️ 复盘主模型失败（{str(llm_review['__llm_error__'])[:120]}），回退 {candidate} 重试一次")
                fb_review = call_llm_evolution_review(
                    closed_trades, existing_memory_md=existing_memory_md,
                    timestamp_str=timestamp_str, model_override=candidate)
                if isinstance(fb_review, dict) and fb_review and not fb_review.get("__llm_error__"):
                    llm_review = fb_review
                    log_msg(f"✅ 回退模型 {candidate} 复盘完成（仅本周期；不改全局激活位）")
                    clear_model_cooldown(candidate)
                    break
                fb_error = str((fb_review or {}).get("__llm_error__") or "空回复")
                attempts.append(f"{candidate}: {fb_error[:160]}")
                if classify_evolution_llm_error(fb_error) == "billing":
                    # 冷却该候选：下一轮不再白试（窗口到期自动恢复，充了值就重新可用）。
                    until = note_model_billing_failure(candidate, fb_error)
                    if until:
                        from astra_backend.time_utils import get_business_timezone, timezone_offset_label
                        tz_biz = get_business_timezone()
                        until_dt = datetime.datetime.fromtimestamp(until, tz=tz_biz)
                        log_msg(f"⏭️ 回退候选 {candidate} 计费/鉴权不可用，跳过并进入冷却至 "
                                f"{until_dt.strftime('%H:%M:%S')} ({timezone_offset_label(until_dt)})（窗口到期自动恢复）")
                    else:
                        log_msg(f"⏭️ 回退候选 {candidate} 计费/鉴权不可用，跳过并尝试下一个候选")
                    continue
                break
            if llm_review.get("__llm_error__") and attempts:
                # 回退链诊断并入既有 `llm_error`（**不新增报告键**：报告键集被
                # tests/extraction/test_evolution_report_extraction.py 精确钉住；
                # `llm_error` 本来就是"上游失败透出"的既有通道，前端已渲染它）。
                llm_review["__llm_error__"] = (
                    f"{llm_review['__llm_error__']}｜回退尝试: " + " ; ".join(attempts))

    change_status, _, _ = resolve_memory_update(llm_review.get("change_status", "NO_CHANGE"), [], [])
    insights = llm_review.get("diagnosis_insights", [])
    actions_taken = llm_review.get("evolution_actions", [])
    if not isinstance(insights, list):
        insights = []
    if not isinstance(actions_taken, list):
        actions_taken = []
    # 兼容对象或序列化 JSON 字符串项，统一压平为展示字符串
    insights = [s for s in (_coerce_display_str(x) for x in insights) if s]
    actions_taken = [s for s in (_coerce_display_str(x) for x in actions_taken) if s]

    # LLM 全链失败且无洞察输出时使用台账兜底洞察，同时强制 change_status 为 NO_CHANGE
    if llm_review.get("__llm_error__") and not insights:
        insights = derive_deterministic_insights(closed_trades, snapshot_audit)
        change_status = "NO_CHANGE"
        log_msg(f"🧾 LLM 复盘失败，已用台账确定性认知兜底 {len(insights)} 条"
                f"（只报事实、不改记忆；原始原因见 llm_error）")
    
    asset_mults = normalize_asset_multipliers(
        TARGET_INSTRUMENTS=TARGET_INSTRUMENTS,
        clamp=clamp,
        llm_review=llm_review,
        closed_trades=closed_trades    )
    change_status, long_term_memory, preserve_existing_memory = resolve_memory_update(
        change_status, llm_review.get("ai_long_term_memory", []), existing_core_lessons
    )
    _has_obs_trades = any(
        isinstance(t, dict) and str(t.get("snapshot_observability") or "") in ("DYNAMICS_OBSERVED", "PARTIAL")
        for t in (closed_trades or [])
    )
    if not preserve_existing_memory and (_has_obs_trades or len(closed_trades or []) >= MIN_LLM_LESSON_SAMPLE):
        change_status, long_term_memory = filter_lessons_by_observable_cohort(
            change_status,
            long_term_memory,
            memory_snapshot.get("lessons") or [],
            closed_trades,
            log_fn=log_msg,
        )
        if change_status == "NO_CHANGE":
            preserve_existing_memory = True

    try:
        from scripts.risk_constants import trading_parameter as _evo_tp
    except ImportError:
        from risk_constants import trading_parameter as _evo_tp
    _min_evo_trades = int(_evo_tp("ASTRA_EVOLUTION_MIN_TRADES") or 0)
    if _min_evo_trades > 0 and total_trades < _min_evo_trades:
        change_status = "NO_CHANGE"
        preserve_existing_memory = True
        _sample_note = (
            f"【样本门槛保护】当前已平仓样本仅 {total_trades} 笔"
            f"（低于最小进化门槛 {_min_evo_trades} 笔），仅保留诊断参考，强制 NO_CHANGE 不覆盖长期心法库。"
        )
        if _sample_note not in insights:
            insights.insert(0, _sample_note)
        log_msg(f"🛡️ 自进化最小样本门槛生效: {total_trades} < {_min_evo_trades} -> 强制 NO_CHANGE")

    retired_lessons: List[str] = []
    (preserve_existing_memory, retired_lessons) = apply_memory_review(
        change_status=change_status,
        log_msg=log_msg,
        long_term_memory=long_term_memory,
        memory_service=memory_service,
        memory_snapshot=memory_snapshot,
        merge_lesson_texts=merge_lesson_texts,
        preserve_existing_memory=preserve_existing_memory,
        retired_lessons=retired_lessons,
        total_trades=total_trades    )

    # 心法健康度重算放在 apply_memory_review 之后，使本轮新增条目也能参与评分与按需归档（通过 CAS 更新）
    try:
        _health_result = memory_service.refresh_health_from_evidence(
            closed_trades=closed_trades, log_msg=log_msg)
        if _health_result.get("status") == "error":
            log_msg(f"⚠️ 心法健康度未更新：{_health_result.get('reason')}")
    except Exception as _health_exc:
        log_msg(f"心法健康度重算跳过（不影响复盘）: {_health_exc}")

    # Keep the legacy markdown mirror in lock-step with the authority so the
    # public dashboard can never freeze on a hand-edited snapshot.
    try:
        if memory_service.sync_markdown_mirror():
            log_msg("🪞 AI_TRADING_MEMORY.md 已同步至结构化心法权威库")
    except Exception as exc:
        log_msg(f"Markdown mirror sync skipped: {exc}")

    # Persist asset multipliers, but preserve existing file on LLM outage or below-threshold guard.
    _mults_file = os.path.join(DATA_DIR, "asset_multipliers.json")
    _skip_overwrite_mults = os.path.exists(_mults_file) and (
        bool(llm_review.get("__llm_error__"))
        or (_min_evo_trades > 0 and total_trades < _min_evo_trades)
    )
    if not _skip_overwrite_mults:
        try:
            mults_payload = {
                "timestamp": timestamp_str,
                "multipliers": asset_mults,
                "updated_by": "self_improvement_engine",
            }
            atomic_write_json(_mults_file, mults_payload)
        except Exception as exc:
            log_msg(f"Failed to persist asset multipliers: {exc}")
    else:
        log_msg("🛡️ LLM 降级或样本低于最小门槛，保留现有 asset_multipliers.json 不覆盖")

    # Reflect concurrent toggle/rollback even when the model returns NO_CHANGE.
    _, _, long_term_memory = memory_service.read_trading_context(AI_MEMORY_MD_FILE, AI_MEMORY_FILE)

    # 4. Save Dashboard Report
    report_payload = build_evolution_report(
        actions_taken=actions_taken,
        change_status=change_status,
        insights=insights,
        ledger_revision=ledger_revision,
        llm_review=llm_review,
        long_term_memory=long_term_memory,
        preserve_existing_memory=preserve_existing_memory,
        profit_factor=profit_factor,
        retired_lessons=retired_lessons,
        snapshot_audit=snapshot_audit,
        timestamp_str=timestamp_str,
        total_trades=total_trades,
        win_rate=win_rate    )
    try:
        from scripts.evolution.exit_quality import analyze_exit_quality
        report_payload["exit_quality"] = analyze_exit_quality(closed_trades=closed_trades)
    except Exception as _eq_rep_exc:
        log_msg(f"离场质量汇总跳过（不影响复盘）: {_eq_rep_exc}")

    # 5. 闭环回测/影子验证证据注入（仅当 DATA_DIR 下存在真实历史仓时运行，零阻断、离线测试不触发库加载）
    _wh_db_path = os.path.join(DATA_DIR, "candle_warehouse.db")
    if not os.path.isfile(_wh_db_path):
        _wh_db_path = os.path.join(DATA_DIR, "market_replay.db")
    if os.path.isfile(_wh_db_path):
        try:
            from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
            from scripts.backtest.shadow_entries import run_shadow_comparison
            wh = MarketReplayWarehouse(_wh_db_path)
            now_ms = int(time.time() * 1000)
            end_ms = now_ms
            start_ms = end_ms - 14 * 86400 * 1000
            shadow_res = run_shadow_comparison(wh, start_ts_ms=start_ms, end_ts_ms=end_ms)
            report_payload["shadow_eval"] = shadow_res
            if isinstance(shadow_res, dict) and shadow_res.get("delta_expectancy_r", 0.0) > 0.05:
                from astra_backend.evolution.proposal_gate import queue_shadow_comparison_proposal
                queue_shadow_comparison_proposal(
                    shadow_res, timestamp_str=timestamp_str,
                    queue_path=os.path.join(DATA_DIR, "evolution_proposals_queue.json"),
                )
        except Exception as _sh_exc:
            log_msg(f"影子验证评估跳过（不影响复盘）: {_sh_exc}")

    atomic_write_json(REPORT_JSON_FILE, report_payload)

    log_msg(f"🧬 自进化认知复盘完成 | 状态={change_status} | 当前保留 {len(long_term_memory)} 条启发式长期记忆")
    try:
        from qq_notifier import notify_evolution_report
        top_lesson = long_term_memory[0] if long_term_memory else "保持风控原则"
        notify_evolution_report(win_rate, total_trades, change_status, top_lesson)
    except Exception as e:
        log_msg(f"自进化通知发送失败: {e}")
    return report_payload

if __name__ == "__main__":
    if "--reset-poisoned" in sys.argv:
        res = archive_and_reset_poisoned_evolution_state()
    else:
        force_run = "--force" in sys.argv or "-f" in sys.argv
        res = run_self_evolution(force=force_run)
    _out_log.info("%s", json.dumps(res, indent=2, ensure_ascii=False))
