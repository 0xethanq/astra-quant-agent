"""Closed-trade loading and signal_journal snapshot join for ``self_improvement_engine.py``."""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List, Optional

from astra_backend.time_utils import parse_instant
from scripts.evolution.observability import (
    _parse_bj,
    classify_snapshot_observability,
    prune_snapshot,
)


def load_signal_journal_impl(
    *,
    data_dir: str,
    log_msg_fn: Callable[[str], None],
) -> Dict[str, List[Dict[str, Any]]]:
    """Read opening-time quantitative snapshots grouped by instrument."""
    journal_file = os.path.join(data_dir, "signal_journal.json")
    by_inst: Dict[str, List[Dict[str, Any]]] = {}
    if not os.path.exists(journal_file):
        return by_inst
    try:
        with open(journal_file, "r", encoding="utf-8") as f:
            for rec in json.load(f):
                inst = str(rec.get("name") or rec.get("inst") or "")
                if inst:
                    by_inst.setdefault(inst, []).append(rec)
    except Exception as e:
        log_msg_fn(f"读取 signal_journal 异常: {e}")
    return by_inst


def match_snapshot_impl(
    journal_by_inst: Dict[str, List[Dict[str, Any]]],
    inst: str,
    open_time: Any,
    side: Any = None,
    *,
    side_aliases: Dict[str, str],
    max_stale_seconds: float,
    max_post_fill_lag_seconds: float,
) -> Any:
    """Match an opening snapshot within ``[open_dt - 6h, open_dt + 20min]`` and matching side."""
    candidates = journal_by_inst.get(inst) or []
    open_dt = _parse_bj(open_time)
    if not candidates or open_dt is None:
        return None
    wanted_side = side_aliases.get(str(side or "").strip())
    best_diff: Optional[float] = None
    best_rec: Optional[Dict[str, Any]] = None
    for rec in candidates:
        rec_side = side_aliases.get(str(rec.get("side") or "").strip())
        if wanted_side and rec_side and rec_side != wanted_side:
            continue
        rec_dt = _parse_bj(rec.get("entryTime"))
        if rec_dt is None:
            continue
        delta_sec = (rec_dt - open_dt).total_seconds()
        if delta_sec < -max_stale_seconds or delta_sec > max_post_fill_lag_seconds:
            continue
        abs_diff = abs(delta_sec)
        if best_diff is None or abs_diff < best_diff:
            best_diff, best_rec = abs_diff, rec
    return (best_rec or {}).get("snapshot")


def load_closed_trades_impl(
    start_time_override: Optional[str] = None,
    *,
    data_dir: str,
    ledger_json_file: str,
    target_instruments: List[str],
    load_signal_journal_fn: Callable[[], Dict[str, List[Dict[str, Any]]]],
    match_snapshot_fn: Callable[..., Any],
    log_msg_fn: Callable[[str], None],
    logger: Any,
) -> List[Dict[str, Any]]:
    """Load closed venue-filtered ledger rows within the active evolution window and join snapshots."""
    account_init_file = os.path.join(data_dir, "account_initial_state.json")
    from astra_backend.config import load_trading_env

    reset_time_str = "1970-01-01 00:00:00"
    evo_start_str = str(load_trading_env()["evolution_start_time"])
    if os.path.exists(account_init_file):
        try:
            with open(account_init_file, "r", encoding="utf-8") as f:
                acc_init = json.load(f)
                reset_time_str = str(acc_init.get("reset_time") or "1970-01-01 00:00:00")
                if not evo_start_str:
                    evo_start_str = str(acc_init.get("evolution_start_time") or "").strip()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.debug("Failed to read evolution start time from initial state: %s", exc)

    _reset_dt = parse_instant(reset_time_str)
    _floor_dt = parse_instant("2026-01-01 00:00:00")
    _reset_after_floor = (
        (_reset_dt > _floor_dt)
        if (_reset_dt is not None and _floor_dt is not None)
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

    journal_by_inst = load_signal_journal_fn()
    closed_trades: List[Dict[str, Any]] = []
    if os.path.exists(ledger_json_file):
        try:
            with open(ledger_json_file, "r", encoding="utf-8") as f:
                t_list = json.load(f)
                for t in t_list:
                    if t.get("status") == "holding":
                        continue

                    venue = str(t.get("venue") or t.get("exchange") or expected_venue).lower()
                    if venue != expected_venue:
                        continue

                    c_time = str(t.get("close_time") or t.get("time") or "")
                    o_time = str(t.get("open_time") or "")
                    check_time = c_time or o_time
                    _check_dt = parse_instant(check_time)
                    if _check_dt is not None and _eff_dt is not None:
                        if _check_dt < _eff_dt:
                            continue
                    elif check_time and check_time < effective_start:
                        continue

                    inst = str(t.get("inst") or t.get("name") or "OTHER")
                    if inst not in target_instruments:
                        continue
                    pnl = float(t.get("pnl", 0.0) or 0.0)
                    gross = float(t.get("gross_pnl", pnl) or pnl)
                    fee = abs(float(t.get("fee", 0.0) or 0.0))
                    strat = str(t.get("strategy") or "⚡ 趋势")
                    if strat == "⚡ 阻力高空":
                        strat = "⚡ 阻力抛压空"
                    reason = str(t.get("exit_reason") or t.get("remark") or "")

                    raw_side = str(t.get("side") or t.get("direction") or "")
                    snap = (
                        t.get("entry_snapshot")
                        or t.get("signal_snapshot")
                        or match_snapshot_fn(journal_by_inst, inst, t.get("open_time"), raw_side)
                    )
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

                    closed_trades.append(
                        {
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
                        }
                    )
        except Exception as e:
            log_msg_fn(f"读取交易台账异常: {e}")

    return closed_trades
