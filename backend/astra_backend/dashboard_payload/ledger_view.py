"""台账读取与生命周期成交筛选。

从 update_cache_cycle 第 7 段迁出。注意其中「测试封闭闸」的语义：
autosync_enabled 以门面模块导入时的快照值注入，绝不在调用时重读环境变量。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging

from astra_backend.config import env_bool
from astra_backend.execution.ledger_amounts import net_pnl, outcome, account_mode
from astra_backend.dashboard_payload.readers import load_json_dict_disclosed
import os
import time

_logger = logging.getLogger(__name__)

from astra_backend.time_utils import business_text, parse_instant
from scripts.ledger.canonical import canonicalize_ledger_rows, infer_side_code
from scripts.evolution.observability import (
    classify_snapshot_observability,
    prune_snapshot,
)

__all__ = ["load_ledger_lifecycle_trades", "LEDGER_TRADES_MAX"]

#: 台账视图单次下发的最大逐笔行数（slim.py 须与本上限保持对齐）
LEDGER_TRADES_MAX = 60

#: 逐单可观测性标签的合法取值（与 `scripts/evolution/observability.py` 同源）。
_OBSERVABILITY_TAGS = ("DYNAMICS_OBSERVED", "PARTIAL", "PRICE_ONLY", "NONE")

#: 台账成交行可能携带开仓快照的字段名（历史上不同写入路径用过不同键）。
_SNAPSHOT_KEYS = ("signal_snapshot", "entry_snapshot", "snapshot")

SNAPSHOT_MAX_STALE_SECONDS = 6 * 3600
SNAPSHOT_MAX_POST_FILL_LAG_SECONDS = 1200
SIDE_ALIASES = {"多": "long", "空": "short", "long": "long", "short": "short"}


from astra_backend.exchanges.base import canonical_base as _canonical_base


def _factor_snapshot_for(data_dir: str, inst_raw: str):
    """从现行 7 梯队因子快照读取开仓证据兜底数据（跨 OKX / Gate / Binance 统一基名对齐）。"""
    path = os.path.join(data_dir, "factor_library_snapshot.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    raw_clean = str(inst_raw or "").strip()
    base = _canonical_base(raw_clean) or raw_clean
    want = {
        raw_clean,
        base,
        f"{base}-USDT-SWAP",
        f"{base}_USDT",
        f"{base}USDT",
    }
    for item in (data.get("instruments") or []):
        if not isinstance(item, dict):
            continue
        item_name = str(item.get("name") or "").strip()
        item_id = str(item.get("instId") or "").strip()
        if item_name in want or item_id in want or _canonical_base(item_id) == base:
            blocks = {k: v for k, v in item.items()
                      if isinstance(v, dict) and k in (
                          "trend_momentum", "volume_money_flow", "microstructure",
                          "volume_profile", "smart_money_derivatives",
                          "options_structure", "volatility_channel")}
            if blocks:
                return blocks
    return None


def load_signal_journal_by_inst(data_dir: str) -> dict[str, list[dict]]:
    """读取开仓时刻数理快照日志（按标的分组），用于台账真实因果对齐。"""
    journal_file = os.path.join(data_dir, "signal_journal.json")
    by_inst: dict[str, list[dict]] = {}
    if not os.path.exists(journal_file):
        return by_inst
    try:
        with open(journal_file, "r", encoding="utf-8") as f:
            for rec in json.load(f):
                inst = str(rec.get("name") or rec.get("inst") or "")
                if inst:
                    by_inst.setdefault(inst, []).append(rec)
    except (OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        _logger.debug("Failed to read signal_journal.json: %s", exc)
    return by_inst


def load_position_trackers(data_dir: str) -> dict[str, dict]:
    """读取活动持仓追踪器（含持仓中开仓数理快照）。"""
    tracker_file = os.path.join(data_dir, "position_trackers.json")
    # 统一通过 load_json_dict_disclosed 读取，读取失败返回 {} 并告警
    return load_json_dict_disclosed(tracker_file)[0]


def match_trade_snapshot(
    journal_by_inst: dict[str, list[dict]],
    inst: str,
    open_time: str | None,
    side: str | None = None,
) -> dict | None:
    """按方向与开仓时间严格就近匹配开仓时刻快照（与自进化复盘同源因果铁律）。

    因果铁律：
    1. 方向必须一致（多/空 ↔ long/short 对齐）；
    2. 时间窗口限定在 [-6h, +20m]，容纳 15 分钟巡检捕获时差；
    3. 禁止远期未来快照（>20m 绝非开仓因果）；
    4. 禁止过期快照（>6h 弃用）；
    5. 无快照或未匹配绝不倒推编造。
    """
    candidates = journal_by_inst.get(inst) or []
    open_dt = parse_instant(open_time)
    if not candidates or open_dt is None:
        return None
    wanted_side = SIDE_ALIASES.get(str(side or "").strip())
    best_diff, best_rec = None, None
    for rec in candidates:
        rec_side = SIDE_ALIASES.get(str(rec.get("side") or "").strip())
        if wanted_side and rec_side and rec_side != wanted_side:
            continue
        rec_dt = parse_instant(rec.get("entryTime"))
        if rec_dt is None:
            continue
        delta_sec = (rec_dt - open_dt).total_seconds()
        if delta_sec < -SNAPSHOT_MAX_STALE_SECONDS or delta_sec > SNAPSHOT_MAX_POST_FILL_LAG_SECONDS:
            continue
        abs_diff = abs(delta_sec)
        if best_diff is None or abs_diff < best_diff:
            best_diff, best_rec = abs_diff, rec
    return (best_rec or {}).get("snapshot")


def classify_trade_observability(trade: dict, snap: dict | None = None) -> str:
    """逐单判定「开仓时刻数理快照」可观测性（前台台账展示用）。

    证据纪律：
    - 优先认传入的有效快照或该笔自身携带的证据（signal_snapshot / entry_snapshot / snapshot）；
    - 若快照具备动力学字段，按动力学链判定 DYNAMICS_OBSERVED / PARTIAL / PRICE_ONLY；
    - 缺失快照严格返回 NONE（明确标注不可观测，严禁事后倒推编造）。
    """
    if isinstance(snap, dict) and snap:
        return classify_snapshot_observability(snap)
    tag = str(trade.get("snapshot_observability") or "").upper()
    if tag in _OBSERVABILITY_TAGS:
        return tag
    for key in _SNAPSHOT_KEYS:
        candidate = trade.get(key)
        if isinstance(candidate, dict) and candidate:
            return classify_snapshot_observability(candidate)
    return "NONE"


def period_reviews(trades: list[dict], *, now: datetime | None = None, tz=timezone.utc) -> dict:
    """Summarize closed rows from the response scope for two business days and ISO weeks."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(tz).date()
    monday = today - timedelta(days=today.weekday())
    periods = {
        "today": today, "yesterday": today - timedelta(days=1),
        "week": monday, "last_week": monday - timedelta(days=7),
    }
    results: dict[str, dict] = {key: {} for key in periods}
    excluded = 0
    for trade in trades:
        if str(trade.get("status")).lower() != "closed":
            continue
        closed = parse_instant(trade.get("close_time"))
        if closed is None or closed > now:
            excluded += 1
            continue
        day = closed.astimezone(tz).date()
        if day < periods["last_week"]:
            continue
        try:
            net = net_pnl(trade)
            won = outcome(trade, net) == "win"
            fee = Decimal(str(trade["fee"])) if trade.get("fee") is not None else None
        except (InvalidOperation, ValueError):
            excluded += 1
            continue
        if not net.is_finite() or (fee is not None and not fee.is_finite()):
            excluded += 1
            continue
        side = infer_side_code(trade)
        symbol = str(trade.get("inst") or trade.get("instId") or trade.get("name") or "—")
        venue = str(trade.get("venue") or "").strip().lower() or "—"
        mode = account_mode(trade) or "—"
        snapshot = trade.get("entry_snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        regime = str(snapshot.get("market_regime") or snapshot.get("regime") or "—")[:64]
        reason = str(trade.get("exit_reason") or "—")[:120]
        source = trade.get("exit_reason_source")
        source = source if source in ("mechanism", "inferred") else "—"
        keys = ["week" if day >= monday else "last_week"]
        if day >= periods["yesterday"]:
            keys.append("today" if day == today else "yesterday")
        for key in keys:
            bucket = results[key].setdefault((venue, mode, symbol, side, regime, reason, source), {
                "regime": regime, "exit": reason, "source": source,
                "venue": venue, "mode": mode, "symbol": symbol, "side": side, "trades": 0,
                "wins": 0, "net": Decimal(0), "fees": Decimal(0),
            })
            bucket["trades"] += 1
            bucket["wins"] += int(won)
            bucket["net"] += net
            if fee is None:
                bucket["fees"] = None
            elif bucket["fees"] is not None:
                bucket["fees"] += abs(fee)
    return {
        "excluded": excluded,
        "periods": {
            key: {"start": periods[key].isoformat(), "rows": [
                {**row, "net": str(row["net"]), "fees": str(row["fees"]) if row["fees"] is not None else None}
                for row in sorted(groups.values(), key=lambda row: row["net"])
            ]}
            for key, groups in results.items()
        },
    }


def load_ledger_lifecycle_trades(ledger_file, workspace_dir, autosync_enabled, reset_time_str):
    """读取台账并筛出 reset_time 之后（或仍 holding）的生命周期成交（autosync_enabled 须用导入期快照）。"""
    ledger_trades = []
    need_ledger_sync = True
    if os.path.exists(ledger_file):
        try:
            mtime = os.path.getmtime(ledger_file)
            if time.time() - mtime < 60:
                need_ledger_sync = False
        except OSError as exc:
            _logger.debug("Failed to stat ledger_file: %s", exc)

    # 测试封闭闸：本触发点会 spawn 真实同步子进程（打三所接口 +
    # 重写 data/trading_ledger.json）。多个仪表盘测试走真实 DATA_DIR ⇒ 测试期间会
    # 打真网络并改写生产台账（违反「测试不触生产文件」）。
    # 注意：仅在调用时读 os.environ 不够——多个测试用 patch.dict(..., clear=True)
    # 清空整个环境，会把标志一起抹掉。故以**模块导入时快照**为准（tests/__init__.py
    # 在任何测试模块导入 astra_backend.dashboard_cache 之前置位），生产不设该变量 → 行为不变。
    _ledger_sync_disabled = (
        not autosync_enabled
        or env_bool("ASTRA_LEDGER_SYNC_DISABLED", False)
    )
    if need_ledger_sync and not _ledger_sync_disabled:
        try:
            sync_script = os.path.join(workspace_dir, "scripts", "sync_full_ledger.py")
            if os.path.exists(sync_script):
                # 使用同解释器子进程执行全史台账同步（timeout 45s）
                from astra_backend.spawn import run_script
                run_script(sync_script, timeout=45, label="sync_full_ledger")
        except Exception as exc:
            _logger.warning("sync_full_ledger subprocess failed: %s", exc)

    if os.path.exists(ledger_file):
        try:
            with open(ledger_file, "r", encoding="utf-8") as f:
                ledger_trades = json.load(f)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _logger.warning("Failed to read ledger_file %s: %s", ledger_file, exc)

    # Filter lifecycle trades past reset_time
    reset_dt = parse_instant(reset_time_str)
    reset_cmp = business_text(reset_time_str)
    valid_ledger_trades = []
    for t in ledger_trades:
        if t.get("status") == "holding":
            valid_ledger_trades.append(t)
            continue
        # Check either close_time or open_time >= reset_time
        c_raw, o_raw, t_raw = t.get("close_time"), t.get("open_time"), t.get("time")
        c_dt = parse_instant(c_raw)
        o_dt = parse_instant(o_raw)
        t_dt = parse_instant(t_raw)
        if reset_dt is not None:
            if (c_dt is not None and c_dt >= reset_dt) or (o_dt is not None and o_dt >= reset_dt) or (t_dt is not None and t_dt >= reset_dt):
                valid_ledger_trades.append(t)
            elif c_dt is None and o_dt is None and t_dt is None:
                c_time = business_text(c_raw)
                o_time = business_text(o_raw)
                t_time = business_text(t_raw)
                if (c_time and c_time >= reset_cmp) or (o_time and o_time >= reset_cmp) or (t_time and t_time >= reset_cmp):
                    valid_ledger_trades.append(t)
        else:
            c_time = business_text(c_raw)
            o_time = business_text(o_raw)
            t_time = business_text(t_raw)
            if (c_time and c_time >= reset_cmp) or (o_time and o_time >= reset_cmp) or (t_time and t_time >= reset_cmp):
                valid_ledger_trades.append(t)

    trades_table = valid_ledger_trades[:LEDGER_TRADES_MAX]

    # 逐单挂「数理快照可观测性」标签与真实快照载荷
    # 路径解析：优先使用 ledger_file 同级 data 目录，次选 workspace_dir/data
    data_dir = os.path.dirname(ledger_file)
    if not (data_dir and os.path.exists(os.path.join(data_dir, "signal_journal.json"))):
        ws_data = os.path.join(workspace_dir, "data")
        if os.path.exists(os.path.join(ws_data, "signal_journal.json")):
            data_dir = ws_data
        elif not data_dir:
            data_dir = workspace_dir

    enrich_trades(trades_table, data_dir)
    canonicalize_ledger_rows(valid_ledger_trades)
    return valid_ledger_trades, trades_table


def enrich_trades(trades_table, data_dir):
    from astra_backend.execution.profit_guard import peak_to_exit_seconds

    journal_by_inst = load_signal_journal_by_inst(data_dir)
    trackers = load_position_trackers(data_dir)

    for _t in trades_table:
        if isinstance(_t, dict):
            _t.pop("peak_to_exit_s", None)
            duration = peak_to_exit_seconds(_t)
            if duration is not None:
                _t["peak_to_exit_s"] = duration
            snap = None
            for key in _SNAPSHOT_KEYS:
                candidate = _t.get(key)
                if isinstance(candidate, dict) and candidate:
                    snap = candidate
                    break
            if not snap and _t.get("status") == "holding":
                inst_raw = str(_t.get("inst") or "")
                base = _canonical_base(inst_raw) or inst_raw
                raw_side = str(_t.get("side") or "").strip()
                side_str = "long" if raw_side in ("多", "long") else "short"
                for pos_k in (
                    f"{inst_raw}_{side_str}",
                    f"{base}_{side_str}",
                    f"{base}-USDT-SWAP_{side_str}",
                    f"{base}_USDT_{side_str}",
                    f"{base}USDT_{side_str}",
                ):
                    tr = trackers.get(pos_k)
                    if isinstance(tr, dict) and tr.get("signal_snapshot"):
                        snap = tr["signal_snapshot"]
                        break
                if not snap:
                    _blocks = _factor_snapshot_for(data_dir, inst_raw)
                    if _blocks:
                        from scripts.trader.signal_snapshot import build_signal_snapshot
                        f_mock = dict(_blocks)
                        f_mock.update({
                            "name": inst_raw,
                            "price": float(_t.get("open_px") or _t.get("close_px") or 0.0),
                            "atr": 0.0,
                        })
                        snap = build_signal_snapshot(f_mock, data_dir=data_dir)
            if not snap:
                raw_side = str(_t.get("side") or _t.get("direction") or "")
                inst_name = str(_t.get("inst") or _t.get("name") or "")
                snap = match_trade_snapshot(journal_by_inst, inst_name, _t.get("open_time"), raw_side)

            pruned = prune_snapshot(snap) if isinstance(snap, dict) else None
            if pruned:
                _t["entry_snapshot"] = pruned
            _t["snapshot_observability"] = classify_trade_observability(_t, pruned)
