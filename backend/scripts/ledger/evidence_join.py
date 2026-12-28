"""平仓行与平仓证据的容差匹配关联（`scripts/ledger/` 组件）。

将交易进程在平仓瞬间通过 `scripts/trader/close_evidence.py` 写入旁车的开仓因子快照、
MFE/MAE 与机制级离场原因，按标的、方向与开仓时间容差回填至交易所平仓历史行。
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple
import logging
_logger = logging.getLogger(__name__)

#: 证据的 `entryTime`（追踪器建档时刻）可能比交易所开仓时刻（`cTime`）晚最多一个
#: 巡检周期（15min，留 20min 余量）；反向允许 6h —— 与
#: `scripts/evolution/observability` 同族的因果窗口口径一致（禁止用未来/过期证据）。
EVIDENCE_MAX_LATE_SECONDS = 1200
EVIDENCE_MAX_EARLY_SECONDS = 6 * 3600

#: 批次级入场证据键：同一笔开仓批次的分批止盈腿与最终平仓腿可共享。
ENTRY_EVIDENCE_FIELDS = (
    "entry_snapshot",
    "entry_px", "initial_stop_px", "r_denominator",
    "policy_version", "policy_hash", "strategy_tag", "strategy_version",
    "decision_source", "adopted_role",
    "thesis_card", "playbook", "setup_type", "market_regime", "entry_score", "dual_engine_setup",
    "position_uid", "open_cycle_id",
)

#: 终平级离场证据键：仅挂给该批次最后一笔终平腿（避免分批腿错贴终平归因/MFE）。
TERMINAL_EVIDENCE_FIELDS = (
    "mfe_pct", "mae_pct", "mfe_r", "mae_r",
    "high_water_mark", "low_water_mark",
    "scale_out_phase", "exit_slippage_bps", "profit_guard",
    "evidence_closed_at",
)

#: 需要从证据搬进平仓行的键。**全部是台账交易所路径从不产出的键**，
#: 故写入不会覆盖任何既有事实字段。
EVIDENCE_FIELDS = ENTRY_EVIDENCE_FIELDS + TERMINAL_EVIDENCE_FIELDS

_SUPPORTED_VENUES = frozenset({"okx", "gate", "binance", ""})

#: 方向别名（台账侧是 `多`/`空`，证据侧是 `long`/`short`）。
_SIDE_ALIASES = {"多": "long", "空": "short", "long": "long", "short": "short",
                 "buy": "long", "sell": "short"}

#: 离场原因的"事实 vs 猜测"标记。
SOURCE_MECHANISM = "mechanism"
SOURCE_INFERRED = "inferred"


def normalize_inst(value) -> str:
    """标的基名（统一剥离 `-USDT-SWAP` / `_USDT` / `USDT` 后缀），两侧 join 用它对齐。"""
    s = str(value or "").strip()
    if not s:
        return ""
    if s.endswith("-USDT-SWAP"):
        return s[:-len("-USDT-SWAP")]
    if s.endswith("_USDT"):
        return s[:-len("_USDT")]
    if "-" in s:
        return s.split("-", 1)[0]
    if "_" in s:
        return s.split("_", 1)[0]
    if s.endswith("USDT") and len(s) > 4:
        return s[:-4]
    return s


def normalize_side(value) -> str:
    """方向归一为 `long` / `short`；认不出返回空串。"""
    return _SIDE_ALIASES.get(str(value or "").strip().lower(), "")


def _parse_bj(text) -> Optional[datetime.datetime]:
    """解析台账/追踪器时间：兼容历史北京墙上文本与新的带 offset ISO-8601。"""
    raw = str(text or "").strip()
    if not raw or raw.startswith("--"):
        return None
    from astra_backend.time_utils import parse_beijing
    dt = parse_beijing(raw)
    return dt.replace(tzinfo=None) if dt else None


def _format_duration_bj(open_dt: datetime.datetime, close_dt: datetime.datetime) -> str:
    secs = int((close_dt - open_dt).total_seconds())
    if secs < 0:
        return "--"
    if 0 < secs < 60:
        return f"{secs}秒"
    mins = secs // 60
    return f"{mins}分钟" if mins < 60 else f"{mins // 60}时{mins % 60}分"


def _row_is_scale_out_leg(row: Dict[str, Any]) -> bool:
    if row.get("is_scale_out_leg") is True:
        return True
    reason = str(row.get("exit_reason") or "")
    return "首批分批止盈" in reason or "分批平仓" in reason


def _match_evidence(row: Dict[str, Any], pool: List[Dict[str, Any]],
                    used_terminal: set, *, is_scale_out: bool = False) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """在同一标的＋同一方向的候选里，取开仓时刻**最近**且落在窗口内的一条。

    分批止盈腿（`is_scale_out=True`）允许共享同一开仓批次的入场证据而不消耗终平配额；
    终平腿（`is_scale_out=False`）每个证据条目仅消费一次终平离场原因。
    """
    row_inst = normalize_inst(row.get("inst"))
    row_side = normalize_side(row.get("side"))
    row_open_dt = _parse_bj(row.get("open_time"))
    row_close_dt = _parse_bj(row.get("close_time"))
    row_open_estimated = bool(row.get("open_time_estimated")) or (
        row_open_dt is not None and row_close_dt is not None and row_open_dt == row_close_dt
    )
    row_venue = str(row.get("venue") or "").strip().lower()
    if not row_inst or (not row_open_dt and not row_close_dt):
        return None, None
    best_delta, best_idx = None, None
    for idx, item in enumerate(pool):
        if not is_scale_out and idx in used_terminal:
            continue
        item_venue = str(item.get("venue") or "").strip().lower()
        if row_venue and item_venue and item_venue != row_venue:
            continue
        if normalize_inst(item.get("inst") or item.get("inst_id")) != row_inst:
            continue
        item_side = normalize_side(item.get("side"))
        # 方向必须可比；证据侧认不出方向时不强行匹配（宁可留"推断"）
        if not row_side or not item_side or item_side != row_side:
            continue
        item_open_dt = _parse_bj(item.get("open_time"))
        item_close_dt = _parse_bj(item.get("closed_at"))
        item_dt = item_open_dt or item_close_dt
        if item_dt is None:
            continue
        if row_open_dt is not None and not row_open_estimated:
            delta = (item_dt - row_open_dt).total_seconds()
            # 追踪器建档在成交之后 ⇒ 正向偏差是常态；反向偏差留 6h 容差（与快照 join 同口径）
            if delta < -EVIDENCE_MAX_EARLY_SECONDS or delta > EVIDENCE_MAX_LATE_SECONDS:
                continue
        elif row_close_dt is not None and item_close_dt is not None:
            # 当交易所开仓时间缺失/退化为平仓时间时，按平仓时间回退对齐（±30m，且证据开仓不晚于平仓）
            delta = (item_close_dt - row_close_dt).total_seconds()
            if abs(delta) > 1800:
                continue
            if item_open_dt is not None and (item_open_dt - row_close_dt).total_seconds() > 60:
                continue
        else:
            continue
        if best_delta is None or abs(delta) < abs(best_delta):
            best_delta, best_idx = delta, idx
    if best_idx is None:
        return None, None
    if not is_scale_out:
        used_terminal.add(best_idx)
    return best_idx, pool[best_idx]


def _apply_evidence(row: Dict[str, Any], evidence: Dict[str, Any], *, is_scale_out: bool = False) -> Dict[str, Any]:
    """把证据字段写进平仓行，并给出**事实/猜测**标记。就地修改并返回该行。"""
    fields_to_copy = ENTRY_EVIDENCE_FIELDS if is_scale_out else EVIDENCE_FIELDS
    for key in fields_to_copy:
        if key == "evidence_closed_at":
            continue
        value = evidence.get(key)
        # 只写台账交易所路径从不产出的键；空值不写（避免用 None 覆盖可能存在的历史值）
        if value is not None:
            row[key] = value

    # 若交易所平仓行未拿到真实杠杆，使用追踪器建仓时记录的真实杠杆并重算保证金与 ROI
    ev_lev = evidence.get("leverage")
    if isinstance(ev_lev, (int, float)) and ev_lev > 0 and not str(row.get("lever") or "").strip():
        row["lever"] = f"{int(round(ev_lev))}x"
        try:
            old_margin = float(row.get("margin") or 0.0)
            if old_margin > 0:
                # margin was unlevered notional when lever was empty
                new_margin = round(old_margin / float(ev_lev), 2)
                if new_margin > 0:
                    row["margin"] = new_margin
                    net_pnl = float(row.get("net_pnl") if row.get("net_pnl") is not None else (row.get("pnl") or 0.0))
                    new_roi = round(net_pnl / new_margin * 100.0, 2)
                    row["roi"] = new_roi
                    row["roi_pct"] = new_roi
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)

    # 若 Binance 等历史行因超出 userTrades 窗口导致开仓时间退化，从证据回补真实开仓时间与持仓时长
    if row.get("open_time_estimated"):
        ev_open_str = str(evidence.get("open_time") or "").strip()
        ev_open_dt = _parse_bj(ev_open_str)
        close_dt = _parse_bj(row.get("close_time"))
        if ev_open_dt is not None and close_dt is not None and ev_open_dt <= close_dt:
            row["open_time"] = ev_open_dt.strftime("%Y-%m-%d %H:%M:%S")
            row["duration"] = _format_duration_bj(ev_open_dt, close_dt)
            row["duration_seconds"] = max(0, int((close_dt - ev_open_dt).total_seconds()))
            row.pop("open_time_estimated", None)

    if is_scale_out:
        row["is_scale_out_leg"] = True
        row["exit_cause"] = "scale_out"
        row["exit_reason_source"] = SOURCE_MECHANISM
        return row

    if evidence.get("closed_at"):
        row["evidence_closed_at"] = evidence["closed_at"]
    exit_cause = str(evidence.get("exit_cause") or "").strip()
    if exit_cause and exit_cause != "unknown":
        row["exit_cause"] = exit_cause
        row["exit_cause_raw"] = str(evidence.get("exit_cause_raw") or "")
        row["exit_reason_source"] = SOURCE_MECHANISM
    else:
        row["exit_reason_source"] = SOURCE_INFERRED
    return row


def enrich_closed_rows_with_evidence(*, trades, evidence) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """把平仓证据 join 进平仓行（纯函数，无 I/O）。

    返回 `(行列表, 统计)`；统计用于同步日志与自进化报告的可观测性披露。
    """
    rows = [t for t in (trades or []) if isinstance(t, dict)]
    pool = [e for e in (evidence or []) if isinstance(e, dict)]
    used_terminal: set = set()
    stats = {"closed_rows": 0, "matched": 0, "mechanism": 0, "inferred": 0}

    # 先为非分批终平腿分配终平证据，再让分批止盈腿共享同批次入场快照/UID/周期信息
    closed_indices = [
        i for i, r in enumerate(rows)
        if str(r.get("status") or "").strip().lower() == "closed"
        and str(r.get("venue") or "okx").strip().lower() in _SUPPORTED_VENUES
    ]
    terminal_indices = [i for i in closed_indices if not _row_is_scale_out_leg(rows[i])]
    scale_out_indices = [i for i in closed_indices if _row_is_scale_out_leg(rows[i])]

    for i in terminal_indices:
        row = rows[i]
        stats["closed_rows"] += 1
        _, matched = _match_evidence(row, pool, used_terminal, is_scale_out=False)
        if matched is None:
            row["exit_reason_source"] = SOURCE_INFERRED
            stats["inferred"] += 1
            continue
        _apply_evidence(row, matched, is_scale_out=False)
        stats["matched"] += 1
        if row.get("exit_reason_source") == SOURCE_MECHANISM:
            stats["mechanism"] += 1
        else:
            stats["inferred"] += 1

    for i in scale_out_indices:
        row = rows[i]
        stats["closed_rows"] += 1
        _, matched = _match_evidence(row, pool, used_terminal, is_scale_out=True)
        if matched is None:
            row["is_scale_out_leg"] = True
            row.setdefault("exit_reason_source", SOURCE_INFERRED)
            stats["inferred"] += 1
            continue
        _apply_evidence(row, matched, is_scale_out=True)
        stats["matched"] += 1
        stats["mechanism"] += 1

    return rows, stats
