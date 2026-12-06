"""平仓行与平仓证据的容差匹配关联（`scripts/ledger/` 组件）。

将交易进程在平仓瞬间通过 `scripts/trader/close_evidence.py` 写入旁车的开仓因子快照、
MFE/MAE 与机制级离场原因，按标的、方向与开仓时间容差回填至交易所平仓历史行。
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple

#: 证据的 `entryTime`（追踪器建档时刻）可能比交易所开仓时刻（`cTime`）晚最多一个
#: 巡检周期（15min，留 20min 余量）；反向允许 6h —— 与
#: `scripts/evolution/observability` 同族的因果窗口口径一致（禁止用未来/过期证据）。
EVIDENCE_MAX_LATE_SECONDS = 1200
EVIDENCE_MAX_EARLY_SECONDS = 6 * 3600

#: 需要从证据搬进平仓行的键。**全部是台账交易所路径从不产出的键**，
#: 故写入不会覆盖任何既有事实字段。
EVIDENCE_FIELDS = (
    "entry_snapshot",
    "mfe_pct", "mae_pct", "mfe_r", "mae_r", "r_denominator",
    "entry_px", "initial_stop_px", "high_water_mark", "low_water_mark",
    "policy_version", "policy_hash", "strategy_tag", "scale_out_phase",
    "decision_source", "adopted_role",
    "thesis_card", "market_regime", "entry_score", "dual_engine_setup",
    "position_uid", "open_cycle_id", "exit_slippage_bps",
    "evidence_closed_at",
)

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
    """解析北京时间的 `YYYY-MM-DD HH:MM:SS`（台账与追踪器同格式）。"""
    raw = str(text or "").strip()
    if not raw or raw.startswith("--"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _match_evidence(row: Dict[str, Any], pool: List[Dict[str, Any]],
                    used: set) -> Optional[Dict[str, Any]]:
    """在同一标的＋同一方向的候选里，取开仓时刻**最近**且落在窗口内的一条。"""
    row_inst = normalize_inst(row.get("inst"))
    row_side = normalize_side(row.get("side"))
    row_dt = _parse_bj(row.get("open_time"))
    row_venue = str(row.get("venue") or "").strip().lower()
    if not row_inst or not row_dt:
        return None
    best_delta, best_item = None, None
    for idx, item in enumerate(pool):
        if idx in used:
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
        item_dt = _parse_bj(item.get("open_time")) or _parse_bj(item.get("closed_at"))
        if item_dt is None:
            continue
        delta = (item_dt - row_dt).total_seconds()
        # 追踪器建档在成交之后 ⇒ 正向偏差是常态；反向偏差留 6h 容差（与快照 join 同口径）
        if delta < -EVIDENCE_MAX_EARLY_SECONDS or delta > EVIDENCE_MAX_LATE_SECONDS:
            continue
        if best_delta is None or abs(delta) < abs(best_delta):
            best_delta, best_item = delta, idx
    if best_item is None:
        return None
    used.add(best_item)
    return pool[best_item]


def _apply_evidence(row: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    """把证据字段写进平仓行，并给出**事实/猜测**标记。就地修改并返回该行。"""
    for key in EVIDENCE_FIELDS:
        if key == "evidence_closed_at":
            continue
        value = evidence.get(key)
        # 只写台账交易所路径从不产出的键；空值不写（避免用 None 覆盖可能存在的历史值）
        if value is not None:
            row[key] = value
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

    语义要点：
    - 只处理 `status == "closed"` 且场所为 OKX 的行（外所行已随场所下线只读容错）；
    - **没有匹配到证据的平仓行也会被打上 `exit_reason_source="inferred"`** ——
      这正是本次改造的目的：让"猜的"在数据里就看得出来，而不是与"确认的"长得一样；
    - 台账既有字段一律不动（证据只写新增键）。
    """
    rows = [t for t in (trades or []) if isinstance(t, dict)]
    pool = [e for e in (evidence or []) if isinstance(e, dict)]
    used: set = set()
    stats = {"closed_rows": 0, "matched": 0, "mechanism": 0, "inferred": 0}

    for row in rows:
        if str(row.get("status") or "").strip().lower() != "closed":
            continue
        venue = str(row.get("venue") or "okx").strip().lower()
        if venue not in _SUPPORTED_VENUES:
            continue
        stats["closed_rows"] += 1
        matched = _match_evidence(row, pool, used)
        if matched is None:
            row["exit_reason_source"] = SOURCE_INFERRED
            stats["inferred"] += 1
            continue
        _apply_evidence(row, matched)
        stats["matched"] += 1
        if row.get("exit_reason_source") == SOURCE_MECHANISM:
            stats["mechanism"] += 1
        else:
            stats["inferred"] += 1

    return rows, stats
