"""平仓时刻开仓/离场证据归档。

在持仓追踪器移除前快照开仓因子、MFE/MAE、策略版本与机制级 `exit_cause` 并追加写入
`data/closed_trade_evidence.json`，供台账合入与自进化复盘使用（写盘失败仅记录告警）。
"""

from __future__ import annotations

import json
import os
import tempfile
import logging
_logger = logging.getLogger(__name__)

#: 归档保留上限（与 `signal_journal.json` 的 500 条同族的成熟做法）。
#: 取 2000：一次自进化复盘只需近期样本，而"按 key 去重、后者覆盖"保证同一笔
#: 不会因重复归档而重复计数。
CLOSE_EVIDENCE_LIMIT = 2000

#: 机制级离场原因映射：`manage_position_tp_and_trailing` 的返回语 → 稳定机器标签。
#:
#: ⚠️ 顺序敏感（长的/更具体的在前）。这些词元来自**代码返回值**，
#: 不是从台账的 `exit_reason` 散文里猜的 —— 这正是本模块存在的意义。
_EXIT_CAUSE_LABELS = (
    ("保护失效", "protection_fail"),
    ("硬止损", "hard_stop"),
    ("入场结构失效", "structure_invalidation"),
    ("箱体回归止盈", "range_target"),
    ("时间止损", "time_stop"),
    ("锁利", "ratchet_lock"),
    ("停滞减险", "risk_cut"),
    ("逆势减险", "risk_cut"),
    ("阶梯减险", "risk_cut"),
    ("4H吊灯", "chandelier_trail"),
    ("吊灯追踪", "chandelier_trail"),
    ("移动止盈", "momentum_tp"),
    ("平仓失败", "close_failed"),
    ("AI高置信度整仓退出", "ai_close"),
    ("AI平仓", "ai_close"),
    ("ai_close", "ai_close"),
    ("交易所", "exchange_closed"),
    ("exchange_closed", "exchange_closed"),
    ("分批止盈", "scale_out"),
    ("保本", "breakeven"),
)

#: 本模块的归档 schema 版本（未来改形状时用于读取侧分流）。
EVIDENCE_SCHEMA_VERSION = 1


def exit_cause_label(cause) -> str:
    """把中文离场语归一成稳定机器标签；认不出就返回 `"unknown"`。

    `"unknown"` 是**诚实的**结果，不是失败：台账侧会据此把该行的
    `exit_reason_source` 标成"推断"，而不是伪装成机制确认。
    """
    text = str(cause or "")
    for token, label in _EXIT_CAUSE_LABELS:
        if token in text:
            return label
    return "unknown"


from astra_backend.exchanges.base import canonical_base


def _base_inst(inst_id, name) -> str:
    """标的基名（台账 `inst` 用的就是基名，如 `BTC`）。"""
    base = str(name or "").strip()
    if base:
        return base
    return canonical_base(str(inst_id or "")) or str(inst_id or "").replace("-USDT-SWAP", "").strip()


def _norm_side(side) -> str:
    """方向归一为 `long` / `short`（台账侧是 `多`/`空`，join 时同样归一）。"""
    text = str(side or "").strip().lower()
    if text in ("short", "空", "sell"):
        return "short"
    if text in ("long", "多", "buy"):
        return "long"
    return "unknown"


def _num(value):
    """取数值；bool / 非数值 / 非有限值一律 None（绝不让 `True` 混进价格）。"""
    if isinstance(value, bool):
        return None          # 刻意先拦 bool：`float(True) == 1.0` 会伪装成合法价格
    if not isinstance(value, (int, float)):
        try:
            value = float(value)  # 字符串数字（JSON 里偶见）允许
        except (TypeError, ValueError):
            return None
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def evidence_key(*, inst, side, open_time) -> str:
    """归档键（已归一）：`<基名>|<long|short>|<开仓时刻>`。

    join 侧按**容差**匹配（追踪器的 `entryTs` 是建仓后首次巡检时刻，可能比交易所
    `cTime` 晚最多一个巡检周期），故键只用于**去重**，不用于精确 join。
    """
    return f"{_base_inst(inst, None)}|{_norm_side(side)}|{str(open_time or '').strip()}"


def _resolve_side(tracker) -> str:
    """定方向：先认追踪器 `side`，认不出再从冻结的止损相对位置推导。

    ⚠️ 为什么需要兜底：净持仓账户的 `posSide` 是 `net`，而 `position_exit.py`
    用 `"long" in side.lower()` 判方向 —— 于是追踪器里可能出现 `side="net"`，
    而真实方向只能从价位关系看出来。用**自己冻结的两个价格**推导不是编造：
    止损在开仓价**下方** ⇒ 多头（做空不会把止损放在下方）。
    """
    side = _norm_side(tracker.get("side"))
    if side != "unknown":
        return side
    entry_px = _num(tracker.get("entryPx"))
    stop_px = _num(tracker.get("initialStopPx"))
    if entry_px is not None and stop_px is not None and entry_px != stop_px:
        return "long" if stop_px < entry_px else "short"
    return "unknown"


def build_close_evidence(*, tracker, position_key, exit_cause, closed_at,
                         decision_source=None, adopted_role=None,
                         exit_px=None, venue=None) -> dict:
    """组装平仓证据字典（纯函数，无 I/O）。

    优先从平仓前快照 `tracker` 读取建仓时记录的 `decision_source`/`adopted_role`，
    按持仓方向统一输出 `mfe_pct`/`mae_pct` 盈亏极值，缺失 1R 分母时 `mfe_r`/`mae_r` 为 `None`。
    """
    tracker = tracker if isinstance(tracker, dict) else {}
    inst_id = tracker.get("instId") or ""
    inst = _base_inst(inst_id, tracker.get("name"))
    side = _resolve_side(tracker)
    open_time = str(tracker.get("entryTime") or "").strip()

    entry_px = _num(tracker.get("entryPx"))
    initial_stop = _num(tracker.get("initialStopPx"))
    hwm = _num(tracker.get("highWaterMark"))
    lwm = _num(tracker.get("lowWaterMark"))

    # 方向感知：先把"最有利 / 最不利"水位挑出来（认不出方向就都不算）
    favorable_px = adverse_px = None
    if side == "long":
        favorable_px, adverse_px = hwm, lwm
    elif side == "short":
        favorable_px, adverse_px = lwm, hwm

    mfe_pct = mae_pct = None
    if entry_px and entry_px > 0:
        if favorable_px is not None:
            mfe_pct = round((favorable_px - entry_px) / entry_px * 100.0, 4)
        if adverse_px is not None:
            mae_pct = round((adverse_px - entry_px) / entry_px * 100.0, 4)
        if side == "short":
            # 空头的浮盈是"价格跌"，故盈亏口径要取反号
            if mfe_pct is not None:
                mfe_pct = -mfe_pct
            if mae_pct is not None:
                mae_pct = -mae_pct

    r_denom = None
    if entry_px is not None and initial_stop is not None:
        distance = abs(entry_px - initial_stop)
        if distance > 0:
            r_denom = distance
    mfe_r = mae_r = None
    if r_denom:
        if favorable_px is not None:
            delta = (favorable_px - entry_px) if side == "long" else (entry_px - favorable_px)
            mfe_r = round(delta / r_denom, 4)
        if adverse_px is not None:
            delta = (adverse_px - entry_px) if side == "long" else (entry_px - adverse_px)
            mae_r = round(delta / r_denom, 4)

    _ex_px = _num(exit_px if exit_px is not None else tracker.get("exitPx"))
    _trig_px = _num(tracker.get("trailingStopPx"))
    _slip_bps = None
    if _ex_px and _trig_px and _trig_px > 0 and side in ("long", "short"):
        if side == "long":
            _slip_bps = round((_trig_px - _ex_px) / _trig_px * 10000.0, 2)
        else:
            _slip_bps = round((_ex_px - _trig_px) / _trig_px * 10000.0, 2)
    _venue = venue or tracker.get("venue")
    _lever_val = _num(tracker.get("leverage") if tracker.get("leverage") is not None else tracker.get("lever"))
    if _lever_val is not None and _lever_val <= 0:
        _lever_val = None

    _playbook = str(tracker.get("entry_playbook") or tracker.get("playbook") or "").strip()
    _tc = tracker.get("thesis_card") if isinstance(tracker.get("thesis_card"), dict) else {}
    _tc_setup = str(_tc.get("setup_type") or "").strip()
    _setup_type = str(
        tracker.get("setup_type")
        or _playbook
        or (_tc_setup if _tc_setup.upper() not in {"", "GENERAL", "NONE", "UNKNOWN"} else "")
    ).strip()

    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "key": evidence_key(inst=inst, side=side, open_time=open_time),
        "position_key": str(position_key or ""),
        "inst": inst,
        "inst_id": str(inst_id),
        "side": side,
        "open_time": open_time,
        "entry_ts": _num(tracker.get("entryTs")),
        "closed_at": str(closed_at or ""),
        "exit_cause": exit_cause_label(exit_cause),
        "exit_cause_raw": str(exit_cause or ""),
        "entry_px": entry_px,
        **({"leverage": _lever_val} if _lever_val is not None else {}),
        "initial_stop_px": initial_stop,
        "high_water_mark": hwm,
        "low_water_mark": lwm,
        "r_denominator": r_denom,
        "mfe_pct": mfe_pct,
        "mae_pct": mae_pct,
        "mfe_r": mfe_r,
        "mae_r": mae_r,
        **({"profit_guard": dict(tracker["profit_guard"])} if tracker.get("profit_guard") else {}),
        "take_profit_px": _num(tracker.get("takeProfitPx")),
        "scale_out_tp": _num(tracker.get("scale_out_tp")),
        "scale_out_phase": _num(tracker.get("scale_out_phase")),
        "strategy_tag": str(tracker.get("strategy_tag") or ""),
        "policy_version": str(tracker.get("policy_version") or ""),
        "policy_hash": str(tracker.get("policy_hash") or ""),
        **{key: tracker[key] for key in ("strategy_version", "strategy_mode", "strategy_exit_policy", "scenario_exit",
                                         "thesis_card", "market_regime", "entry_score",
                                         "dual_engine_setup", "position_uid", "open_cycle_id")
           if tracker.get(key) is not None},
        **({"playbook": _playbook} if _playbook else {}),
        **({"setup_type": _setup_type} if _setup_type else {}),
        **({"exit_slippage_bps": _slip_bps} if _slip_bps is not None else {}),
        **({"venue": str(_venue).strip().lower()} if _venue else {}),
        "decision_source": str(tracker.get("decision_source") or decision_source or "unknown"),
        "adopted_role": (tracker.get("adopted_role") or adopted_role) or None,
        "entry_snapshot": tracker.get("signal_snapshot") if isinstance(
            tracker.get("signal_snapshot"), dict) else None,
    }


def resolve_decision_attribution(inst_id, *, cache_path) -> tuple:
    """从 per-symbol 决策缓存解析 `(decision_source, adopted_role)`。

    | 缓存实况 | 返回 | 理由 |
    |---|---|---|
    | `council.ran is True` | `("council", adopted_role)` | 投委会真的跑了，采纳席位可归因 |
    | `council.ran is False` | `("single_model", None)` | 单模型直连，**显式**记录"没有席位" |
    | 读不到 / 无该标的 / 无 `council` 字段 | `("unknown", None)` | **诚实标未知** |

    ⚠️ 最后一行刻意**不**默认成 `single_model`：那会在委员会模式下对"没读到"的
    持仓撒谎，把委员会的单子记成单模型的，复盘分段就全错了。

    本函数只读一次 JSON，不做任何写入；`cache_path` 由门面按 `DATA_DIR` 调用期解析。
    """
    try:
        with open(cache_path, "r", encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError, TypeError):
        return "unknown", None
    if not isinstance(cache, dict):
        return "unknown", None
    entry = cache.get(inst_id)
    if not isinstance(entry, dict):
        return "unknown", None
    council = entry.get("council")
    if not isinstance(council, dict):
        return "unknown", None
    adopted = council.get("adopted_role")
    if council.get("ran"):
        return "council", (str(adopted) if adopted else None)
    return "single_model", None


def resolve_policy_attribution(inst_id, *, cache_path) -> tuple:
    """从 per-symbol 决策缓存解析 `(policy_version, policy_hash)`。

    Phase 2 追踪器建档早于 Phase 4 入场循环写入 `f["policy_version"]`，
    若不在建档时回落读决策缓存，所有平仓证据的 `policy_version`/`policy_hash` 都会为空串。
    """
    try:
        with open(cache_path, "r", encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError, TypeError):
        return "", ""
    if not isinstance(cache, dict):
        return "", ""
    entry = cache.get(inst_id)
    if not isinstance(entry, dict):
        return "", ""
    snap = entry.get("policy_snapshot") if isinstance(entry.get("policy_snapshot"), dict) else {}
    p_ver = str(entry.get("policy_version") or snap.get("policy_version") or "").strip()
    p_hash = str(entry.get("policy_hash") or snap.get("policy_hash") or "").strip()
    return p_ver, p_hash


def load_close_evidence(path) -> list:
    """读取归档（列表）。文件不存在/损坏 ⇒ 空列表（**绝不**因旁车损坏影响交易）。"""
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def append_close_evidence(path, record) -> bool:
    """把一条证据**原子**写入归档；按 `key` 去重（后者覆盖），保留最近 N 条。

    返回是否写成功。**任何失败都只返回 False**（调用方只需按 fail-soft 处理）：
    旁车写不进去绝不该打断交易周期。
    """
    if not path or not isinstance(record, dict):
        return False
    key = str(record.get("key") or "").strip()
    try:
        records = [r for r in load_close_evidence(path) if str(r.get("key") or "").strip() != key]
        records.append(record)
        records = records[-CLOSE_EVIDENCE_LIMIT:]
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".close-evidence-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(records, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            geteuid = getattr(os, "geteuid", None)
            chown = getattr(os, "chown", None)
            if callable(geteuid) and callable(chown):
                try:
                    if geteuid() == 0:
                        ref = path if os.path.exists(path) else directory
                        st = os.stat(ref)
                        if st.st_uid != 0 or st.st_gid != 0:
                            chown(tmp_path, st.st_uid, st.st_gid)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        return True
    except Exception as exc:  # noqa: BLE001 - 旁车写盘绝不打断主流程
        from astra_backend.logging_setup import get_stdout_logger
        get_stdout_logger(__name__).warning("[平仓证据] 归档失败（不影响交易）: %s", exc)
        return False


def finalize_mechanical_position_close(
    *,
    factor_row: dict,
    curr_pos: dict,
    trackers: dict,
    keys_before: set,
    trackers_before: dict,
    exit_cause: str,
    timestamp_full: str,
    build_close_evidence_fn,
    append_close_evidence_fn,
) -> bool:
    """Record close evidence, close TraceStore lifecycle, and release reservation on mechanical exit.

    Handles both pre-existing trackers (removed from ``keys_before``) and same-cycle
    open+close trackers stashed on ``factor_row["_active_tracker_ref"]``.
    """
    removed = [k for k in keys_before if k not in trackers]
    pos_key = None
    tr_closed = None
    if len(removed) == 1:
        pos_key = removed[0]
        tr_closed = trackers_before.get(pos_key) or {}
    else:
        ref = factor_row.pop("_active_tracker_ref", None) if isinstance(factor_row, dict) else None
        if isinstance(ref, tuple) and len(ref) == 2 and ref[0] not in trackers and isinstance(ref[1], dict):
            pos_key, tr_closed = ref[0], ref[1]
    if not pos_key or not isinstance(tr_closed, dict):
        return False

    ev_closed = build_close_evidence_fn(
        tracker=tr_closed,
        position_key=pos_key,
        exit_cause=exit_cause,
        closed_at=timestamp_full,
    )
    append_close_evidence_fn(ev_closed)
    if tr_closed.get("position_uid"):
        try:
            from astra_backend.trace_store import get_trace_store

            ev_cd = ev_closed if isinstance(ev_closed, dict) else {}
            get_trace_store().close_position_lifecycle(
                tr_closed["position_uid"],
                close_cause=str(ev_cd.get("exit_cause") or exit_cause or "closed"),
                close_reason=str(exit_cause or ev_cd.get("exit_cause_raw") or ""),
                close_px=float(factor_row.get("price") or 0.0) or None,
                net_pnl=(
                    float(curr_pos.get("upl"))
                    if isinstance(curr_pos, dict) and curr_pos.get("upl") is not None
                    else None
                ),
                mfe_r=ev_cd.get("mfe_r"),
                mae_r=ev_cd.get("mae_r"),
                hwm=tr_closed.get("highWaterMark"),
                lwm=tr_closed.get("lowWaterMark"),
                exit_slippage_bps=ev_cd.get("exit_slippage_bps"),
            )
        except Exception as trace_exc:
            _logger.warning("Failed to close trace lifecycle on position exit: %s", trace_exc)
    try:
        from astra_backend.risk_reservation import release_closed_position_reservation

        inst_id = str(tr_closed.get("instId") or factor_row.get("instId") or "")
        side = _resolve_side(tr_closed)
        if inst_id:
            release_closed_position_reservation(inst_id, "" if side == "unknown" else side)
    except Exception as res_exc:
        _logger.warning("Failed to release reservation on mechanical exit: %s", res_exc)
    return True
