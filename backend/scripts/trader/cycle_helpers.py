"""Cycle archival, shadow step wiring, diagnostics formatting, event wakeup, and cadence throttle.

Extracted from ``scripts/ai_factor_trader.py`` with runtime dependencies injected at call time.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, Optional

from astra_backend.config import env_str
from astra_backend.execution.profit_guard import merge_watchdog_guard
from astra_backend.logging_setup import get_stdout_logger
from scripts.trader.trigger_scanner import scan_factor_triggers

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def archive_snapshot_and_shadow_eval(
    all_factors,
    brain_cache,
    timestamp_full: str = "",
    *,
    data_dir: str,
    environment_mode: str,
    active_venue: str,
    db_path: Optional[str] = None,
    shadow_log_path: Optional[str] = None,
    shadow_enabled: bool = False,
) -> dict:
    """Fail-soft point-in-time market snapshot archival and Layer-3 shadow evaluation."""
    summary = {"archived": 0, "shadow_logged": 0}
    try:
        factors_list = [f for f in (all_factors or []) if isinstance(f, dict) and f.get("instId")]
        if not factors_list:
            return summary
        from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse
        from scripts import risk_constants as rc
        from scripts.backtest.shadow_entries import build_entry_comparison

        ts_ms = int(time.time() * 1000)
        target_db = Path(db_path) if db_path else (Path(data_dir) / "candle_warehouse.db")
        wh = MarketReplayWarehouse(target_db)
        cache = brain_cache if isinstance(brain_cache, dict) else {}
        comparisons = {}
        for f in factors_list:
            inst_id = str(f.get("instId") or "")
            if not inst_id:
                continue
            evidence = cache.get(inst_id) or {}
            model = evidence.get("decision") or evidence
            context = evidence.get("market_context") or {}
            model_anchors = context.get("structural_anchors")
            anchors = model_anchors or f.get("structural_anchors")
            regime = context.get("market_regime") or f.get("market_regime") or f.get("regime")
            comparison = None
            if model.get("action") in {"BUY_LONG", "SELL_SHORT"}:
                comparison = build_entry_comparison(
                    model, model_anchors or {}, price=context.get("price"), min_rr=rc.MIN_RISK_REWARD_RATIO,
                    min_stop_atr=rc.minimum_stop_loss_atr_multiplier(),
                    atr=max(float(context.get("atr") or 0), float(f.get("atr") or 0),
                            float(f.get("atr_1h") or 0)),
                    atr_floor_ratio=rc.effective_atr_floor_ratio(f.get("tier")),
                    precision=f.get("precision", 6), market_regime=regime,
                )
            comparisons[inst_id] = comparison
            compact_payload = {
                "timestamp": timestamp_full,
                "environment": environment_mode,
                "price": f.get("price"),
                "bidPx": f.get("bidPx"),
                "askPx": f.get("askPx"),
                "atr": f.get("atr"),
                "regime": regime,
                "fundingRate": f.get("fundingRate"),
                "oiChange24hPct": f.get("oiChange24hPct"),
                "structural_anchors": anchors,
                "structure_source": "model_input" if model_anchors else "factor" if anchors else None,
                "relative_strength": context.get("relative_strength") or f.get("relative_strength"),
                "brain_decision": cache.get(inst_id),
                "entry_comparison": comparison,
            }
            wh.save_market_snapshot(ts_ms, inst_id, compact_payload)
            closed = f.get("range_bars_15m")
            if closed:
                wh.ingest_candles(active_venue, inst_id, "15m", closed)
            summary["archived"] += 1

        if shadow_enabled:
            log_path = shadow_log_path or os.path.join(data_dir, "shadow_eval_log.jsonl")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            entries = []
            for f in factors_list:
                inst_id = str(f.get("instId") or "")
                dec = cache.get(inst_id) if isinstance(cache.get(inst_id), dict) else {}
                model = dec.get("decision") or dec
                entries.append({
                    "ts_ms": ts_ms,
                    "environment": environment_mode,
                    "timestamp": timestamp_full,
                    "instId": inst_id,
                    "price": f.get("price"),
                    "regime": (dec.get("market_context") or {}).get("market_regime")
                    or f.get("market_regime") or f.get("regime"),
                    "brain_action": model.get("action", "WAIT"),
                    "brain_confidence": model.get("confidence", 0),
                    "baseline_score": f.get("score"),
                    "entry_comparison": comparisons.get(inst_id),
                })
            with open(log_path, "a", encoding="utf-8") as fh:
                for row in entries:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    summary["shadow_logged"] += 1
        try:
            from astra_backend.shadow_runner import step_shadow_for_account
            from astra_backend.strategy_workbench import account_key
            from scripts.trader.sizing import resolve_account_equity_usdt

            _live_eq = resolve_account_equity_usdt(0.0, all_factors=factors_list)
            shadow_step = step_shadow_for_account(
                account_key(),
                all_factors=factors_list,
                live_brain_cache=cache,
                live_equity_usdt=_live_eq if _live_eq > 0 else None,
                as_of_ms=ts_ms,
            )
            if shadow_step is not None:
                summary["shadow_runner"] = shadow_step
        except Exception as shadow_exc:
            _out_log.warning("[ShadowRunner] fail-soft skip: %s", shadow_exc)
        try:
            from astra_backend.attribution.live_forward import step_live_forward_ledger
            from astra_backend.strategy_workbench import account_key as _live_acct_key

            live_fwd = step_live_forward_ledger(_live_acct_key(), all_factors=factors_list, now_ms=ts_ms)
            if live_fwd is not None:
                summary["live_forward_ai_attribution"] = live_fwd
        except Exception as live_fwd_exc:
            _out_log.warning("[LiveForwardAI] fail-soft skip: %s", live_fwd_exc)
    except Exception as exc:
        _out_log.warning("[SnapshotWarehouse] fail-soft skip: %s", exc)
    return summary


def clean_diagnostic_reason(reason: str) -> str:
    """清洗观望原因文本，去除尾部重复冗余的'观望'词缀及标点符号。"""
    if not reason:
        return ""
    r = str(reason).strip()
    redundant_suffixes = (
        "，观望", "。观望", "；观望", "、观望",
        "故观望", "保持观望", "暂观望", "，保持观望",
        "观望", "保持等待", "等待",
    )
    for sfx in redundant_suffixes:
        if r.endswith(sfx):
            r = r[:-len(sfx)].rstrip("，。；、 ")
            break
    return r


def format_entry_diagnostics(diag) -> str:
    """把 `entry_execution.ENTRY_DIAGNOSTICS` 渲染成清晰优雅的日志文本。"""
    parts = []
    for d in diag:
        source = str(d.get("source") or "model")
        name = str(d.get("name") or "?")
        reason = clean_diagnostic_reason(d.get("reason") or "")
        if source == "model":
            conf = f"{float(d.get('confidence') or 0.0):.0f}%"
            parts.append(f"{name} [模型 {conf}]: {reason}")
        elif source == "gate":
            parts.append(f"{name} [风控拦截]: {reason}")
        else:
            parts.append(f"{name} [未作答]: {reason or '无新鲜决策，兜底观望'}")
    return " | ".join(parts)


def evaluate_event_wakeup(
    all_factors,
    all_positions,
    trackers,
    *,
    data_dir: str,
    atomic_write_json_fn: Callable[[str, Any], None],
    strategy=None,
    default_enabled: bool = False,
):
    """在决策周期节流槽内运行确定性事件扫描，命中高优先级事件则突破节流唤醒主脑。"""
    wp = (
        strategy.get("wakeup_policy")
        if isinstance(strategy, dict) and isinstance(strategy.get("wakeup_policy"), dict)
        else {}
    )
    if wp.get("enabled") is False:
        return False, []
    if wp.get("enabled") is not True and not default_enabled:
        return False, []

    state_path = os.path.join(data_dir, "trigger_scanner_state.json")
    prev_state: Dict[str, Any] = {}
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                prev_state = loaded
        except Exception:
            prev_state = {}
    watch_path = os.path.join(data_dir, "reversal_watch.json")
    if os.path.exists(watch_path):
        try:
            with open(watch_path, "r", encoding="utf-8") as wfh:
                w_data = json.load(wfh)
            now_s = time.time()
            active_w = []
            items = list(w_data.values()) if isinstance(w_data, dict) else (w_data if isinstance(w_data, list) else [])
            for row in items:
                if not isinstance(row, dict) or row.get("reeval_done"):
                    continue
                w_ts = float(row.get("ts") or 0.0)
                w_ttl = float(row.get("ttl_s") or 1800.0)
                if w_ts > 0 and 0.0 <= (now_s - w_ts) <= w_ttl:
                    active_w.append(row)
            if active_w:
                prev_state = dict(prev_state)
                prev_state["reversal_watch"] = active_w
        except Exception as watch_exc:
            _logger.warning("Failed to read reversal_watch.json in event wakeup: %s", watch_exc)
    raw_cd = wp.get("cooldown_seconds") if wp.get("cooldown_seconds") is not None else wp.get("cooldown_s")
    scan_kwargs: Dict[str, Any] = {
        "active_positions": all_positions,
        "trackers": trackers,
        "prev_state": prev_state,
    }
    if raw_cd is not None:
        try:
            scan_kwargs["cooldown_s"] = float(raw_cd)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    # P0-11: prefer fresh factor_library_snapshot.json (contains full tier dicts & composite_alpha_score)
    # over raw all_factors, merging live prices/range_bars from all_factors when present.
    scan_snapshot: Dict[str, Any] = {"instruments": all_factors or []}
    snap_path = os.path.join(data_dir, "factor_library_snapshot.json")
    if os.path.exists(snap_path):
        try:
            snap_age = time.time() - os.path.getmtime(snap_path)
            if 0.0 <= snap_age <= 180.0:
                with open(snap_path, "r", encoding="utf-8") as sfh:
                    snap_data = json.load(sfh)
                if isinstance(snap_data, dict) and isinstance(snap_data.get("instruments"), list) and snap_data["instruments"]:
                    live_by_id = {
                        str(item.get("instId")): item
                        for item in (all_factors or ())
                        if isinstance(item, dict) and item.get("instId")
                    }
                    merged_items = []
                    for s_item in snap_data["instruments"]:
                        if not isinstance(s_item, dict):
                            continue
                        iid = str(s_item.get("instId") or "")
                        live_item = live_by_id.get(iid)
                        if isinstance(live_item, dict):
                            merged = {**live_item, **s_item}
                            if live_item.get("price"):
                                merged["price"] = live_item["price"]
                            merged_items.append(merged)
                        else:
                            merged_items.append(s_item)
                    if merged_items:
                        scan_snapshot = {**snap_data, "instruments": merged_items}
        except Exception as snap_exc:
            _logger.debug("Event wakeup snapshot load skipped, falling back to all_factors: %s", snap_exc)
    res = scan_factor_triggers(scan_snapshot, **scan_kwargs)
    try:
        atomic_write_json_fn(state_path, res.get("state") or {})
    except Exception as state_exc:
        _logger.warning("Failed to persist trigger_scanner_state.json: %s", state_exc)
    return bool(res.get("should_wake")), list(res.get("triggers") or [])


def should_throttle_ai_cadence(now_bj=None, *, cadence_minutes=None, interval_minutes: int = 0):
    """AI 决策周期节流判定（ASTRA_AI_DECISION_INTERVAL_MINUTES>=30 时非触发窗口降级为 manage_only）。"""
    if env_str("ASTRA_SESSION_FORCE") == "1":
        return False, ""
    interval = cadence_minutes if cadence_minutes is not None else interval_minutes
    if interval < 30:
        return False, ""
    if now_bj is None:
        from astra_backend.time_utils import get_business_timezone, get_business_timezone_name
        now_bj = datetime.datetime.now(get_business_timezone())
        tz_tag = get_business_timezone_name()
    else:
        tz_tag = str(getattr(now_bj.tzinfo, "key", None) or now_bj.tzname() or "UTC")
    mins_since_day = int(now_bj.hour) * 60 + int(now_bj.minute)
    if (mins_since_day % interval) >= 15:
        return True, (
            f"[决策周期节流] ASTRA_AI_DECISION_INTERVAL_MINUTES={interval}m "
            f"(当前 {now_bj.strftime('%H:%M')} {tz_tag}) -> manage_only"
            "（本轮跳过 AI 推演与新开仓，仅执行机械止损/移动止盈/云端保护）"
        )
    return False, ""


def is_reduce_only_order(order: dict) -> bool:
    return str(order.get("reduceOnly", "false")).lower() in {"true", "1", "yes"}


def merge_disk_tracker_protection_state(trackers: Dict[str, Any], load_trackers_fn: Any) -> None:
    """Merge watchdog-updated protection metadata from disk into in-memory trackers under lock."""
    if not isinstance(trackers, dict) or not callable(load_trackers_fn):
        return
    try:
        disk_tr = load_trackers_fn()
        if isinstance(disk_tr, dict):
            for tk, tv in disk_tr.items():
                if isinstance(tv, dict) and tk in trackers and isinstance(trackers[tk], dict):
                    merge_watchdog_guard(trackers[tk], tv)
                    for mk in ("leg_algo_ids", "leg_stale_ids", "cloudProtection", "_renew_cancel_pending"):
                        if mk in tv:
                            trackers[tk][mk] = tv[mk]
    except Exception as exc:
        _logger.debug("Tracker disk merge skipped: %s", exc)


def infer_order_pos_side(order: dict) -> str:
    pos_side = str(order.get("posSide", "net")).lower()
    if pos_side in {"long", "short"}:
        return pos_side
    side = str(order.get("side", "")).lower()
    return "long" if side == "buy" else ("short" if side == "sell" else "")


def build_refreshed_pos_dict(refreshed_positions, all_factors, trackers):
    """构建持仓管理上下文，补齐 OKX 实时仓位缺失的 ATR 与跟踪止损价。"""
    factors_by_id = {
        item.get("instId"): item
        for item in (all_factors or [])
        if isinstance(item, dict) and item.get("instId")
    }
    trackers = trackers or {}
    out = {}
    for p in refreshed_positions:
        if abs(float(p.get("pos", 0) or 0)) <= 1e-12:
            continue
        pid = p.get("instId")
        enriched = dict(p)
        pf = factors_by_id.get(pid) or {}
        if pf:
            if not float(enriched.get("atr_1h") or 0):
                enriched["atr_1h"] = float(pf.get("atr_1h") or pf.get("atr") or 0.0)
            if not float(enriched.get("atr") or 0):
                enriched["atr"] = float(pf.get("atr") or pf.get("atr_1h") or 0.0)
        _ps_raw = str(p.get("posSide", "net") or "").lower()
        pside = _ps_raw if _ps_raw in ("long", "short") else str(p.get("side") or "").lower()
        if pside not in ("long", "short"):
            pside = "long" if float(p.get("pos", 0) or 0) >= 0 else "short"
        ptr = trackers.get(f"{pid}_{pside}")
        if isinstance(ptr, dict):
            if not float(enriched.get("trailingStopPx") or 0):
                enriched["trailingStopPx"] = float(ptr.get("trailingStopPx") or 0.0)
            for ptr_k in ("playbook", "entry_playbook", "invalidation_rule", "expected_horizon_hours", "entryTs", "initialStopPx", "atr_4h", "thesis_card"):
                if ptr.get(ptr_k) is not None and enriched.get(ptr_k) is None:
                    enriched[ptr_k] = ptr[ptr_k]
        out[pid] = enriched
    return out
