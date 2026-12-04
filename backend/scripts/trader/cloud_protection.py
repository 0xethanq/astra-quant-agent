"""交易所侧云端保护单（OCO / 动态止损棘轮，所有依赖均在调用期注入）。"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from scripts.tag_markers import normalize_legacy_markers
except ImportError:      # scripts/ 在 sys.path 上（双拼写铁律）
    from tag_markers import normalize_legacy_markers


def _matching_oco_orders(orders: List[Dict[str, Any]], pos_side: str,
                         *,
                         _float_or_zero) -> Tuple[List[Dict[str, Any]], float]:
    """Return matching live, reduce-only OCO orders and total covered contract size."""
    matched: List[Dict[str, Any]] = []
    coverage = 0.0
    close_side = "sell" if pos_side == "long" else "buy"
    for order in orders:
        if str(order.get("state", "live")).lower() not in {"live", "effective"}:
            continue
        if str(order.get("posSide", "net")).lower() not in {pos_side, "net"}:
            continue
        if str(order.get("side", close_side)).lower() != close_side:
            continue
        if not order.get("tpTriggerPx") or not order.get("slTriggerPx"):
            continue
        reduce_only = str(order.get("reduceOnly", "true")).lower() in {"true", "1", "yes"}
        if not reduce_only:
            continue
        matched.append(order)
        coverage += _float_or_zero(order.get("sz") or order.get("actualSz"))
    return matched, coverage


def _live_oco_coverage(orders: List[Dict[str, Any]], pos_side: str,
                       *,
                       _float_or_zero) -> float:
    """Return contract size covered by live, reduce-only OCO TP/SL orders."""
    _, coverage = _matching_oco_orders(orders, pos_side, _float_or_zero=_float_or_zero)
    return coverage


def _lookup_inst_min_sz(inst_id: str) -> float:
    try:
        from scripts.instrument_pool import load_instruments
        for inst in load_instruments():
            if inst.get("instId") == inst_id:
                return float(inst.get("minSz", 1.0) or 1.0)
    except Exception:
        pass
    return 1.0


def ensure_cloud_position_protection(inst_id: str, pos_side: str, size: float, tp_px: float, sl_px: float,
                              *,
                              okx_rest,
                              _live_oco_coverage,
                              tp1_px: Any = None,
                              scale_out_ratio: float = 0.5,
                              leg_min_sz: float = 0.0,
                              prec: int = 2,
                              px_prec: Optional[int] = None,
                              legs_state: Optional[Dict[str, Any]] = None,
                              simulated: bool = False,
                              split_enabled: bool = True) -> Tuple[bool, str]:
    """Verify 100% live cloud OCO coverage, repair gaps, and split into TP1/trail legs when eligible."""
    try:
        algo_rows = okx_rest.pending_algo_orders(inst_id)
    except Exception as exc:
        return False, f"unable to verify cloud OCO: {exc}"
    coverage = _live_oco_coverage(algo_rows, pos_side)
    missing = max(0.0, float(size) - coverage)
    verified_detail = ""
    if missing <= max(1e-12, float(size) * 0.001):
        verified_detail = f"cloud OCO coverage verified ({coverage:g}/{size:g})"
    else:
        # 量化 missing 补单张数至最小步长，防止 OKX 51121 lot size 报错误杀盈利余仓
        min_sz = _lookup_inst_min_sz(inst_id)
        try:
            from astra_backend.execution.sizing import quantize_size
            missing_to_place = quantize_size(missing, min_sz)
        except Exception:
            import math
            missing_to_place = math.floor(missing / min_sz + 1e-9) * min_sz if min_sz > 0 else missing

        if missing_to_place <= 0:
            verified_detail = f"cloud OCO coverage verified ({coverage:g}/{size:g})"
        else:
            close_side = "sell" if pos_side == "long" else "buy"
            try:
                okx_rest.place_algo_oco(
                    inst_id, close_side, missing_to_place, pos_side=pos_side, td_mode="cross",
                    tp_trigger_px=tp_px, tp_ord_px="-1", sl_trigger_px=sl_px, sl_ord_px="-1",
                    reduce_only=True, cxl_on_close_pos=True,
                )
            except Exception as exc:
                return False, f"cloud OCO repair failed: {exc}"

            for _ in range(4):
                time.sleep(0.5)
                try:
                    verify_rows = okx_rest.pending_algo_orders(inst_id)
                except Exception:
                    continue
                verified_coverage = _live_oco_coverage(verify_rows, pos_side)
                if verified_coverage + max(1e-12, float(size) * 0.001, min_sz * 0.5) >= float(size):
                    verified_detail = f"cloud OCO repaired and verified ({verified_coverage:g}/{size:g})"
                    break
            else:
                return False, "cloud OCO repair was submitted but full coverage could not be verified"

    # ── 覆盖率已 100%：把"一条全量腿"升级成 [TP1 腿, 余仓腿] ──────────────
    # 先决条件已满足才拆腿；拆腿失败**不改变**上面的成功结论（旧腿仍在保护），
    # 但会把失败如实写在返回说明里，交给下一轮幂等重试。
    if split_enabled and tp1_px and float(tp1_px or 0.0) > 0:
        try:
            from scripts.trader.legs import sync_position_legs
            ok_legs, leg_detail = sync_position_legs(
                inst_id, pos_side, size,
                tp1_px=tp1_px, tp2_px=tp_px, sl_px=sl_px,
                ratio=scale_out_ratio, min_sz=leg_min_sz or _lookup_inst_min_sz(inst_id),
                prec=prec, px_prec=px_prec,
                okx_rest=okx_rest, simulated=simulated, state=legs_state,
            )
            if ok_legs:
                return True, f"{verified_detail}；{leg_detail}"
            return True, f"{verified_detail}；双腿未就位: {leg_detail}"
        except Exception as exc:
            return True, f"{verified_detail}；双腿编排异常: {type(exc).__name__}: {exc}"
    return True, verified_detail


def sync_cloud_algo_stop(inst_id: str, pos_side: str, new_sl: float, reason: str = "",
                              *,
                              okx_rest) -> bool:
    """Sync ratchet dynamic stop to OKX cloud conditional OCO order.
    
    Ensures that once a position reaches Breakeven (Tier 1) or Profit-Lock (Tier 2),
    the cloud trigger order is immediately amended without waiting for the 15-minute LLM cycle.
    """
    # DEMO/LIVE 统一尝试云端条件单止损修改；价格一致时跳过，失败返回 False 由本地棘轮兜底
    try:
        algo_orders = okx_rest.pending_algo_orders(inst_id)
        # 统一为 net 容错，并支持双腿方案（[TP1 腿, 余仓腿]）逐条同步止损
        live_algos = [o for o in (algo_orders or [])
                      if str(o.get("state", "")).lower() == "live"
                      and str(o.get("posSide", "net")).lower() in {pos_side, "net"}
                      and o.get("slTriggerPx")]
        if not live_algos:
            return False
        failed_count = 0
        for leg in live_algos:
            current_cloud_sl = float(leg.get("slTriggerPx") or 0.0)
            if abs(current_cloud_sl - new_sl) < 1e-6:
                continue
            try:
                okx_rest.amend_algo_sl(leg["algoId"], new_sl, inst_id=inst_id, new_sl_ord_px="-1")
            except Exception as amend_err:
                print(f"[Cloud OCO Amend Error] {inst_id} {pos_side} algo {leg.get('algoId')}: {amend_err}")
                failed_count += 1
        return failed_count == 0
    except Exception as e:
        print(f"[Cloud OCO Sync Error] {inst_id} {pos_side}: {e}")
        return False

