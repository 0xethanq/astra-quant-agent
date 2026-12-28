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
        # Case 2: legacy row shares an orderId with new row under the same close window
        new_oids = nr.get("order_ids")
        if isinstance(new_oids, list) and new_oids:
            old_oids = {str(x) for x in (old_row.get("order_ids") or []) if x}
            if any((str(oid) in old_oids) or (f"_{oid}_" in str(old_id)) for oid in new_oids if oid):
                return nr
    return None


def _dedup_legacy_same_order_duplicates(trades_map: dict) -> None:
    """Collapse historical duplicate pos_hist_ rows that share the same close window & order_id."""
    by_close: dict[tuple[str, str, str, int], list[tuple[str, dict]]] = {}
    for k, v in list(trades_map.items()):
        if not str(k).startswith("pos_hist_") or not isinstance(v, dict):
            continue
        if str(v.get("status") or "").lower() != "closed":
            continue
        ct_sec = _parse_ts_sec(v.get("close_time"))
        if ct_sec is None:
            continue
        grp_key = (
            str(v.get("venue") or "").strip().lower(),
            str(v.get("inst") or "").strip().upper(),
            str(v.get("side") or "").strip(),
            ct_sec,
        )
        by_close.setdefault(grp_key, []).append((k, v))

    def _row_oids(row_id: str, row: dict) -> set[str]:
        oids = {str(x) for x in (row.get("order_ids") or []) if x}
        if not oids:
            parts = str(row_id).split("_")
            if len(parts) >= 5 and parts[3].isdigit():
                oids.add(parts[3])
        return oids

    def _rank(item: tuple[str, dict]) -> tuple:
        row_id, row = item
        ot = str(row.get("open_time") or "").strip()
        ct = str(row.get("close_time") or "").strip()
        ot_sec = _parse_ts_sec(ot)
        return (
            1 if (ot and ct and ot != ct) else 0,
            1 if isinstance(row.get("entry_snapshot"), dict) and row.get("entry_snapshot") else 0,
            1 if row.get("position_uid") else 0,
            len(row.get("order_ids") or []),
            -(ot_sec if ot_sec is not None else 10**12),
            row_id,
        )

    for items in by_close.values():
        if len(items) < 2:
            continue
        # Sort best candidate first; drop subsequent rows that share an overlapping order_id
        ordered = sorted(items, key=_rank, reverse=True)
        kept: list[tuple[str, dict, set[str]]] = []
        for row_id, row in ordered:
            oids = _row_oids(row_id, row)
            matched_winner = None
            if oids:
                for _, w_row, w_oids in kept:
                    if oids & w_oids:
                        matched_winner = w_row
                        break
            if matched_winner is not None:
                if not matched_winner.get("entry_snapshot") and isinstance(row.get("entry_snapshot"), dict):
                    matched_winner["entry_snapshot"] = row["entry_snapshot"]
                trades_map.pop(row_id, None)
            else:
                kept.append((row_id, row, oids))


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

    # 对历史行按 (venue, inst, side, open_ts, close_ts) 签名去重：用新主键行覆盖旧主键行，保留历史富化证据
    def _sig(t):
        ot = _parse_ts_sec(t.get("open_time"))
        ct = _parse_ts_sec(t.get("close_time"))
        return (
            str(t.get("venue") or ""),
            str(t.get("inst") or ""),
            str(t.get("side") or ""),
            ot if ot is not None else str(t.get("open_time") or ""),
            ct if ct is not None else str(t.get("close_time") or ""),
        )
    _PRESERVE_KEYS = ("entry_snapshot", "thesis_card", "profit_guard", "mfe_pct", "mae_pct", "mfe_r", "mae_r", "playbook", "setup_type", "strategy_version")
    _new_by_sig = {_sig(t): t for t in trades_lifecycle}
    for _oid in [k for k, v in trades_map.items()
                 if str(k).startswith("pos_hist_") and isinstance(v, dict) and _sig(v) in _new_by_sig]:
        _old_v = trades_map.pop(_oid)
        _new_v = _new_by_sig[_sig(_old_v)]
        for _pk in _PRESERVE_KEYS:
            if not _new_v.get(_pk) and _old_v.get(_pk):
                _new_v[_pk] = _old_v[_pk]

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

    _dedup_legacy_same_order_duplicates(trades_map)
    return trades_map
