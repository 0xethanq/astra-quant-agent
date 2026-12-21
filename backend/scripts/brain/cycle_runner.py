"""Batch cycle package assembly, runtime-context hydration, and pending order management helpers for ``ai_brain_trader.py``."""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

_logger = logging.getLogger(__name__)


def pending_order_margin_usdt_impl(o: Dict[str, Any], target_instruments: List[Dict[str, Any]]) -> Optional[float]:
    """Compute required margin in USDT for a pending limit order (None when ctVal/leverage unknown)."""
    try:
        sz = abs(float(o.get("sz") or 0))
        px = float(o.get("px") or 0)
        lev = float(str(o.get("lever") or "").replace("x", "") or 0)
    except (TypeError, ValueError):
        return None
    if sz <= 0 or px <= 0 or lev <= 0:
        return None
    inst = str(o.get("instId") or "")
    ct = 0.0
    for item in target_instruments or []:
        if item.get("instId") == inst:
            try:
                ct = float(item.get("ctVal") or 0.0)
            except (TypeError, ValueError):
                ct = 0.0
            break
    if ct <= 0:
        return None
    return round(sz * ct * px / lev, 2)


def fetch_pending_orders_list_impl(
    *,
    okx_rest: Any,
    margin_fn: Callable[[Dict[str, Any]], Optional[float]],
    out_log: Any,
) -> Optional[List[Dict[str, Any]]]:
    """Fetch open SWAP pending orders and attach estimated margin in USDT (fail-closed -> None)."""
    try:
        fetched = okx_rest.pending_orders()
    except Exception as e:
        out_log.warning("[AI Brain Batch] Pending orders fetch warning: %s", e)
        return None
    if not isinstance(fetched, list):
        return None
    for order in fetched:
        if isinstance(order, dict):
            order["margin_usdt"] = margin_fn(order)
    return fetched


def execute_brain_pending_cancels_impl(
    pending_mgmt_list: List[Any],
    *,
    canonical_id_fn: Callable[[Any], str],
    okx_rest: Any,
    out_log: Any,
) -> List[Dict[str, Any]]:
    """Execute CANCEL decisions against live exchange orders (fail-closed per order)."""
    log: List[Dict[str, Any]] = []
    for p_order in pending_mgmt_list or []:
        if not isinstance(p_order, dict):
            continue
        p_act = str(p_order.get("action", "")).upper()
        p_ord_id = str(p_order.get("ordId", ""))
        raw_inst = str(p_order.get("instId", ""))
        p_inst_id = canonical_id_fn(raw_inst) or raw_inst
        p_reason = str(p_order.get("reason", "模型指示撤销该挂单"))
        if p_act == "CANCEL" and p_ord_id and p_inst_id:
            try:
                okx_rest.cancel_order(p_inst_id, p_ord_id)
                out_log.info(
                    "[AI Brain Batch] 🛑 AI自主撤回失效/过时限价单: %s (ordId=%s, 原因=%s)",
                    p_inst_id,
                    p_ord_id,
                    p_reason,
                )
                log.append({"ok": True, "instId": p_inst_id, "ordId": p_ord_id, "reason": p_reason})
            except Exception as exc:
                out_log.warning(
                    "[AI Brain Batch] ⚠️ 撤单失败（直签 REST fail-closed，不做假成功，待下一周期重试）: %s ordId=%s: %s",
                    p_inst_id,
                    p_ord_id,
                    exc,
                )
                log.append({"ok": False, "instId": p_inst_id, "ordId": p_ord_id, "reason": p_reason, "error": str(exc)})
    return log


def resolve_cycle_llm_credentials(
    *,
    strategy: Optional[Dict[str, Any]],
    record_cycle_health_fn: Callable[[str, str], None],
    get_cpa_client_config_fn: Callable[[], Tuple[str, str]],
) -> Optional[Tuple[Optional[Dict[str, Any]], bool, str, str, str, Any]]:
    """Resolve strategy execution mode, runtime credentials, and optional pinned LLM caller."""
    model_runtime = None
    model_skipped = False
    eff_mode = ""
    pinned_request = None
    if strategy is not None:
        from astra_backend.llm_manager import execute_llm_request as _pinned_request
        from astra_backend.strategy_workbench import (
            QUANT_PURE_STRATEGY_MODE,
            V3_STRATEGY_MODE,
            require_online_strategy,
            resolve_strategy_model,
        )

        pinned_request = _pinned_request
        try:
            resolved_strategy = require_online_strategy(strategy)
            eff_mode = str(resolved_strategy.get("mode") or "")
            veto_mode = str(resolved_strategy.get("veto_mode") or "").strip().lower()
            model_skipped = eff_mode == QUANT_PURE_STRATEGY_MODE or (
                eff_mode == V3_STRATEGY_MODE and veto_mode == "deterministic"
            )
            model_runtime = resolve_strategy_model(resolved_strategy)
        except (ValueError, RuntimeError) as exc:
            record_cycle_health_fn("failed", str(exc))
            return None
        if model_runtime:
            base_url, api_key = model_runtime["base_url"], model_runtime["api_key"]
        else:
            base_url, api_key = "", ""
    else:
        base_url, api_key = get_cpa_client_config_fn()
    return model_runtime, model_skipped, eff_mode, base_url, api_key, pinned_request


def collect_cycle_packages(
    *,
    target_instruments: List[Dict[str, Any]],
    prefetched_factors: Optional[List[Dict[str, Any]]],
    fetch_single_package_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    out_log: Any,
) -> Tuple[List[Dict[str, Any]], tuple[str, ...]]:
    """Assemble current-cycle instrument packages using cached snapshots, concurrent fill, smart money, and 7-tier refresh."""
    try:
        from scripts.brain.packages import (
            QUANT_FACTOR_TIERS,
            build_package_from_cached_sources,
            load_factor_snapshot_index,
        )
    except ImportError:
        from brain.packages import (
            QUANT_FACTOR_TIERS,
            build_package_from_cached_sources,
            load_factor_snapshot_index,
        )

    snapshot_index = load_factor_snapshot_index(max_age_seconds=300.0)
    prefetched_by_id = {
        str(f.get("instId")): f
        for f in (prefetched_factors or [])
        if isinstance(f, dict) and f.get("instId")
    }

    cached_slots: List[Optional[Dict[str, Any]]] = [None] * len(target_instruments)
    missing_items: List[Tuple[int, Dict[str, Any]]] = []
    for idx, item in enumerate(target_instruments):
        iid = item.get("instId") if isinstance(item, dict) else None
        prefetched = prefetched_by_id.get(str(iid)) if iid else None
        cached_pkg = build_package_from_cached_sources(
            item,
            prefetched_factor=prefetched,
            snapshot_entry=snapshot_index.get(str(iid)) if iid else None,
        )
        if cached_pkg is not None:
            cached_slots[idx] = cached_pkg
        else:
            missing_items.append((idx, item))

    reused_count = len(target_instruments) - len(missing_items)
    if missing_items:
        out_log.info(
            "[AI Brain Batch] 复用本周期预取与因子快照 %s/%s 标的，并发补采 %s 标的...",
            reused_count,
            len(target_instruments),
            len(missing_items),
        )
        with ThreadPoolExecutor(max_workers=min(4, len(missing_items))) as executor:
            fetched_list = list(executor.map(fetch_single_package_fn, [it for _, it in missing_items]))
        for (idx, _), pkg in zip(missing_items, fetched_list):
            cached_slots[idx] = pkg
    else:
        out_log.info(
            "[AI Brain Batch] 零冗余复用本周期预取行情与新鲜因子快照 (%s/%s 标的)",
            reused_count,
            len(target_instruments),
        )
    packages = [p for p in cached_slots if p is not None]

    try:
        try:
            from scripts.factors.smart_money import fetch_smart_money_for_symbol
        except ImportError:
            from factors.smart_money import fetch_smart_money_for_symbol
        for pkg in packages:
            if isinstance(pkg.get("smart_money"), dict) and pkg["smart_money"].get("available"):
                continue
            ccy = pkg.get("ccy") or pkg.get("name") or ""
            if not ccy and "-" in pkg.get("instId", ""):
                ccy = pkg["instId"].split("-")[0]
            sm_data = fetch_smart_money_for_symbol(ccy, price=float(pkg.get("price") or 0.0))
            if sm_data:
                if pkg.get("lsRatio") == "N/A" and sm_data.get("lsRatio"):
                    pkg["lsRatio"] = sm_data["lsRatio"]
                if pkg.get("takerNetUsd") == "N/A" and sm_data.get("takerNetUsd"):
                    pkg["takerNetUsd"] = sm_data["takerNetUsd"]
                pkg["smart_money"] = {
                    "available": True,
                    "weighted_long_pct": sm_data.get("weighted_long_pct", "--"),
                    "net_flow_usdt": sm_data.get("takerNetUsd", "--"),
                    "avg_long_entry": "--",
                    "avg_short_entry": "--",
                    "top_win_rate": "--",
                }
    except Exception as exc:
        out_log.warning("[AI Brain Batch] 聪明钱数据注入降级: %s", exc)

    try:
        refresh_idx = snapshot_index or load_factor_snapshot_index()
        for pkg in packages:
            inst_key = str(pkg.get("instId", ""))
            entry = refresh_idx.get(inst_key)
            if isinstance(entry, dict):
                if not pkg.get("quant_factors"):
                    fresh_tiers = {
                        tier_name: entry[tier_name]
                        for tier_name in QUANT_FACTOR_TIERS
                        if isinstance(entry.get(tier_name), dict)
                    }
                    if fresh_tiers:
                        pkg["quant_factors"] = fresh_tiers
                for mk in ("composite_alpha_score", "signal_recommendation"):
                    if pkg.get(mk) is None and entry.get(mk) is not None:
                        pkg[mk] = entry[mk]
    except Exception as qf_err:
        out_log.warning("[AI Brain Batch] Quant factor refresh warning: %s", qf_err)

    return packages, QUANT_FACTOR_TIERS


def populate_runtime_context(
    runtime_context: Dict[str, Any],
    *,
    min_leverage_default: Any,
    max_leverage_default: Any,
    min_rr_default: Any,
    packages: Optional[List[Dict[str, Any]]] = None,
    active_positions_detail: Optional[List[Dict[str, Any]]] = None,
    usdt_available: Optional[float] = None,
    data_dir: Optional[str] = None,
) -> None:
    """Fill account_key, venue, environment, equity, stops, cooldowns, and leverage/R:R bounds."""
    try:
        from astra_backend.strategy_workbench import account_key as _wb_account_key

        runtime_context.setdefault("account_key", _wb_account_key())
    except Exception:
        runtime_context.setdefault("account_key", "default")
    try:
        from astra_backend.editions import active_venue as _ed_active_venue

        runtime_context.setdefault("venue", _ed_active_venue())
    except Exception:
        runtime_context.setdefault("venue", "okx")
    try:
        from scripts.okx_runtime import current_environment as _okx_cur_env

        runtime_context.setdefault("environment", str(getattr(_okx_cur_env(), "mode", None) or "unknown"))
    except Exception:
        runtime_context.setdefault("environment", "unknown")
    try:
        import scripts.risk_constants as _rc

        runtime_context.setdefault("min_leverage", max(1, int(round(float(_rc.MIN_LEVERAGE or min_leverage_default or 1)))))
        runtime_context.setdefault(
            "max_leverage",
            max(runtime_context["min_leverage"], int(round(float(_rc.MAX_LEVERAGE or max_leverage_default or 5)))),
        )
        runtime_context.setdefault(
            "min_net_rr",
            round(min(1.2, max(1.0, float(_rc.MIN_RISK_REWARD_RATIO or min_rr_default or 1.2))), 2),
        )
        cooldown_sec = int(getattr(_rc, "STOP_LOSS_COOLDOWN_SECONDS", 3600) or 3600)
    except Exception:
        runtime_context.setdefault("min_net_rr", 1.2)
        cooldown_sec = 3600

    # 1. Populate true account equity (totalEq or free margin + open position margin)
    if usdt_available is not None and not runtime_context.get("equity_usdt"):
        try:
            from scripts.trader.sizing import resolve_account_equity_usdt

            factor_rows = list(packages or [])
            if active_positions_detail and not any(isinstance(f, dict) and isinstance(f.get("position"), dict) for f in factor_rows):
                factor_rows = [{"position": p} for p in active_positions_detail if isinstance(p, dict)]
            eq_val = resolve_account_equity_usdt(float(usdt_available), all_factors=factor_rows)
            if eq_val > 0:
                runtime_context["equity_usdt"] = eq_val
                runtime_context.setdefault("equity", eq_val)
        except Exception as eq_exc:
            _logger.debug("populate_runtime_context equity fallback: %s", eq_exc)

    # 2. Populate live stops_by_key: {(canonical_base, side): stop_loss_px}
    if "stops_by_key" not in runtime_context:
        stops_by_key: Dict[Tuple[str, str], float] = {}
        try:
            from astra_backend.exchanges.base import canonical_base as _cbase
        except Exception:
            def _cbase(s):
                return str(s or "").split("-")[0].split("_")[0].upper()

        for pos in active_positions_detail or ():
            if not isinstance(pos, dict):
                continue
            iid = str(pos.get("instId") or "")
            base = _cbase(iid)
            side = str(pos.get("side") or pos.get("posSide") or "").strip().lower()
            if side not in ("long", "short"):
                try:
                    side = "short" if float(pos.get("pos") or 0.0) < 0 else "long"
                except (TypeError, ValueError):
                    side = "long"
            try:
                sl = float(pos.get("trailingStopPx") or pos.get("initialStopPx") or pos.get("slTriggerPx") or 0.0)
            except (TypeError, ValueError):
                sl = 0.0
            if base and sl > 0:
                stops_by_key[(base, side)] = sl

        if data_dir:
            tracker_path = os.path.join(str(data_dir), "position_trackers.json")
            if os.path.exists(tracker_path):
                try:
                    import json as _json

                    with open(tracker_path, "r", encoding="utf-8") as fh:
                        t_data = _json.load(fh)
                    if isinstance(t_data, dict):
                        for t_key, tr in t_data.items():
                            if not isinstance(tr, dict):
                                continue
                            iid = str(tr.get("instId") or str(t_key).rsplit("_", 1)[0])
                            side = str(tr.get("side") or str(t_key).rsplit("_", 1)[-1]).strip().lower()
                            base = _cbase(iid)
                            try:
                                sl = float(tr.get("trailingStopPx") or tr.get("initialStopPx") or 0.0)
                            except (TypeError, ValueError):
                                sl = 0.0
                            if base and side in ("long", "short") and sl > 0:
                                stops_by_key.setdefault((base, side), sl)
                except Exception as tr_exc:
                    _logger.debug("populate_runtime_context trackers read skipped: %s", tr_exc)
        runtime_context["stops_by_key"] = stops_by_key

    # 3. Populate cooldown_inst_sides: {(inst_id, side)} from stop_cooldown.json
    if "cooldown_inst_sides" not in runtime_context and data_dir and packages:
        cd_set: set[Tuple[str, str]] = set()
        cooldown_file = os.path.join(str(data_dir), "stop_cooldown.json")
        try:
            from astra_backend.execution.cooldowns import is_in_stop_cooldown

            env_name = str(runtime_context.get("environment") or "") or None
            for pkg in packages:
                if not isinstance(pkg, dict) or not pkg.get("instId"):
                    continue
                iid = str(pkg["instId"])
                for side in ("long", "short"):
                    if is_in_stop_cooldown(iid, side, cooldown_file, cooldown_sec, environment=env_name):
                        cd_set.add((iid, side))
        except Exception as cd_exc:
            _logger.debug("populate_runtime_context cooldown check skipped: %s", cd_exc)
        runtime_context["cooldown_inst_sides"] = cd_set
