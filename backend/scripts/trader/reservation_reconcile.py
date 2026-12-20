"""组合风险预算预留台账对账释放器。

提供 `utc_age_seconds` 与 `reconcile_reservation_ledger`：当且仅当多端实况已核验
（`venue_snapshot_verified=True`）、目标标的既无活仓也无在途挂单且 `updated_at` 超过 TTL 时，
将陈旧占用标记为 `closed`。时间戳不可解析时返回 `-inf`（永不误释放活占用），依赖均在调用期注入。
"""

from __future__ import annotations

import datetime
import logging
import sys
import time
from typing import Any, Callable, Dict, Optional, Set


class _StdoutLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        stream = sys.stdout
        if stream is not None:
            stream.write(self.format(record) + "\n")


def _get_out_logger() -> logging.Logger:
    log = logging.getLogger(__name__ + ".stdout")
    if not any(isinstance(h, _StdoutLogHandler) for h in log.handlers):
        h = _StdoutLogHandler()
        h.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


_logger = logging.getLogger(__name__)
_out_log = _get_out_logger()


def _norm_base(raw_inst: str) -> str:
    base = str(raw_inst or "").split("-")[0].split("_")[0].upper()
    for quote in ("USDT", "USDC", "USD"):
        if base.endswith(quote) and len(base) > len(quote):
            base = base[: -len(quote)]
    return base


def utc_age_seconds(ts_str: str, now_utc: float) -> float:
    """SQLite CURRENT_TIMESTAMP（UTC 'YYYY-MM-DD HH:MM:SS'）→ 秒龄。

    不可解析 = -inf（保守：年龄未知按「没到对账窗口」处理，**永不释放**；
    返回 +inf 会把脏时间戳当成超旧而错杀活占用——方向绝不能反）。
    """
    try:
        dt = datetime.datetime.strptime(str(ts_str).strip()[:19], "%Y-%m-%d %H:%M:%S")
        return max(0.0, now_utc - dt.replace(tzinfo=datetime.timezone.utc).timestamp())
    except (TypeError, ValueError):
        return float("-inf")


def reconcile_reservation_ledger(
    real_pos_dict: Dict[str, Any],
    pending_inst_ids: Set[str],
    environment: str,
    *,
    reservation_manager: Callable[[], Any],
    fetch_other_venue_positions: Callable[[str], Any],
    state_closed: str,
    default_ttl_s: float,
    ttl_s: Optional[float] = None,
    venue_snapshot: Optional[Dict[str, list]] = None,
    venue_snapshot_verified: bool = True,
    #: 语义：**跨所实况（持仓 + 挂单枚举）本周期是否都核验成功**。
    #: 调用方（`cycle_stages.fetch_positions_and_reconcile`）传
    #: `xv_ok and not _pending_enum_errors` —— 两者任一失败即为假。
) -> int:
    """周期级预留对账：按账实相符原则回笼超 TTL 且已无仓无挂的陈旧占用，返回释放条数。"""
    ttl = default_ttl_s if ttl_s is None else float(ttl_s)
    now_utc = time.time()
    # 实况未核验时一律保留现有预留，防止误释放活跃仓位占用
    if not venue_snapshot_verified:
        _out_log.warning(
            "[预留对账] warn 跨所实况未核验——本周期不释放任何预留"
            "（释放不可逆，宁可慢一轮；下周期核验通过再回笼）"
        )
        return 0
    try:
        mgr = reservation_manager()
        rows = mgr.list_unreleased(environment)
    except Exception as exc:
        _out_log.warning("[预留对账] warn 台账不可读，本周期跳过（不强行释放）: %s", exc)
        return 0
    # 同所同环境的真实持仓索引：venue → {base: posSide}
    live_by_venue: Dict[str, set] = {}
    for inst_id, p in (real_pos_dict or {}).items():
        v = str(p.get("venue") or "okx").lower() if isinstance(p, dict) else "okx"
        base = _norm_base(inst_id)
        raw_ps = str(p.get("posSide") or p.get("side") or "net").lower() if isinstance(p, dict) else "net"
        live_by_venue.setdefault(v, set()).add(f"{base}:{raw_ps}")
        if isinstance(p, dict) and raw_ps == "net":
            try:
                pos_num = float(p.get("pos") or 0.0)
            except (TypeError, ValueError):
                pos_num = 0.0
            if pos_num > 0:
                live_by_venue[v].add(f"{base}:long")
            elif pos_num < 0:
                live_by_venue[v].add(f"{base}:short")
    # 非 OKX 场所快照——有仓则对应意图必须保留（登记表只剩 OKX ⇒ 今天是空快照，
    # 保留这条分支是为了守住"读不到 ≠ 没有仓"的纪律与将来的重新登记）
    if venue_snapshot is None:
        try:
            _xv_ok, venue_snapshot, _xv_err = fetch_other_venue_positions(environment)
        except Exception as _xv_exc:
            _xv_ok, venue_snapshot, _xv_err = False, {}, str(_xv_exc)
        if not _xv_ok:
            # 快照读取失败时保守跳过本周期释放，避免误将未知状态视为无仓无挂
            _out_log.warning(
                "[预留对账] warn 跨所实况自取失败（%s）——本周期不释放任何预留",
                _xv_err or "未知原因",
            )
            return 0
    for v, _rows in (venue_snapshot or {}).items():
        for _p in _rows:
            base = str(_p.get("base") or str(_p.get("inst_id", "")).split("_")[0]).upper()
            live_by_venue.setdefault(v, set()).add(f"{base}:{_p.get('side', 'net')}")
    pending = {str(x) for x in (pending_inst_ids or set())}
    # 挂单基名集合（**按基名归一**）——见下面 `still_live` 的说明。
    # ⚠️ 校正：生产侧 `pending_inst_ids` 由 OKX 挂单枚举直接得出
    # （已是 OKX 原生拼写 `f"{base}-USDT-SWAP"`），并不混装其他拼写。
    # 这里仍按基名归一，是**防御性**的（`pending_inst_ids` 是注入集合，测试或未来
    # 调用方可能给原生拼写），且基名匹配对非 USDT 报价合约更稳（见 `QUOTE_ASSUMPTION`）。
    pending_bases = set()
    for _p_inst in pending:
        _p_base = _norm_base(_p_inst)
        if _p_base:
            pending_bases.add(_p_base)
    released_n = 0
    live_intent_ids: Set[str] = set()
    for row in rows:
        try:
            intent = str(row.get("intent_id") or "")
            parts = intent.split(":")
            inst_id = parts[0] if parts else ""
            pos_side = ("long" if "LONG" in intent.upper()
                        else "short" if "SHORT" in intent.upper() else "net")
            base = _norm_base(inst_id)
            venue = str(row.get("venue") or "").lower()
            # ⚠️ 挂单保留判据必须**跨所**：原判据只认
            # `venue == "okx" and inst_id in pending`，把其它场所整体排除在"有挂单
            # 则保留"之外。后果：派往别处的**未成交挂单**，其预留一过 TTL(2h) 就被
            # 释放——而单还挂在场内，成交后这笔占用已经不在台账上（预算/敞口少算）。
            # OKX 专用化后 `venue` 恒为 okx，但按基名匹配仍是更保守的判据。
            # 方向纪律：**保留是保守的**（多占只压缩可用额度），释放是不可逆的
            # （活单失去登记）⇒ 按基名匹配、不要求方向一致（宁多留不漏放）。
            still_live = (f"{base}:{pos_side}" in live_by_venue.get(venue, set())
                          or (venue == "okx" and inst_id in pending)
                          or base in pending_bases)
            if still_live:
                if intent:
                    live_intent_ids.add(intent)
                continue
            if utc_age_seconds(row.get("updated_at"), now_utc) < ttl:
                continue  # 新周期意图（本周期刚预留/成交在途）：未到对账窗口（不释放，但允许 recovery 标 pending_cleanup）
            mgr.release(str(row.get("account_key") or ""), intent,
                        state=state_closed)
            released_n += 1
            _out_log.info(
                "[预留对账] 释放 %s（%s/%s 无仓无挂 且 age>=%.0fs，state=closed 回笼 %sU）",
                intent, venue, environment, ttl, row.get("amount_usdt"),
            )
        except Exception as exc:
            _out_log.warning("[预留对账] warn 单条释放失败（下周期重试）%s: %s", row.get("intent_id"), exc)
    if hasattr(mgr, "recovery"):
        try:
            try:
                mgr.recovery(live_intent_ids, environment=environment)
            except TypeError:
                mgr.recovery(live_intent_ids)
        except Exception as exc:
            _logger.warning("Reservation recovery sweep failed: %s", exc)
    if released_n:
        _out_log.info("[预留对账] 本周期回笼 %d 笔陈旧占用", released_n)
    return released_n
