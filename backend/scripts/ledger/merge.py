"""台账合并去重（`scripts/ledger/` 部件，从 `sync_full_ledger.py` 纯计算段搬出）。

`build_lifecycle_ledger()` 里"聚合去重合并"那 19 行 —— 见函数 docstring。
**零注入面**：不读任何模块级名字（无 `patch.object` 接缝风险），
所有输入都是显式入参，是 `ledger/` 包约定里最干净的一类。
"""

from __future__ import annotations


def _parse_ts_sec(text) -> int | None:
    s = str(text or "").strip()
    if not s or s.startswith("--"):
        return None
    try:
        from astra_backend.time_utils import parse_instant
        dt = parse_instant(s)
        return int(dt.timestamp()) if dt is not None else None
    except Exception:
        return None


def _is_superseded_legacy_pos_hist(old_id: str, old_row: dict, new_rows: list) -> dict | None:
    """Return the superseding new row if `old_row` is a legacy broken `pos_hist_` row replaced by `new_rows`."""
    if not str(old_id).startswith("pos_hist_") or not isinstance(old_row, dict):
        return None
    if str(old_row.get("status") or "").lower() != "closed":
        return None
    old_venue = str(old_row.get("venue") or "").strip().lower()
    old_inst = str(old_row.get("inst") or "").strip().upper()
    old_side = str(old_row.get("side") or "").strip()
    old_ot = str(old_row.get("open_time") or "").strip()
    old_ct = str(old_row.get("close_time") or "").strip()
    old_ct_sec = _parse_ts_sec(old_ct)
    old_broken_zero = bool(old_ot and old_ct and old_ot == old_ct)

    for nr in new_rows:
        if not isinstance(nr, dict) or str(nr.get("status") or "").lower() != "closed":
            continue
        if str(nr.get("venue") or "").strip().lower() != old_venue:
            continue
        if str(nr.get("inst") or "").strip().upper() != old_inst:
            continue
        if str(nr.get("side") or "").strip() != old_side:
            continue
        new_ct = str(nr.get("close_time") or "").strip()
        new_ot = str(nr.get("open_time") or "").strip()
        new_ct_sec = _parse_ts_sec(new_ct)
        same_close_window = (
            old_ct_sec is not None
            and new_ct_sec is not None
            and abs(new_ct_sec - old_ct_sec) <= 3
        )
        if not same_close_window:
            continue
        # Case 1: legacy row had broken open_time == close_time (0-minute bug) while new row has real open_time
        if old_broken_zero and new_ot and new_ot != new_ct:
            return nr
        # Case 2: legacy row was a fragmented single orderId row now merged into new row's order_ids
        new_oids = nr.get("order_ids")
        if isinstance(new_oids, list) and len(new_oids) > 1:
            if any(f"_{oid}_" in str(old_id) for oid in new_oids if oid):
                return nr
    return None


def merge_lifecycle_trades(*,
        old_trades,
        trades_lifecycle):
    """把旧台账与本轮新成交**合并去重**（纯计算，无 IO）。

    合并顺序与原实现一致：旧台账 → （D8 迁移清理）→ 本轮生命周期，
    后来的同 id 覆盖先前的。

    ## D8 迁移去重（原注释照录）

    去重键由 `u_ts` 换为 `posId` 后首跑，同一笔持仓的新旧行 id 不同会并存双计。
    对 okx 历史行按 `(venue, inst, open_time, close_time)` 稳定签名撞键 ——
    旧键行让位于本轮再生成的新键行；**窗口外无法再生的旧行一律不动**（防迁移误删）。
    这条"不动"是安全边界，行为例专门钉它。

    扩展迁移规则：同时清理同一 `(venue, inst, side, close_time±3s)` 下已被修复的
    旧 `open_time == close_time`（0分钟）坏行与被合并的 Binance 同毫秒拆分行，
    并继承旧行已有快照；窗口外旧行依然严守不动边界。
    """
    trades_map = {}
    for t in old_trades:
        if t.get("id"):
            trades_map[t["id"]] = t

    # 对历史行按 (venue, inst, open_ts, close_ts) 签名去重：用新主键行覆盖旧主键行，保留窗口外历史记录
    def _sig(t):
        ot = _parse_ts_sec(t.get("open_time"))
        ct = _parse_ts_sec(t.get("close_time"))
        return (
            str(t.get("venue") or ""),
            str(t.get("inst") or ""),
            ot if ot is not None else str(t.get("open_time") or ""),
            ct if ct is not None else str(t.get("close_time") or ""),
        )
    _new_sigs = {_sig(t) for t in trades_lifecycle}
    for _oid in [k for k, v in trades_map.items()
                 if str(k).startswith("pos_hist_") and isinstance(v, dict) and _sig(v) in _new_sigs]:
        trades_map.pop(_oid)

    # 受控历史迁移：替换已被修复的 0 分钟坏行 / Binance 同毫秒并发拆单旧行（窗口外旧行不动）
    for _oid in list(trades_map.keys()):
        _old_row = trades_map.get(_oid)
        _repl = _is_superseded_legacy_pos_hist(_oid, _old_row, trades_lifecycle)
        if _repl is not None:
            if not _repl.get("entry_snapshot") and isinstance(_old_row.get("entry_snapshot"), dict):
                _repl["entry_snapshot"] = _old_row["entry_snapshot"]
            trades_map.pop(_oid, None)

    for t in trades_lifecycle:
        if t.get("id"):
            trades_map[t["id"]] = t
    return trades_map
