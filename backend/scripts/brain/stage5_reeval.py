"""Stage 5 lightweight post-close re-evaluation for same-cycle reversal opportunities."""
from __future__ import annotations

import json
import logging
import os

_logger = logging.getLogger(__name__)
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from scripts.brain.portfolio_v2 import (
    PORTFOLIO_PLAN_V2_JSON_SCHEMA,
    PORTFOLIO_V2_SCHEMA_VERSION,
    build_v2_system_addendum,
    validate_and_normalize_portfolio_plan_v2,
)
from scripts.brain.snapshot_builder import build_canonical_market_snapshot

__all__ = [
    "load_fresh_reversal_watches",
    "mark_reversal_watches_done",
    "run_stage5_reversal_reeval",
]


def _atomic_write_json(path: str, payload: Any) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + "-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        raise


def load_fresh_reversal_watches(
    watch_path: str,
    *,
    real_pos_dict: Optional[Dict[str, Any]] = None,
    pending_inst_ids: Optional[Iterable[str]] = None,
    now_s: Optional[float] = None,
    max_age_s: float = 120.0,
) -> List[Dict[str, Any]]:
    """Return unconsumed, fresh reversal_watch entries whose positions are now confirmed flat."""
    if not watch_path or not os.path.exists(watch_path):
        return []
    try:
        with open(watch_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return []
    rows = (
        list(raw.values())
        if isinstance(raw, dict)
        else (raw if isinstance(raw, list) else [])
    )
    now = float(now_s if now_s is not None else time.time())
    pos_keys = set((real_pos_dict or {}).keys())
    pend_keys = set(pending_inst_ids or ())
    out: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("reeval_done"):
            continue
        iid = str(row.get("instId") or "").strip()
        if not iid or iid in pos_keys or iid in pend_keys:
            continue
        ts_val = float(row.get("ts") or 0.0)
        ttl_s = min(float(max_age_s), float(row.get("ttl_s") or max_age_s))
        if ts_val <= 0 or not (0.0 <= (now - ts_val) <= ttl_s):
            continue
        out.append(dict(row))
    return out


def mark_reversal_watches_done(watch_path: str, inst_ids: Iterable[str]) -> None:
    """Mark consumed watch rows as `reeval_done=True` so Stage 5 never loops."""
    targets = {str(x) for x in (inst_ids or ()) if x}
    if not targets or not watch_path or not os.path.exists(watch_path):
        return
    try:
        with open(watch_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return
    changed = False
    if isinstance(raw, dict):
        for k in targets:
            if isinstance(raw.get(k), dict) and not raw[k].get("reeval_done"):
                raw[k]["reeval_done"] = True
                changed = True
    elif isinstance(raw, list):
        for row in raw:
            if isinstance(row, dict) and str(row.get("instId") or "") in targets:
                if not row.get("reeval_done"):
                    row["reeval_done"] = True
                    changed = True
    if changed:
        try:
            _atomic_write_json(watch_path, raw)
        except Exception as exc:
            _logger.warning("Failed to mark stage5 reversal watches done: %s", exc)


def _strip_json(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    if txt.startswith("```json"):
        txt = txt[7:]
    elif txt.startswith("```"):
        txt = txt[3:]
    if txt.endswith("```"):
        txt = txt[:-3]
    return txt.strip()


def _default_llm_call(messages: List[Dict[str, str]], strategy: Optional[Dict[str, Any]]) -> str:
    from astra_backend.llm_manager import execute_llm_request
    from astra_backend.strategy_workbench import resolve_strategy_model

    if strategy and strategy.get("model_binding"):
        rt = resolve_strategy_model(strategy)
        allow_fallback = False
    else:
        from astra_backend.llm_manager import get_active_llm_runtime

        rt = get_active_llm_runtime()
        allow_fallback = True
    is_v3_veto = bool(strategy and str(strategy.get("mode") or "") == "candidate_portfolio_v3")
    resp_fmt: Dict[str, Any] = (
        {"type": "json_object"}
        if is_v3_veto
        else {
            "type": "json_schema",
            "json_schema": {
                "name": "portfolio_plan_v2",
                "strict": False,
                "schema": PORTFOLIO_PLAN_V2_JSON_SCHEMA,
            },
        }
    )
    content, _, _, _ = execute_llm_request(
        messages=messages,
        model=rt["model"],
        base_url=rt.get("base_url", ""),
        api_key=rt["api_key"],
        api_format=rt.get("api_format", "openai_chat"),
        reasoning_effort=rt.get("reasoning_effort", "low"),
        temperature=0.1,
        response_format=resp_fmt,
        timeout=min(45, int(rt.get("thinking_timeout") or 45)),
        allow_fallback=allow_fallback and not is_v3_veto,
    )
    return content


def run_stage5_reversal_reeval(
    *,
    watched_items: Sequence[Dict[str, Any]],
    all_factors: Sequence[Dict[str, Any]],
    active_positions: Optional[Sequence[Dict[str, Any]]] = None,
    pending_orders: Sequence[Dict[str, Any]] = (),
    usdt_available: Optional[float] = None,
    strategy: Optional[Dict[str, Any]] = None,
    cycle_id: str = "",
    watch_path: str = "",
    llm_request_fn: Optional[Callable[[List[Dict[str, str]], Optional[Dict[str, Any]]], str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Run one focused PortfolioPlanV2 re-eval over newly flattened reversal_watch symbols."""
    from astra_backend.brain.shared_signal import get_shared_signal_config, is_subscriber_active

    watched = [w for w in (watched_items or ()) if isinstance(w, dict) and w.get("instId")]
    if not watched:
        return {}
    if is_subscriber_active(get_shared_signal_config()):
        if watch_path:
            mark_reversal_watches_done(watch_path, [str(w["instId"]) for w in watched])
        _logger.info("Stage 5 reversal re-eval skipped in shared_signal subscriber mode")
        return {}

    watched_ids = [str(w["instId"]) for w in watched]
    watched_set = set(watched_ids)
    sub_packages = []
    for f in (all_factors or ()):
        if not isinstance(f, dict) or str(f.get("instId") or "") not in watched_set:
            continue
        pkg = {"funding_rate_unit": "fraction", **f} if (strategy or {}).get("mode") == "candidate_portfolio_v3" else dict(f)
        if not pkg.get("data_quality"):
            pkg["data_quality"] = "valid" if pkg.get("market_data_valid", True) and float(pkg.get("price") or 0) > 0 else "invalid"
        if not pkg.get("macro_4h"):
            tm = pkg.get("trend_momentum") if isinstance(pkg.get("trend_momentum"), dict) else {}
            m4 = str(tm.get("macro_4h_regime") or pkg.get("trend_4h") or "").upper()
            if "BULL" in m4:
                pkg["macro_4h"] = "4H_MACRO_BULL (大级别多头通道)"
            elif "BEAR" in m4:
                pkg["macro_4h"] = "4H_MACRO_BEAR (大级别空头承压)"
            elif "RANGE" in m4:
                pkg["macro_4h"] = "4H_MACRO_RANGE (大级别区间震荡)"
        sub_packages.append(pkg)
    if not sub_packages:
        if watch_path:
            mark_reversal_watches_done(watch_path, watched_ids)
        return {}

    _strat_mode = str((strategy or {}).get("mode") or "").strip().lower() if isinstance(strategy, dict) else ""
    if _strat_mode in {"candidate_portfolio_v3", "quant_pure"}:
        return _run_stage5_v3_reeval(
            watched_ids=watched_ids,
            sub_packages=sub_packages,
            universe=all_factors,
            pending_orders=pending_orders,
            active_positions=list(active_positions or ()),
            usdt_available=usdt_available,
            strategy=strategy,
            strategy_mode=_strat_mode,
            cycle_id=cycle_id,
            watch_path=watch_path,
            llm_request_fn=llm_request_fn,
        )

    snap = build_canonical_market_snapshot(
        packages=sub_packages,
        active_positions=list(active_positions or ()),
        usdt_available=usdt_available,
        strategy_version_id=strategy.get("id") if isinstance(strategy, dict) else None,
        trigger_type="stage5_reversal_reeval",
    )
    watch_summary = [
        {
            "instId": w.get("instId"),
            "closed_side": w.get("closed_side"),
            "invalidation_triggered": bool(w.get("invalidation_triggered")),
            "reason": str(w.get("reason") or "")[:120],
        }
        for w in watched
    ]
    sys_prompt = (
        "你是 AstraQuant Stage 5 盘中平仓后反转重评裁决器。"
        "旧仓位已由交易所确认完全平仓，账户已刷新真实余额与空仓状态。"
        "仅当明确存在高确定性反转或新方向机会时才给出 BUY_LONG / SELL_SHORT；"
        "否则保持 WAIT，严禁情绪化报复性反手。"
        + build_v2_system_addendum()
    )
    user_prompt = json.dumps(
        {
            "stage": "stage5_post_close_reeval",
            "cycle_id": cycle_id,
            "watched_closes": watch_summary,
            "usdt_available": usdt_available,
            "canonical_snapshot": snap,
        },
        ensure_ascii=False,
    )
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]

    try:
        caller = llm_request_fn or _default_llm_call
        raw_content = caller(messages, strategy)
        parsed = json.loads(_strip_json(raw_content))
        if not isinstance(parsed, dict) or parsed.get("schema_version") != PORTFOLIO_V2_SCHEMA_VERSION:
            raise ValueError("Stage 5 requires PortfolioPlanV2")
        import scripts.risk_constants as _rc
        _s5_min_lev = max(1, int(round(float(_rc.MIN_LEVERAGE or 1))))
        _s5_max_lev = max(_s5_min_lev, int(round(float(_rc.MAX_LEVERAGE or 5))))
        _s5_min_rr = round(min(1.2, max(1.0, float(_rc.MIN_RISK_REWARD_RATIO or 1.2))), 2)
        norm, errors = validate_and_normalize_portfolio_plan_v2(
            parsed,
            packages=sub_packages,
            active_inst_ids=set(),
            usdt_available=usdt_available,
            min_leverage=_s5_min_lev,
            max_leverage=_s5_max_lev,
            min_net_rr=_s5_min_rr,
            strict_v2=True,
        )
        if errors:
            raise ValueError("; ".join(errors[:3]))
    except Exception as exc:
        from astra_backend.logging_setup import get_stdout_logger

        get_stdout_logger(__name__).warning("[Stage 5 Re-eval] warn skipped: %s", exc)
        if watch_path:
            mark_reversal_watches_done(watch_path, watched_ids)
        return {}

    if watch_path:
        mark_reversal_watches_done(watch_path, watched_ids)

    from astra_backend.direction_review.guard import (
        annotate_and_apply_direction_guard,
        direction_pause_enabled,
        pullback_breadth_no_ioc_enabled,
    )
    if direction_pause_enabled() or pullback_breadth_no_ioc_enabled():
        _dr_venue, _dr_acct, _dr_env = "", "", ""
        try:
            from scripts.okx_runtime import current_environment
            _cur_env = current_environment()
            _dr_venue = str(getattr(_cur_env, "venue", None) or "")
            _dr_acct = str(getattr(_cur_env, "identity", None) or "")
            _dr_env = str(getattr(_cur_env, "mode", None) or "")
        except Exception as exc:
            _logger.debug("Stage 5 direction guard env lookup fallback: %s", exc)
        _now_ms = int(time.time() * 1000)
        annotate_and_apply_direction_guard(
            plan=norm,
            packages=all_factors or sub_packages,
            venue=_dr_venue,
            account_key=_dr_acct,
            environment=_dr_env,
            strategy_version_id=str((strategy or {}).get("id") or ""),
            as_of_ms=_now_ms,
            completed_ms=_now_ms,
        )

    decisions = norm.get("decisions") if isinstance(norm.get("decisions"), dict) else {}
    pkg_by_iid = {str(p.get("instId") or ""): p for p in sub_packages}
    now_ts = int(time.time())
    out: Dict[str, Dict[str, Any]] = {}
    for iid in watched_ids:
        dec = decisions.get(iid)
        if not isinstance(dec, dict):
            continue
        act = str(dec.get("action") or "WAIT").upper()
        if act not in ("BUY_LONG", "SELL_SHORT"):
            continue
        try:
            from scripts.order_risk import validate_quote_geometry_and_rr

            ep = float(dec.get("entry_price") or dec.get("limit_price") or 0.0)
            tp = float(dec.get("take_profit_price") or dec.get("take_profit") or 0.0)
            sl = float(dec.get("stop_loss_price") or dec.get("stop_loss") or 0.0)
            conf = float(dec.get("calibrated_confidence") or dec.get("confidence") or 0.0)
            if ep <= 0 or tp <= 0 or sl <= 0:
                continue
            pkg = pkg_by_iid.get(iid, {})
            if pkg.get("data_quality") != "valid":
                continue
            ok_geo, _rej, _ = validate_quote_geometry_and_rr(act, ep, tp, sl, confidence=conf)
            if not ok_geo:
                continue
        except Exception as exc:
            _logger.debug("Skipped invalid stage5 reeval quote for %s: %s", iid, exc)
            continue
        dec_copy = dict(dec)
        dec_copy["schema_version"] = PORTFOLIO_V2_SCHEMA_VERSION
        dec_copy["strategy_mode"] = PORTFOLIO_V2_SCHEMA_VERSION
        dec_copy["stage5_reeval"] = True
        if cycle_id:
            dec_copy["cycle_id"] = cycle_id
        if isinstance(strategy, dict):
            dec_copy["strategy_version"] = strategy.get("id")
            dec_copy["strategy_exit_policy"] = strategy.get("exit_policy")
            if strategy.get("position_handoff"):
                dec_copy["position_handoff"] = strategy.get("position_handoff")
            if strategy.get("counter_4h_policy"):
                dec_copy["counter_4h_policy"] = strategy.get("counter_4h_policy")
        out[iid] = {
            "decision": dec_copy,
            "thought_process": {"stage5_reeval": True, "macro": norm.get("macro_assessment", "")},
            "timestamp": now_ts,
        }
    return out


def _run_stage5_v3_reeval(
    *,
    watched_ids: List[str],
    sub_packages: List[Dict[str, Any]],
    universe: Sequence[Dict[str, Any]],
    pending_orders: Sequence[Dict[str, Any]],
    active_positions: List[Dict[str, Any]],
    usdt_available: float,
    strategy: Dict[str, Any],
    strategy_mode: str,
    cycle_id: str,
    watch_path: Optional[str],
    llm_request_fn: Optional[Callable[[List[Dict[str, str]], Optional[Dict[str, Any]]], str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Run deterministic V3 / quant_pure Stage-5 post-close re-evaluation without forcing V2 LLM."""
    try:
        from astra_backend.playbook_registry import effective_playbook_policy
        from astra_backend import risk_config as _risk_config
        from astra_backend.strategy_workbench_risk import build_portfolio_risk_dict, resolve_version_risk_dict
        from scripts.brain.portfolio_allocator import allocate_portfolio_v3, build_reversal_bundle
        from scripts.brain.veto import (
            build_v3_veto_prompts,
            extract_v3_custom_instruction,
            parse_v3_veto_response,
            uses_v3_council,
        )
        from scripts.trader.sizing import resolve_account_equity_usdt

        now_ms = int(time.time() * 1000)
        now_ts = now_ms // 1000
        base_risk = build_portfolio_risk_dict(
            _risk_config.current_values(),
            universe_size=max(1, len(universe)),
        )
        risk, _risk_ratio_override = resolve_version_risk_dict(
            base_risk, strategy, universe_size=max(1, len(universe))
        )
        if _risk_ratio_override is not None:
            risk["risk_ratio"] = _risk_ratio_override
        pb_policy = effective_playbook_policy(strategy)
        bundle = build_reversal_bundle(
            sub_packages, universe,
            rules=strategy.get("rules"),
            min_net_rr=max(0.5, float(risk.get("min_rr") or 1.6)),
            max_gross_rr=max(0.5, float(risk.get("max_rr") or 2.8)) or 2.8,
            entry_policy=str(strategy.get("entry_policy") or "original"),
            as_of_ms=now_ms,
            include_range_repricing=bool(strategy.get("include_range_repricing")),
            allow_experimental=bool(strategy.get("allow_experimental_playbooks")),
            open_positions=list(active_positions or ()),
            playbook_policy=pb_policy,
        )
        veto_mode = str(strategy.get("veto_mode") or "llm_veto").strip().lower()
        veto_reviews: Optional[Dict[str, Any]] = None
        if strategy_mode == "candidate_portfolio_v3" and veto_mode != "deterministic" and bundle.candidates:
            v_sys, v_usr = build_v3_veto_prompts(
                bundle.candidates,
                [],
                sub_packages,
                {r.inst_id: r.pos_side for r in bundle.reevals},
                getattr(bundle, "btc_ret_14d_pct", None),
                str(now_ms),
                custom_instruction=extract_v3_custom_instruction(strategy),
            )
            from astra_backend import council_manager

            from astra_backend.strategy_suite import council_for_version

            cfg = council_for_version(strategy, council_manager.load_council_config() or {})
            if uses_v3_council(strategy, cfg):
                parsed_raw, _ = council_manager.execute_council_debate(
                    v_usr, v_sys, timeout=min(45, int(cfg.get("timeout_seconds") or 45)),
                    v3_veto_mode=True,
                    **({"suite_config": cfg} if strategy.get("suite") else {}),
                )
            else:
                caller = llm_request_fn or _default_llm_call
                raw_v = caller([{"role": "system", "content": v_sys}, {"role": "user", "content": v_usr}], strategy)
                parsed_raw = json.loads(_strip_json(raw_v)) if isinstance(raw_v, str) else raw_v
            parsed_v = parse_v3_veto_response(parsed_raw, bundle.candidates, fail_closed=True)
            veto_reviews = dict(parsed_v.get("veto_reviews") or {})

        eq = resolve_account_equity_usdt(float(usdt_available or 0.0), all_factors=universe)
        specs = {str(p.get("instId") or ""): p for p in sub_packages if isinstance(p, dict) and p.get("instId")}
        allocated = allocate_portfolio_v3(
            bundle=bundle,
            packages=sub_packages,
            live_positions=list(active_positions or ()),
            pending_orders=pending_orders,
            equity_usdt=eq,
            free_margin_usdt=float(usdt_available or 0.0),
            risk=risk,
            playbook_policy=pb_policy,
            veto_reviews=veto_reviews,
            strategy_mode=strategy_mode,
            instrument_specs=specs,
            timestamp_ms=now_ms,
        )
    except Exception as exc:
        from astra_backend.logging_setup import get_stdout_logger

        get_stdout_logger(__name__).warning("Stage 5 V3 re-evaluation skipped (%s)", type(exc).__name__)
        if watch_path:
            mark_reversal_watches_done(watch_path, watched_ids)
        return {}

    if watch_path:
        mark_reversal_watches_done(watch_path, watched_ids)

    from astra_backend.direction_review.guard import (
        annotate_and_apply_direction_guard,
        direction_pause_enabled,
        pullback_breadth_no_ioc_enabled,
    )
    if direction_pause_enabled() or pullback_breadth_no_ioc_enabled():
        _dr_venue, _dr_acct, _dr_env = "", "", ""
        try:
            from scripts.okx_runtime import current_environment
            _cur_env = current_environment()
            _dr_venue = str(getattr(_cur_env, "venue", None) or "")
            _dr_acct = str(getattr(_cur_env, "identity", None) or "")
            _dr_env = str(getattr(_cur_env, "mode", None) or "")
        except Exception as exc:
            _logger.debug("Stage 5 V3 direction guard env lookup fallback: %s", exc)
        annotate_and_apply_direction_guard(
            plan=allocated,
            packages=universe or sub_packages,
            venue=_dr_venue,
            account_key=_dr_acct,
            environment=_dr_env,
            strategy_version_id=str(strategy.get("id") or ""),
            as_of_ms=now_ms,
            completed_ms=int(time.time() * 1000),
        )

    decisions = allocated.get("decisions") if isinstance(allocated.get("decisions"), dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for iid in watched_ids:
        dec = decisions.get(iid)
        if not isinstance(dec, dict):
            continue
        act = str(dec.get("action") or "WAIT").upper()
        if act not in ("BUY_LONG", "SELL_SHORT"):
            continue
        dec_copy = dict(dec)
        dec_copy["schema_version"] = strategy_mode
        dec_copy["strategy_mode"] = strategy_mode
        dec_copy["stage5_reeval"] = True
        if cycle_id:
            dec_copy["cycle_id"] = cycle_id
        dec_copy["strategy_version"] = strategy.get("id")
        dec_copy["strategy_exit_policy"] = strategy.get("exit_policy")
        if strategy.get("position_handoff"):
            dec_copy["position_handoff"] = strategy.get("position_handoff")
        out[iid] = {
            "decision": dec_copy,
            "thought_process": {"stage5_reeval": True, "macro": str(allocated.get("macro_assessment") or "")},
            "timestamp": now_ts,
        }
    return out
