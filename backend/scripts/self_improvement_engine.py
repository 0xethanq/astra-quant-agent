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
    from astra_backend.config import settings as standalone_settings
except ImportError:
    standalone_settings = None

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

from astra_backend.time_utils import (
    get_business_timezone,
    get_business_timezone_name,
    parse_beijing,
    parse_instant,
    timezone_offset_label,
)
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
from scripts.evolution.review_context import (
    build_host_constitution,
    normalize_asset_multipliers,
    parse_review_json,
    summarize_closed_trades,
)
from scripts.evolution.report import build_evolution_report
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
    return os.environ.get("ASTRA_SELF_IMPROVEMENT_LOG") or LOG_FILE


def log_msg(msg: str):
    tz_bj = datetime.timezone(datetime.timedelta(hours=8))
    timestamp = datetime.datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {msg}"
    print(line)
    try:
        target = _log_file()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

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
    return os.environ.get("ASTRA_EVOLUTION_MODEL_COOLDOWN_FILE") or EVOLUTION_MODEL_COOLDOWN_FILE
#: 默认冷却 60 分钟：足够覆盖同一轮调度与相邻周期，又短于下一次 6 小时复盘。
EVOLUTION_MODEL_COOLDOWN_SECONDS = 3600.0


def _cooldown_window_seconds() -> float:
    """冷却窗口（秒）。`ASTRA_EVOLUTION_MODEL_COOLDOWN_SECONDS` 可覆盖（测试与运维用）。"""
    raw = os.environ.get("ASTRA_EVOLUTION_MODEL_COOLDOWN_SECONDS")
    if raw is None or str(raw).strip() == "":
        return EVOLUTION_MODEL_COOLDOWN_SECONDS
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return EVOLUTION_MODEL_COOLDOWN_SECONDS


def load_model_cooldowns(now: Optional[float] = None) -> Dict[str, float]:
    """读取冷却表 `{model_id: 到期时间戳}`，**顺带剔除已过期项**。

    读不到/损坏一律当"无冷却"（绝不因为一个状态文件坏掉就停掉整条回退链）。
    """
    current = time.time() if now is None else float(now)
    try:
        with open(_cooldown_file(), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    entries = raw.get("cooldowns") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    out: Dict[str, float] = {}
    for model_id, until in entries.items():
        try:
            until_f = float(until)
        except (TypeError, ValueError):
            continue
        if str(model_id).strip() and until_f > current:
            out[str(model_id)] = until_f
    return out


def model_in_cooldown(model_id: str, now: Optional[float] = None) -> bool:
    """该模型是否仍在"计费/鉴权不可用"冷却窗口内。"""
    return str(model_id or "").strip() in load_model_cooldowns(now)


def note_model_billing_failure(model_id: str, reason: str = "", now: Optional[float] = None) -> float:
    """记一次"计费/鉴权不可用"，返回冷却到期时间戳；返回 0 表示没记成。

    只在**真的**判定为 `billing` 类失败时调用（由 `classify_evolution_llm_error` 决定）。
    """
    model_id = str(model_id or "").strip()
    if not model_id:
        return 0.0
    current = time.time() if now is None else float(now)
    window = _cooldown_window_seconds()
    if window <= 0:
        return 0.0
    until = current + window
    cooldowns = load_model_cooldowns(current)
    cooldowns[model_id] = until
    try:
        atomic_write_json(_cooldown_file(), {
            "cooldowns": cooldowns,
            "updated_at": current,
            "last_reason": f"{model_id}: {str(reason or '')[:200]}",
        })
    except OSError:
        return 0.0
    return until


def clear_model_cooldown(model_id: str) -> bool:
    """解除某模型的冷却（某次调用成功、或真机探针通过时调用）。返回是否真的清掉了。"""
    model_id = str(model_id or "").strip()
    if not model_id:
        return False
    cooldowns = load_model_cooldowns()
    if model_id not in cooldowns:
        return False
    cooldowns.pop(model_id, None)
    try:
        atomic_write_json(_cooldown_file(), {
            "cooldowns": cooldowns, "updated_at": time.time(),
            "last_reason": f"{model_id}: cleared",
        })
    except OSError:
        return False
    return True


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
        # 跳过处于计费/鉴权冷却窗口内的候选模型（冷却到期后自动恢复）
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
    """回退候选列表（同网关优先，去重），最多 `limit` 个。

    `limit` 默认 2：一个欠费/无鉴权的候选不该吃掉全部回退机会。
    """
    return _evolution_fallback_candidates()[:max(1, int(limit))]


def load_signal_journal():
    """读取开仓时刻的数理快照日志，按标的分组，供平仓台账 join 真实因果证据。"""
    journal_file = os.path.join(DATA_DIR, "signal_journal.json")
    by_inst = {}
    if not os.path.exists(journal_file):
        return by_inst
    try:
        with open(journal_file, "r", encoding="utf-8") as f:
            for rec in json.load(f):
                inst = str(rec.get("name") or rec.get("inst") or "")
                if inst:
                    by_inst.setdefault(inst, []).append(rec)
    except Exception as e:
        log_msg(f"读取 signal_journal 异常: {e}")
    return by_inst


def _match_snapshot(journal_by_inst, inst, open_time, side=None):
    """按方向与开仓时间容差 `[open_dt - 6h, open_dt + 20min]` 匹配开仓时刻快照（禁止匹配远期或过期快照）。"""
    candidates = journal_by_inst.get(inst) or []
    open_dt = _parse_bj(open_time)
    if not candidates or open_dt is None:
        return None
    wanted_side = SIDE_ALIASES.get(str(side or "").strip())
    best_diff, best_rec = None, None
    for rec in candidates:
        rec_side = SIDE_ALIASES.get(str(rec.get("side") or "").strip())
        if wanted_side and rec_side and rec_side != wanted_side:
            continue
        rec_dt = _parse_bj(rec.get("entryTime"))
        if rec_dt is None:
            continue
        delta_sec = (rec_dt - open_dt).total_seconds()
        if delta_sec < -SNAPSHOT_MAX_STALE_SECONDS or delta_sec > SNAPSHOT_MAX_POST_FILL_LAG_SECONDS:
            continue
        abs_diff = abs(delta_sec)
        if best_diff is None or abs_diff < best_diff:
            best_diff, best_rec = abs_diff, rec
    return (best_rec or {}).get("snapshot")


def load_closed_trades(start_time_override: str | None = None):
    account_init_file = os.path.join(DATA_DIR, "account_initial_state.json")
    reset_time_str = "1970-01-01 00:00:00"
    evo_start_str = os.getenv("ASTRA_EVOLUTION_START_TIME", "").strip()
    if os.path.exists(account_init_file):
        try:
            with open(account_init_file, "r", encoding="utf-8") as f:
                acc_init = json.load(f)
                reset_time_str = str(acc_init.get("reset_time") or "1970-01-01 00:00:00")
                if not evo_start_str:
                    evo_start_str = str(acc_init.get("evolution_start_time") or "").strip()
        except Exception:
            pass

    # 确定自进化复盘起始时间（过滤更早的人工历史交易，杜绝远古历史单污染自进化）：
    # 显式入参 > 环境变量 ASTRA_EVOLUTION_START_TIME > account_initial_state.json evolution_start_time > reset_time > 默认 2026-09-01 00:00:00
    _reset_dt = parse_instant(reset_time_str)
    _floor_dt = parse_instant("2026-01-01 00:00:00")
    _reset_after_floor = (
        (_reset_dt > _floor_dt) if (_reset_dt is not None and _floor_dt is not None)
        else (reset_time_str > "2026-01-01 00:00:00")
    )
    effective_start = (
        start_time_override
        or evo_start_str
        or (reset_time_str if _reset_after_floor else "2026-09-01 00:00:00")
    ).strip()
    if len(effective_start) == 10:
        effective_start = f"{effective_start} 00:00:00"
    _eff_dt = parse_instant(effective_start)

    from astra_backend.editions import active_venue
    expected_venue = active_venue("okx").lower()

    journal_by_inst = load_signal_journal()
    closed_trades = []
    if os.path.exists(LEDGER_JSON_FILE):
        try:
            with open(LEDGER_JSON_FILE, "r", encoding="utf-8") as f:
                t_list = json.load(f)
                for t in t_list:
                    if t.get("status") == "holding":
                        continue

                    # 按当前版本过滤本所订单（防止跨版本历史残留数据混入复盘）
                    venue = str(t.get("venue") or t.get("exchange") or expected_venue).lower()
                    if venue != expected_venue:
                        continue
                    
                    c_time = str(t.get("close_time") or t.get("time") or "")
                    o_time = str(t.get("open_time") or "")
                    # 时间过滤器：若平仓或开仓早于自进化起始时间，则不纳入复盘
                    check_time = c_time or o_time
                    _check_dt = parse_instant(check_time)
                    if _check_dt is not None and _eff_dt is not None:
                        if _check_dt < _eff_dt:
                            continue
                    elif check_time and check_time < effective_start:
                        continue

                    inst = str(t.get("inst") or t.get("name") or "OTHER")
                    if inst not in TARGET_INSTRUMENTS:
                        continue
                    pnl = float(t.get("pnl", 0.0) or 0.0)
                    gross = float(t.get("gross_pnl", pnl) or pnl)
                    fee = abs(float(t.get("fee", 0.0) or 0.0))
                    strat = str(t.get("strategy") or "⚡ 趋势")
                    if strat == "⚡ 阻力高空":
                        strat = "⚡ 阻力抛压空"
                    reason = str(t.get("exit_reason") or t.get("remark") or "")

                    # 证据优先级：优先采用台账内嵌 entry_snapshot，其次按时间窗匹配开仓快照
                    raw_side = str(t.get("side") or t.get("direction") or "")
                    snap = (t.get("entry_snapshot")
                            or t.get("signal_snapshot")
                            or _match_snapshot(journal_by_inst, inst, t.get("open_time"), raw_side))
                    observability = classify_snapshot_observability(snap)
                    raw_hold_min = t.get("hold_minutes")
                    if raw_hold_min is None and t.get("duration_seconds") is not None:
                        try:
                            raw_hold_min = round(float(t["duration_seconds"]) / 60.0, 2)
                        except (TypeError, ValueError):
                            raw_hold_min = None
                    if raw_hold_min is None and o_time and c_time:
                        _o_dt = parse_instant(o_time)
                        _c_dt = parse_instant(c_time)
                        if _o_dt is not None and _c_dt is not None and _c_dt >= _o_dt:
                            raw_hold_min = round((_c_dt - _o_dt).total_seconds() / 60.0, 2)

                    closed_trades.append({
                        "venue": venue,
                        "inst": inst,
                        "side": raw_side,
                        "time": c_time,
                        "open_time": t.get("open_time", ""),
                        "strategy": strat,
                        "margin": t.get("margin", "--"),
                        "gross_pnl": round(gross, 2),
                        "fee": round(fee, 2),
                        "net_pnl": round(pnl, 2),
                        "exit_reason": reason,
                        "snapshot_observability": observability,
                        "entry_snapshot": prune_snapshot(snap),
                        # 离场证据与决策来源字段
                        "exit_cause": str(t.get("exit_cause") or ""),
                        "exit_reason_source": str(t.get("exit_reason_source") or ""),
                        "open_px": t.get("open_px"),
                        "close_px": t.get("close_px"),
                        "entry_px": t.get("entry_px"),
                        "initial_stop_px": t.get("initial_stop_px"),
                        "hold_minutes": raw_hold_min,
                        "exit_efficiency_pct": t.get("exit_efficiency_pct"),
                        "mfe_pct": t.get("mfe_pct"),
                        "mae_pct": t.get("mae_pct"),
                        "mfe_r": t.get("mfe_r"),
                        "mae_r": t.get("mae_r"),
                        "decision_source": str(t.get("decision_source") or ""),
                        "adopted_role": t.get("adopted_role"),
                    })
        except Exception as e:
            log_msg(f"读取交易台账异常: {e}")

    return closed_trades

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

    enabled = [l for l in (existing_lessons or []) if isinstance(l, dict) and l.get("enabled")]
    existing_texts = [t for t in (_text(l) for l in enabled) if t]

    final: List[str] = []
    for p in proposed_texts or []:
        t = _coerce_display_str(p)
        if t and t not in final:
            final.append(t)
    if change_status == "ADD":
        final = existing_texts + [t for t in final if t not in existing_texts]
    return final


def _compute_multi_dimensional_breakdown(closed_trades: List[Dict[str, Any]]) -> str:
    """计算多维战绩归因矩阵（标的、多空方向、出场形态、持仓时长与手续费磨损）。"""
    if not closed_trades:
        return "暂无平仓样本"

    sym_stats: Dict[str, Dict[str, Any]] = {}
    dir_stats = {"long": {"count": 0, "wins": 0, "pnl": 0.0}, "short": {"count": 0, "wins": 0, "pnl": 0.0}}
    exit_reasons: Dict[str, int] = {}
    gross_win = 0.0
    total_fee = 0.0

    for t in closed_trades:
        # load_closed_trades 产出的条目以 inst 为主标字段，回退兼容 symbol/instId
        sym = str(t.get("inst") or t.get("symbol") or t.get("instId") or "UNKNOWN")
        side = str(t.get("side") or "").lower()
        d_key = "short" if ("short" in side or "空" in side) else "long"
        pnl = float(t.get("net_pnl") or 0.0)
        fee = float(t.get("fee") or 0.0)
        total_fee += fee
        if pnl > 0:
            gross_win += pnl

        if sym not in sym_stats:
            sym_stats[sym] = {"count": 0, "wins": 0, "pnl": 0.0}
        sym_stats[sym]["count"] += 1
        sym_stats[sym]["pnl"] += pnl
        if pnl > 0:
            sym_stats[sym]["wins"] += 1

        dir_stats[d_key]["count"] += 1
        dir_stats[d_key]["pnl"] += pnl
        if pnl > 0:
            dir_stats[d_key]["wins"] += 1

        reason = str(t.get("exit_reason") or t.get("reason") or "常规平仓")
        r_type = "止盈达成" if any(k in reason for k in ("止盈", "TP", "tp", "take_profit")) else (
            "止损触发" if any(k in reason for k in ("止损", "SL", "sl", "stop_loss")) else (
                "移动棘轮锁利" if any(k in reason for k in ("棘轮", "保本", "ratchet")) else "其他/主动结清"
            )
        )
        exit_reasons[r_type] = exit_reasons.get(r_type, 0) + 1

    lines = ["【多维量化战绩透视矩阵】:"]
    lines.append("- 标的胜负与净盈亏分布:")
    for sym, st in sorted(sym_stats.items(), key=lambda x: x[1]["pnl"], reverse=True):
        cnt = st["count"]
        w = st["wins"]
        wr = round(w / cnt * 100, 1) if cnt > 0 else 0.0
        lines.append(f"  • {sym}: {cnt}笔 (胜{w}/负{cnt-w} | 胜率 {wr}% | 净利 {st['pnl']:+.2f} USDT)")

    l_cnt, s_cnt = dir_stats["long"]["count"], dir_stats["short"]["count"]
    l_wr = round(dir_stats["long"]["wins"] / l_cnt * 100, 1) if l_cnt > 0 else 0.0
    s_wr = round(dir_stats["short"]["wins"] / s_cnt * 100, 1) if s_cnt > 0 else 0.0
    lines.append(f"- 多空方向偏向: 多头 {l_cnt}笔 (胜率 {l_wr}% | 净利 {dir_stats['long']['pnl']:+.2f} U) | 空头 {s_cnt}笔 (胜率 {s_wr}% | 净利 {dir_stats['short']['pnl']:+.2f} U)")

    r_parts = [f"{k}: {v}笔" for k, v in sorted(exit_reasons.items(), key=lambda x: x[1], reverse=True)]
    lines.append(f"- 出场形态分布: {', '.join(r_parts)}")

    fee_pct = round(total_fee / gross_win * 100, 1) if gross_win > 0 else 0.0
    lines.append(f"- 交易摩擦成本: 累计手续费 {total_fee:.2f} U (占毛利 {fee_pct}%)")

    try:
        mults_path = os.path.join(DATA_DIR, "asset_multipliers.json")
        if os.path.exists(mults_path):
            with open(mults_path, "r", encoding="utf-8") as f:
                cur_m = json.load(f).get("multipliers", {})
                if cur_m:
                    m_str = ", ".join(f"{k}: {v:.2f}x" for k, v in cur_m.items())
                    lines.append(f"- 当前标的自适应权重: {m_str}")
    except Exception:
        pass

    return "\n".join(lines)


def compose_evolution_prompts(closed_trades: List[Dict[str, Any]], existing_memory_md: str = "", timestamp_str: str = "") -> Tuple[str, str, str, Dict[str, int]]:
    """组装自进化 System/User 提示词，并前置注入宿主确定性数理快照可观测性审计与多维战绩矩阵。

    返回 (system, user, now_bj_str, snapshot_audit)。审计由宿主统计而非模型自数
    null，从结构上杜绝「表面有快照、实际全空值」诱发的倒推伪造。
    """
    _tz = get_business_timezone()
    _tz_name = get_business_timezone_name()
    _now_dt = datetime.datetime.now(_tz)
    _tz_lbl = f"UTC{timezone_offset_label(_now_dt, _tz_name)}"
    now_bj_str = timestamp_str or _now_dt.strftime(f"%Y-%m-%d %H:%M:%S ({_tz_lbl})")

    (total, wins, losses, win_rate, total_net, total_fees, snapshot_audit, observability_brief) = summarize_closed_trades(
        audit_snapshot_observability=audit_snapshot_observability,
        closed_trades=closed_trades,
        render_observability_brief=render_observability_brief    )

    from astra_backend.editions import active_venue
    default_venue_label = active_venue("okx").upper()
    v_counts: Dict[str, int] = {}
    for t in closed_trades:
        v = str(t.get("venue") or default_venue_label).upper()
        v_counts[v] = v_counts.get(v, 0) + 1
    v_summary = ", ".join(f"{v}: {c}笔" for v, c in sorted(v_counts.items())) if v_counts else "无"

    memory_context = f"""======================= 【当前系统已有的历史长期记忆库】 =======================
{existing_memory_md.strip()}
""" if existing_memory_md.strip() else "当前长期记忆库为空 (系统初始冷启动状态)"

    breakdown_text = _compute_multi_dimensional_breakdown(closed_trades)
    exit_quality_brief = ""
    try:
        from scripts.evolution.exit_quality import analyze_exit_quality, render_exit_quality_brief
        _eq_analysis = analyze_exit_quality(closed_trades=closed_trades)
        if isinstance(_eq_analysis, dict) and int(_eq_analysis.get("evidence_rows") or 0) > 0:
            exit_quality_brief = render_exit_quality_brief(_eq_analysis)
    except Exception:
        exit_quality_brief = ""

    prompt = f"""======================= 【当前认知复盘基准时间】 =======================
【复盘基准时间】: {now_bj_str}

{memory_context}

======================= 【AstraQuant 加密量化实盘战绩与历史交易台账】 =======================
【统计汇总】:
- 总平仓笔数: {total} 笔 (胜 {len(wins)} / 负 {len(losses)} | 胜率: {win_rate}%)
- 跨交易所分布: {v_summary}
- 累计净盈亏: {total_net:+.2f} USDT | 累计手续费消耗: {total_fees:.2f} USDT
- 当前聚焦标的池: {TARGET_INSTRUMENTS}

{breakdown_text}
{("\n【离场质量与盈利回吐分析】:\n" + exit_quality_brief + "\n") if exit_quality_brief else ""}

【逐笔历史交易明细 (按时间排序)】:
{json.dumps(closed_trades, indent=2, ensure_ascii=False)}

【复盘与长期记忆进化任务】:
请严格基于可观测台账证据与透视矩阵复盘。以宿主注入的「数理快照可观测性审计」为准：对 PRICE_ONLY / NONE 的交易不得输出任何数理因果，只能标注“数理快照不可观测”。证据不足时使用 NO_CHANGE，不得强行生成新规律。输出标准 JSON：
{{
  "change_status": "NO_CHANGE" | "ADD" | "REVISE" | "INVALIDATE",
  "diagnosis_insights": [
    "0~4 条有台账字段支持的诊断；每条以【战绩归因】/【风控审查】/【时段特征】等标签开头；区分已验证事实与待验证假设"
  ],
  "evolution_actions": [
    "0~4 条可执行改进；每条以【参数校准】/【执行优化】开头；证据不足时只提出数据采集或观察建议"
  ],
  "asset_multipliers": {{
    "BTC": 1.0,
    "ETH": 1.0
  }},
  "ai_long_term_memory": [
    "生效后的完整心法清单：系统无预设基准心法，仅保留有台账证据支撑的规则；新增条目须有多个独立样本支持；严禁生成与现有心法同名或矛盾的冲突规则；严禁硬编码具体绝对金额（必须以 R、ATR 或风险预算比例表达）；不得覆盖任何硬风控"
  ],
  "memory_overwrites_reason": "说明证据支持何种变更；NO_CHANGE 时明确为何不覆盖旧记忆"
}}
"""

    profile = active_profile()
    runtime_context = {
        "decision_timestamp": now_bj_str, "timestamp": now_bj_str,
        "timestamp_beijing": now_bj_str,
        "trading_memory": existing_memory_md.strip(),
        "existing_memory_markdown": existing_memory_md.strip() or "当前长期记忆库为空 (系统初始冷启动状态)",
        "total": total, "wins": len(wins), "losses": len(losses), "win_rate": win_rate,
        "total_net": f"{total_net:+.2f}", "total_fees": f"{total_fees:.2f}",
        "target_instruments": ", ".join(TARGET_INSTRUMENTS),
        "closed_trades_json": json.dumps(closed_trades, indent=2, ensure_ascii=False),
        "active_instruments": ",".join(TARGET_INSTRUMENTS),
        "snapshot_observability_summary": observability_brief,
        "dynamics_observable_trades": snapshot_audit["math_observable"],
        "unobservable_trades": snapshot_audit["PRICE_ONLY"] + snapshot_audit["NONE"],
        "profile_name": profile.get("name", ""), "timezone": _tz_name,
        "strategy_version": os.getenv("ASTRA_VERSION", f"v{__version__}"),
    }
    effective_evolution_system = apply_module_layout(EVOLUTION_SYSTEM_PROMPT, profile, "evolution_system", f"{profile.get('name', '稳健')}自进化系统提示词模板", context=runtime_context)
    effective_evolution_user = apply_module_layout(prompt, profile, "evolution_user", f"{profile.get('name', '稳健')}自进化用户提示词模板", context=runtime_context)
    # 在风格模板后强制追加宿主宪章硬约束
    host_constitution = build_host_constitution(
        observability_brief=observability_brief    )
    effective_evolution_system = effective_evolution_system.rstrip() + host_constitution
    effective_evolution_user = effective_evolution_user.rstrip() + host_constitution
    return effective_evolution_system, effective_evolution_user, now_bj_str, snapshot_audit


def call_llm_evolution_review(closed_trades: List[Dict[str, Any]], existing_memory_md: str = "", timestamp_str: str = "",
                              model_override: Optional[str] = None,
                              repair_hint: str = "") -> Dict[str, Any]:
    """执行一次复盘 LLM 调用（`repair_hint` 非空时附加至 user 消息以用于格式修复重试）。"""
    base_url, api_key = get_cpa_client_config()
    if not api_key:
        log_msg("[AI Evolution] Error: CPA API Key not found, using fallback heuristics.")
        return {}

    effective_evolution_system, effective_evolution_user, now_bj_str, _audit = compose_evolution_prompts(
        closed_trades, existing_memory_md=existing_memory_md, timestamp_str=timestamp_str)
    # 实发内容 = 基础 user 消息（+ 修复指令）。提示词快照与遥测都按**实发**记录，
    # 否则白盒快照会与真发出去的东西不一致。
    request_user_prompt = str(effective_evolution_user)
    if repair_hint:
        request_user_prompt = f"{request_user_prompt}\n\n{repair_hint}"
    try:
        snapshot = f"【SYSTEM PROMPT】:\n{effective_evolution_system.strip()}\n\n{'='*70}\n【USER PROMPT ({now_bj_str})】：\n{request_user_prompt.strip()}"
        fd, temp_path = tempfile.mkstemp(prefix=".evolution-prompt-", suffix=".tmp", dir=DATA_DIR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(snapshot)
        os.replace(temp_path, EVOLUTION_LAST_PROMPT_FILE)
    except OSError:
        pass

    model_name = os.environ.get("LLM_MODEL") or ""
    effort = os.environ.get("LLM_REASONING_EFFORT") or "high"
    api_format = "openai_chat"
    thinking_timeout = max(90.0, float(os.environ.get("LLM_THINKING_TIMEOUT", os.environ.get("LLM_TIMEOUT_SECONDS", 120.0))))
    execute_llm_request = None

    try:
        from astra_backend.evolution_config import load_evolution_config, resolve_evolution_llm_runtime
        from astra_backend.llm_manager import execute_llm_request as _exec
        evo_cfg = load_evolution_config()
        evo_runtime = resolve_evolution_llm_runtime(evo_cfg)
        if evo_runtime:
            model_name = evo_runtime.get("model") or model_name
            base_url = evo_runtime.get("base_url") or base_url
            api_key = evo_runtime.get("api_key") or api_key
            api_format = evo_runtime.get("api_format") or "openai_chat"
            effort = os.environ.get("LLM_REASONING_EFFORT") or evo_runtime.get("reasoning_effort") or effort
            thinking_timeout = float(evo_runtime.get("thinking_timeout") or thinking_timeout)
        execute_llm_request = _exec
    except Exception:
        execute_llm_request = None

    if model_override:
        # 复盘专属回退/指定模型
        model_name = str(model_override)
        if execute_llm_request is not None:
            try:
                from astra_backend.llm_manager import resolve_model_runtime
                resolved_override = resolve_model_runtime(model_name)
                if resolved_override and resolved_override.get("model"):
                    base_url = resolved_override.get("base_url") or base_url
                    api_key = resolved_override.get("api_key") or api_key
                    api_format = resolved_override.get("api_format") or api_format
            except Exception:
                pass

    telemetry = ModelCallTelemetry(
        "self_improvement", model_name, str(effort), effective_evolution_system, request_user_prompt
    )
    try:
        t0 = time.time()
        log_msg(f"🚀 正在调用自进化专属引擎 {model_name} ({api_format} / 思考上限 {thinking_timeout:.0f}s / 推理强度 {effort}) 进行多维实战复盘与策略进化...")
        raw_res = None
        content = ""
        if execute_llm_request:
            content, _, usage_dict, _ = execute_llm_request(
                messages=[
                    {"role": "system", "content": effective_evolution_system},
                    {"role": "user", "content": request_user_prompt}
                ],
                model=model_name,
                base_url=base_url,
                api_key=api_key,
                api_format=api_format,
                reasoning_effort=effort,
                temperature=0.2,
                response_format={"type": "json_object"},
                timeout=thinking_timeout,
            )
            raw_res = {"usage": usage_dict} if isinstance(usage_dict, dict) else {}
        else:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": effective_evolution_system},
                    {"role": "user", "content": request_user_prompt}
                ],
                "temperature": 0.2,
                "response_format": {"type": "json_object"}
            }
            if effort not in ("none", "auto"):
                payload["reasoning_effort"] = effort
            req = urllib.request.Request(
                f"{base_url}/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=thinking_timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                content = res["choices"][0]["message"]["content"].strip()
                raw_res = res

        content = (content or "").strip()
        content, review_json = parse_review_json(content=content)
        telemetry.finish("success", raw_res, output_chars=len(content))
        log_msg(f"✅ AI 大脑认知复盘完成 (耗时 {round(time.time() - t0, 2)}s)")
        return review_json
    except Exception as e:
        telemetry.finish("failed", error=e)
        log_msg(f"Error in LLM evolution review: {e}")
        # Surface the upstream failure in the dashboard report instead of silently
        # degrading to an unexplained NO_CHANGE (which looks like a stale cache).
        return {"__llm_error__": f"{type(e).__name__}: {e}"}


_TEXTISH_KEYS = (
    "observation", "detail", "text", "action", "content", "analysis",
    "finding", "summary", "description", "reason", "evidence",
)


def _coerce_display_str(item) -> str:
    """把复盘数组项归一为展示字符串。

    - 字符串原样；若内容是自序列化的 JSON（模型常见漂移）则解包递归处理；
    - 对象：优先【dimension/title/category】+ 已知正文字段；action_type 类对象
      用其作标题；无已知键时按 key:value 拼接，绝不落回 str(dict)。
    """
    if isinstance(item, str):
        s = item.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
            except Exception:
                return s
            if isinstance(parsed, (dict, list)):
                return _coerce_display_str(parsed)
        return s
    if isinstance(item, dict):
        title = str(item.get("dimension") or item.get("title") or item.get("category")
                    or item.get("action_type") or "").strip()
        body = ""
        for k in _TEXTISH_KEYS:
            v = item.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                body = str(v).strip()
                break
        if not body:
            parts = [f"{k}:{v}" for k, v in item.items()
                     if not isinstance(v, (dict, list)) and str(v).strip() and k != "dimension"]
            body = "；".join(parts)
        if title and body and not body.startswith(f"【{title}】"):
            return f"【{title}】{body}"
        return body or title
    if isinstance(item, list):
        return "；".join(filter(None, (_coerce_display_str(x) for x in item)))
    return str(item).strip() if item is not None else ""


def _time_stop_hours_default() -> float:
    """时间止损阈值（小时）：与执行层同源，取不到时回落 8.0（`risk_constants` 现状）。"""
    try:
        from risk_constants import TIME_STOP_HOURS
        return float(TIME_STOP_HOURS)
    except Exception:
        try:
            from scripts.risk_constants import TIME_STOP_HOURS
            return float(TIME_STOP_HOURS)
        except Exception:
            return 8.0


#: 低于这个样本量时，只报"样本不足"，不产出结构性结论（防小样本幻觉）。
DETERMINISTIC_MIN_SAMPLE = 10
#: 新增 LLM 自进化心法至少需命中的可观测完整持仓样本数（严禁全账本 total_trades 代替）
MIN_LLM_LESSON_SAMPLE = 8
#: 兜底认知每条前缀：一眼可辨"这条不是模型说的"。
_DETERMINISTIC_PREFIX = "[本地台账推导]"


def filter_lessons_by_observable_cohort(
    change_status: str,
    proposed_lessons: List[str],
    existing_lessons: List[Dict[str, Any]],
    closed_trades: List[Dict[str, Any]],
    *,
    min_sample: int = MIN_LLM_LESSON_SAMPLE,
    log_fn=None,
) -> Tuple[str, List[str]]:
    """校验 LLM 新提出的规则是否命中足够多可观测 (`DYNAMICS_OBSERVED`/`PARTIAL`) 的归并持仓。"""
    status = str(change_status or "NO_CHANGE").upper()
    if status == "NO_CHANGE" or not proposed_lessons:
        return status, list(proposed_lessons or [])

    from scripts.evolution.lesson_health import extract_cohort, select_cohort

    existing_texts = {
        str(item.get("rule_text") or "").strip()
        for item in (existing_lessons or [])
        if isinstance(item, dict) and item.get("enabled")
    }
    observable = [
        t for t in (closed_trades or [])
        if isinstance(t, dict) and str(t.get("snapshot_observability") or "") in ("DYNAMICS_OBSERVED", "PARTIAL")
    ]
    avail_insts = {str(t.get("inst") or "") for t in observable if t.get("inst")}

    kept: List[str] = []
    dropped: List[str] = []
    for text in proposed_lessons:
        clean = str(text or "").strip()
        if not clean:
            continue
        if clean in existing_texts:
            kept.append(clean)
            continue
        cohort = extract_cohort(clean, available_insts=avail_insts)
        matched = select_cohort(observable, cohort)
        merged_keys = {
            (
                str(r.get("inst") or ""),
                str(r.get("position_id") or r.get("trace_id") or r.get("open_time") or r.get("time") or idx),
                str(r.get("side") or "").strip().lower(),
            )
            for idx, r in enumerate(matched)
        }
        if len(merged_keys) < max(1, int(min_sample)):
            dropped.append(clean)
            if log_fn:
                log_fn(
                    f"🛡️ 拒绝小样本自进化规则（命中可观测归并持仓 {len(merged_keys)} < {min_sample}）: {clean[:60]}"
                )
        else:
            kept.append(clean)

    if dropped and status == "REVISE":
        for item in existing_lessons or []:
            if not isinstance(item, dict) or not item.get("enabled"):
                continue
            orig = str(item.get("rule_text") or "").strip()
            try:
                hp = float(item.get("health_score") or 0.0)
            except (TypeError, ValueError):
                hp = 0.0
            if orig and hp >= 70.0 and orig not in kept:
                kept.append(orig)
                if log_fn:
                    log_fn(
                        f"🛡️ REVISE 修订规则未过小样本门槛，保留既有高健康度心法(score={hp:.1f}): {orig[:60]}"
                    )

    if dropped and status == "ADD" and not [t for t in kept if t not in existing_texts]:
        return "NO_CHANGE", list(t for t in existing_texts)
    if dropped and not kept and existing_texts:
        return "NO_CHANGE", list(existing_texts)
    return status, kept


def archive_and_reset_poisoned_evolution_state(
    data_dir: Optional[str] = None,
    *,
    min_sample: int = MIN_LLM_LESSON_SAMPLE,
) -> Dict[str, Any]:
    """归档并重置未达标小样本心法与 asset_multipliers.json（全中性 1.0）。"""
    target_dir = Path(data_dir or DATA_DIR)
    archive_dir = target_dir / ".archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
    report: Dict[str, Any] = {"archived_files": [], "removed_lessons": 0, "multipliers_reset": False}

    mult_path = target_dir / "asset_multipliers.json"
    if mult_path.is_file():
        bak = archive_dir / f"asset_multipliers.{ts_tag}.json"
        bak.write_bytes(mult_path.read_bytes())
        report["archived_files"].append(str(bak))
    neutral = {asset: 1.0 for asset in TARGET_INSTRUMENTS}
    atomic_write_json(
        str(mult_path),
        {
            "timestamp": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "multipliers": neutral,
            "updated_by": "anti_poisoning_reset",
        },
    )
    report["multipliers_reset"] = True

    from scripts import evolution_shield as memory_service
    orig_struct = memory_service.STRUCTURED_MEMORY_FILE
    orig_md = memory_service.AI_MEMORY_MD_FILE
    try:
        memory_service.STRUCTURED_MEMORY_FILE = target_dir / "structured_trading_memory.json"
        memory_service.AI_MEMORY_MD_FILE = target_dir / "AI_TRADING_MEMORY.md"
        if memory_service.STRUCTURED_MEMORY_FILE.is_file():
            bak_m = archive_dir / f"structured_trading_memory.{ts_tag}.json"
            bak_m.write_bytes(memory_service.STRUCTURED_MEMORY_FILE.read_bytes())
            report["archived_files"].append(str(bak_m))
            snap = memory_service.read_memory_snapshot()
            kept_lessons = [
                item for item in snap.get("lessons", [])
                if int(item.get("sample_size") or 0) >= int(min_sample)
            ]
            report["removed_lessons"] = len(snap.get("lessons", [])) - len(kept_lessons)
            if report["removed_lessons"] > 0:
                memory_service.save_structured_memory(kept_lessons, expected_version=snap["version"])
        if memory_service.AI_MEMORY_MD_FILE.is_file():
            bak_md = archive_dir / f"AI_TRADING_MEMORY.{ts_tag}.md"
            bak_md.write_bytes(memory_service.AI_MEMORY_MD_FILE.read_bytes())
            report["archived_files"].append(str(bak_md))
        memory_service.sync_markdown_mirror()
    finally:
        memory_service.STRUCTURED_MEMORY_FILE = orig_struct
        memory_service.AI_MEMORY_MD_FILE = orig_md
    return report


def derive_deterministic_insights(closed_trades: List[Dict[str, Any]],
                                  snapshot_audit: Dict[str, Any] = None,
                                  *, time_stop_hours: float = None) -> List[str]:
    """LLM 全链失败时基于台账可观测事实生成兜底洞察（仅做客观统计，恒不修改长期记忆）。"""
    trades = [t for t in (closed_trades or []) if isinstance(t, dict)]
    if not trades:
        return [f"{_DETERMINISTIC_PREFIX} 账本内没有可观测的已平仓交易，无法形成认知。"]

    threshold = float(time_stop_hours if time_stop_hours is not None else _time_stop_hours_default())
    net_pnls = [_clamp(t.get("net_pnl"), -1e12, 1e12, 0.0) for t in trades]
    fees = [_clamp(t.get("fee"), -1e12, 1e12, 0.0) for t in trades]
    wins = [p for p in net_pnls if p > 0]
    losses = [p for p in net_pnls if p <= 0]
    total = len(trades)
    win_rate = round(len(wins) / total * 100, 1)
    net_total = sum(net_pnls)
    fee_total = sum(fees)
    insights: List[str] = []

    if total < DETERMINISTIC_MIN_SAMPLE:
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 样本仅 {total} 笔（< {DETERMINISTIC_MIN_SAMPLE} 笔），"
            f"证据不足，本轮不形成结构性结论；胜率 {win_rate}%、净利 {net_total:+.2f} USDT。")
        return insights

    insights.append(
        f"{_DETERMINISTIC_PREFIX} 样本 {total} 笔：胜率 {win_rate}%、净利 {net_total:+.2f} USDT、"
        f"手续费 {fee_total:.2f} USDT。")

    if wins and losses:
        avg_win = sum(wins) / len(wins)
        avg_loss = abs(sum(losses) / len(losses))
        if avg_win > 0 and avg_loss > avg_win:
            insights.append(
                f"{_DETERMINISTIC_PREFIX} **赢小输大**：均盈 {avg_win:.2f} vs 均亏 -{avg_loss:.2f}"
                f"（单笔亏损是单笔盈利的 {avg_loss / avg_win:.2f} 倍）——"
                f"胜率再高也撑不住这个结构。")
        else:
            insights.append(
                f"{_DETERMINISTIC_PREFIX} 均盈 {avg_win:.2f} / 均亏 -{avg_loss:.2f}"
                f"（盈亏幅度比 {avg_win / avg_loss:.2f}）。")

    # 离场原因分布：只做归类计数，不推断原因。
    stop_like = sum(1 for t in trades
                    if any(k in str(t.get("exit_reason") or "") for k in ("止损", "保本")))
    tp_like = sum(1 for t in trades if "止盈" in str(t.get("exit_reason") or ""))
    if stop_like or tp_like:
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 离场结构：止损/保本类 {stop_like} 笔（{stop_like / total * 100:.0f}%）、"
            f"止盈类 {tp_like} 笔（{tp_like / total * 100:.0f}%）。")

    # 快节奏履约：持仓时长 vs 时间止损阈值。
    durations: List[float] = []
    from astra_backend.time_utils import parse_instant as _parse_instant
    for t in trades:
        try:
            opened = _parse_instant(t.get("open_time"))
            closed = _parse_instant(t.get("time"))
            if opened is None or closed is None:
                continue
            hours = (closed - opened).total_seconds() / 3600.0
            if hours >= 0:
                durations.append(hours)
        except (TypeError, ValueError):
            continue
    if durations:
        durations.sort()
        median = durations[len(durations) // 2]
        over = sum(1 for h in durations if h > threshold)
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 持仓时长：中位 {median:.1f}h、最长 {durations[-1]:.1f}h；"
            f"超过 {threshold:.0f}h 时间止损阈值的 {over} 笔（{over / len(durations) * 100:.0f}%）。")

    # 单标的期望：只报最差与最好各一个。
    by_inst: Dict[str, List[float]] = {}
    for t, pnl in zip(trades, net_pnls):
        inst = str(t.get("inst") or "?").strip() or "?"
        by_inst.setdefault(inst, []).append(pnl)
    ranked = sorted(by_inst.items(), key=lambda kv: sum(kv[1]))
    if len(ranked) >= 2:
        worst_inst, worst_pnls = ranked[0]
        best_inst, best_pnls = ranked[-1]
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 单标的期望：最差 {worst_inst} {len(worst_pnls)} 笔 "
            f"{sum(worst_pnls):+.2f} USDT；最好 {best_inst} {len(best_pnls)} 笔 "
            f"{sum(best_pnls):+.2f} USDT。")

    if isinstance(snapshot_audit, dict) and snapshot_audit.get("total"):
        observable = int(snapshot_audit.get("DYNAMICS_OBSERVED") or 0)
        insights.append(
            f"{_DETERMINISTIC_PREFIX} 数理快照可观测性：{observable}/{snapshot_audit.get('total')} "
            f"笔含完整动力学字段（不可观测的样本不得用于因果归因）。")

    # 将基于平仓证据的离场质量指标纳入确定性洞察
    try:
        from scripts.evolution.exit_quality import (analyze_exit_quality,
                                                    render_exit_quality_brief)
        _exit_quality = analyze_exit_quality(closed_trades=trades)
        insights.append(f"{_DETERMINISTIC_PREFIX} " +
                        render_exit_quality_brief(_exit_quality).replace("\n", " "))
    except Exception as _eq_exc:
        log_msg(f"离场质量分析跳过（不影响复盘）: {_eq_exc}")

    return insights


@single_evolution_cycle
def run_self_evolution(force: bool = False):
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
        except Exception:
            pass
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
        except Exception:
            pass

    # 1. Base Stats
    win_trades = [t for t in closed_trades if t["net_pnl"] > 0]
    loss_trades = [t for t in closed_trades if t["net_pnl"] <= 0]
    win_count = len(win_trades)
    win_rate = round(win_count / total_trades * 100, 1) if total_trades > 0 else 0.0
    total_win_amt = sum(t["net_pnl"] for t in win_trades)
    total_loss_amt = abs(sum(t["net_pnl"] for t in loss_trades))
    total_fees_amt = sum(t["fee"] for t in closed_trades)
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

    # Persist asset multipliers to data/asset_multipliers.json so brain trader can consume
    try:
        mults_payload = {
            "timestamp": timestamp_str,
            "multipliers": asset_mults,
            "updated_by": "self_improvement_engine",
        }
        atomic_write_json(os.path.join(DATA_DIR, "asset_multipliers.json"), mults_payload)
    except Exception as exc:
        log_msg(f"Failed to persist asset multipliers: {exc}")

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
                cand_q = os.path.join(DATA_DIR, "evolution_proposals_queue.json")
                atomic_write_json(cand_q, {
                    "generated_at": timestamp_str,
                    "source": "shadow_comparison",
                    "recommendation": shadow_res,
                })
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
    print(json.dumps(res, indent=2, ensure_ascii=False))
