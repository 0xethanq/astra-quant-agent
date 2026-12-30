"""OKX 算法单（云端 TP/SL）保护度核验：原地更新 positions 保护字段并将查询异常写入 source_errors。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation

from scripts import okx_rest

__all__ = ["collect_algo_protection"]


def _size(value) -> Decimal:
    try:
        amount = Decimal(str(value or 0))
    except InvalidOperation:
        return Decimal(0)
    return amount.copy_abs() if amount.is_finite() else Decimal(0)


def _trigger_type_legs(algo):
    """把一条 OKX 算法腿按**它确实带了的触发价**标注 `kind`（供类型字段三态判定）。

    只有带 `slTriggerPx` 才算"有止损腿"，只有带 `tpTriggerPx` 才算"有止盈腿" ——
    否则"没有该类腿"会被误报成"未上报类型"。
    """
    legs = []
    if algo.get("slTriggerPx"):
        legs.append({"kind": "sl", "trigger_px_type": algo.get("slTriggerPxType")})
    if algo.get("tpTriggerPx"):
        legs.append({"kind": "tp", "trigger_px_type": algo.get("tpTriggerPxType")})
    return legs


def collect_algo_protection(positions, source_errors, fetch_json,
                           enrich_risk_fields, trackers):
    # 惰性 import（不在 import 期拉 scripts 侧模块）；提到函数首行是因为下面的三态
    # 类型字段在循环里**多处**使用，曾因 import 写在用点之后触发 UnboundLocalError。
    from scripts.trader.venue_protection import (
        _is_full_close, protection_trigger_type_fields,
    )

    # Parallel Phase 2: Exchange algo orders for live TP/SL protection
    if positions:
        with ThreadPoolExecutor(max_workers=min(len(positions), 6)) as pool:
            futures = {
                pos["instId"]: pool.submit(
                    fetch_json,
                    okx_rest.pending_algo_orders,
                    pos["instId"],
                )
                for pos in positions
            }
            algo_results = {inst_id: f.result() for inst_id, f in futures.items()}

        for position in positions:
            algo_ok, algo_orders, algo_error = algo_results.get(position["instId"], (False, [], "timeout"))
            position["protectionReadable"] = bool(algo_ok)
            if not algo_ok:
                source_errors.append(f"algo {position['instId']}: {algo_error}")
                algo_orders = []
            # 触发价类型（读失败/无腿/未上报 三态，**不**用默认值顶替）。
            # 取数失败时先按"unknown"写，下面有腿时会按选中的腿覆盖。
            position.update(protection_trigger_type_fields([], readable=bool(algo_ok)))
            matching_algos = [
                o for o in (algo_orders or [])
                if str(o.get("state", "live")).lower() in {"live", "effective"}
                and str(o.get("posSide", "net")).lower() in {position["posSide"], "net"}
                and str(o.get("reduceOnly", "true")).lower() in {"true", "1", "yes"}
            ]
            # 计算保护覆盖度时，带整仓平语义（closePosition=true）的腿视作全仓覆盖
            _pos_sz = _size(position.get("pos_sz") or position.get("pos"))
            _sl_legs = [o for o in matching_algos if o.get("slTriggerPx")]
            full_close = any(_is_full_close(o) for o in _sl_legs)
            protected_size = sum((_size(o.get("sz")) for o in _sl_legs), Decimal(0))
            if full_close:
                protected_size = max(protected_size, _pos_sz)
            # 不可判定（**不得给出没有证据的确定结论**，与 `scan_protective_orders`
            # 的 `coverage_ok=None` 同一口径）的两种情形：
            #   a) 持仓规模读不出来（`pos_sz`/`pos` 都缺）⇒ 无从比较；
            #   b) 有止损腿但量读不出来、且不是整仓平语义。
            coverage_unknown = _pos_sz <= 0 or (bool(_sl_legs) and protected_size <= 0
                                                and not full_close)
            full_coverage = (not coverage_unknown) and protected_size >= _pos_sz * Decimal("0.999")
            # Publish the stop verdict before display rounding. A full stop does not require an OCO.
            position["stopCoverageVerified"] = full_coverage if algo_ok and not coverage_unknown else None
            # 生产侧统一发这个字段 ⇒ 字段齐整（口径见 tests/ui/test_protection_contract.py）
            position["protectionLegs"] = len(matching_algos)
            live_algo = next((o for o in matching_algos if o.get("slTriggerPx") and o.get("tpTriggerPx")), None)
            if live_algo and full_coverage:
                position["exchangeSl"] = float(live_algo.get("slTriggerPx", 0) or 0)
                position["exchangeTp"] = float(live_algo.get("tpTriggerPx", 0) or 0)
                position["protectionStatus"] = "fully_protected"
                position["protectionCoveragePct"] = 100.0
                position["protectionAlgoId"] = live_algo.get("algoId", "")
                position["cloud_oco_verified"] = True
                position.update(protection_trigger_type_fields(
                    _trigger_type_legs(live_algo), readable=True))
            elif coverage_unknown:
                sl_algo = _sl_legs[0] if _sl_legs else {}
                position["exchangeSl"] = float(sl_algo.get("slTriggerPx", 0) or 0) or None
                position["exchangeTp"] = float(sl_algo.get("tpTriggerPx", 0) or 0) or None
                position["protectionStatus"] = "unknown"
                position["protectionCoveragePct"] = None
                position["protectionAlgoId"] = sl_algo.get("algoId", "")
                position["cloud_oco_verified"] = False
                position.update(protection_trigger_type_fields(
                    _trigger_type_legs(sl_algo), readable=True))
            elif matching_algos:
                sl_algo = next((o for o in matching_algos if o.get("slTriggerPx")), {})
                position["exchangeSl"] = float(sl_algo.get("slTriggerPx", 0) or 0) or None
                position["exchangeTp"] = float(sl_algo.get("tpTriggerPx", 0) or 0) or None
                position["protectionStatus"] = "partially_protected"
                position["protectionCoveragePct"] = float(round(min(Decimal(100), protected_size / _pos_sz * 100), 1))
                position["protectionAlgoId"] = sl_algo.get("algoId", "")
                position["cloud_oco_verified"] = False
                position.update(protection_trigger_type_fields(
                    _trigger_type_legs(sl_algo), readable=True))
            else:
                position["exchangeSl"] = None
                position["exchangeTp"] = None
                position["protectionStatus"] = "unprotected"
                position["protectionCoveragePct"] = 0.0
                position["protectionAlgoId"] = ""
                position["cloud_oco_verified"] = False
    else:
        algo_results = {}

    enrich_risk_fields(positions, trackers)
