"""持仓保护双腿编排（TP1 腿 + 余仓腿）。

通过两条带尺寸的 reduceOnly OCO 算法腿实现分批止盈与追踪止损：
1. 采用先挂后撤顺序，保证任意时刻均存在有效保护；
2. 几何校验采用容差匹配与总张数覆盖校验以维持幂等；
3. 按 `minSz` 步长对齐分腿张数以避免交易所拒单。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.risk_constants import trading_parameter

#: 腿归属判定容差（触发价的相对误差）。OKX 会按 tickSz 取整，
#: 用相对容差可以同时覆盖 BTC（tick 0.1）与 SUI（tick 0.0001）。
MATCH_TOLERANCE_RATIO = 0.0005

#: 触发价类型：mark（标记价）—— 与本仓入场附着腿、云端棘轮腿同口径。
TRIGGER_PX_TYPE = "mark"


def leg_mode() -> str:
    """The exchange protection setting applies to both OKX environments."""
    return "always" if trading_parameter("ASTRA_SCALE_OUT_LEGS_ENABLED") else "off"


def legs_enabled(*, simulated: bool = False) -> bool:
    """Whether the strategy uses exchange-managed protection legs."""
    return leg_mode() == "always"


def _quantize_down(value: float, step: float) -> float:
    import math
    if step <= 0:
        return value
    return math.floor(value / step + 1e-9) * step


def _precision_of(step: float) -> int:
    try:
        s = f"{float(step or 0.0):.8f}".rstrip("0")
        if "." in s:
            return len(s.split(".")[1])
    except (TypeError, ValueError):
        return 0
    return 0


def plan_legs(size: Any, tp1_px: Any, tp2_px: Any, sl_px: Any, *,
              ratio: float = 0.5, min_sz: float = 0.0, prec: int = 2,
              px_prec: Optional[int] = None
              ) -> Optional[List[Dict[str, Any]]]:
    """把一份持仓拆成 [TP1 腿, 余仓腿]；不可安全切分时返回 None。

    量化纪律：`close_sz = floor(size × ratio / minSz) × minSz`，
    `rest = size − close_sz`（**先算余量再校验**，保证两腿之和逐位等于 size）。

    ⚠️ `prec` 是**张数**精度、`px_prec` 是**价格**精度，两者**必须分开**：
    SUI 这类合约张数是整数（prec=0）而价格是 4 位小数 —— 混用一个参数会把
    TP1 从 1.117 四舍五入成 1.0（把止盈挂到离谱价位）。
    """
    try:
        total = abs(float(size or 0.0))
        tp1 = float(tp1_px or 0.0)
        tp2 = float(tp2_px or 0.0)
        sl = float(sl_px or 0.0)
    except (TypeError, ValueError):
        return None
    if total <= 0 or min(tp1, tp2, sl) <= 0:
        return None
    if tp1 == tp2:
        return None
    ratio = max(0.1, min(0.9, float(ratio or 0.5)))
    step = float(min_sz or 0.0)
    if step <= 0:
        return None
    # 尺寸精度：至少要能容纳 step 本身的步长精度，防止调用方错传价格精度导致张数残片被截掉
    sz_prec = max(int(prec or 0), _precision_of(step))
    # 首批**向下取整**（绝不多平），余量取"总量减首批"**再按张数精度取整**：
    # 取整可能让两腿之和比持仓多不到 1 张 —— 这是**有意**的：reduceOnly 由交易所按
    # 实际持仓封顶，多覆盖无害；反之若把余量也向下取整，就会有单张残片**完全无保护**，
    # 且覆盖率统计会长期 < 100% 触发每轮"补保护"。
    close_sz = round(_quantize_down(total * ratio, step), sz_prec)
    rest_sz = round(total - close_sz, sz_prec)
    if round(close_sz + rest_sz, sz_prec) < round(total, sz_prec):
        rest_sz = round(total - close_sz + step, sz_prec)
    if close_sz < step - 1e-12 or rest_sz < step - 1e-12:
        return None                      # 不足以切成两半（旧逻辑的"优雅降级"）
    _px = int(prec or 2) if px_prec is None else int(px_prec or 0)
    return [
        {"role": "tp1", "sz": close_sz, "tp": round(tp1, _px), "sl": round(sl, _px)},
        {"role": "tp2", "sz": rest_sz, "tp": round(tp2, _px), "sl": round(sl, _px)},
    ]


def leg_payload(leg: Dict[str, Any], *, limit_tp: Optional[bool] = None) -> Dict[str, Any]:
    """腿 → OKX `order-algo` 参数（OCO：TP 与 SL 必须同时给；开启限价止盈时挂 Maker TP）。"""
    import os as _os
    use_limit_tp = (
        bool(limit_tp)
        if limit_tp is not None
        else (_os.getenv("ASTRA_LIMIT_TP_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"})
    )
    tp_ord_px = str(leg["tp"]) if use_limit_tp and float(leg.get("tp") or 0.0) > 0 else "-1"
    return {
        "sz": leg["sz"],
        "tpTriggerPx": leg["tp"],
        "tpOrdPx": tp_ord_px,
        "tpTriggerPxType": TRIGGER_PX_TYPE,
        "slTriggerPx": leg["sl"],
        "slOrdPx": "-1",
        "slTriggerPxType": TRIGGER_PX_TYPE,
    }


def _live_reduce_only_legs(rows: Sequence[Dict[str, Any]], pos_side: str) -> List[Dict[str, Any]]:
    """筛出该 posSide 的"活着的、reduceOnly、OCO"腿（与覆盖率统计同口径）。"""
    close_side = "sell" if pos_side == "long" else "buy"
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if str(row.get("state", "live")).lower() not in {"live", "effective"}:
            continue
        if str(row.get("posSide", "net")).lower() not in {pos_side, "net"}:
            continue
        if str(row.get("side", close_side)).lower() != close_side:
            continue
        if not row.get("tpTriggerPx") or not row.get("slTriggerPx"):
            continue
        if str(row.get("reduceOnly", "true")).lower() not in {"true", "1", "yes"}:
            continue
        out.append(row)
    return out


def _close_to(a: Any, b: Any, *, tolerance_ratio: float = MATCH_TOLERANCE_RATIO) -> bool:
    try:
        x, y = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if x <= 0 or y <= 0:
        return False
    return abs(x - y) <= max(1e-12, abs(y) * tolerance_ratio)


def _match_live_legs(rows: Sequence[Dict[str, Any]], plan: Sequence[Dict[str, Any]],
                     pos_side: str, *, size: Any = None, min_sz: float = 0.0) -> Optional[List[Dict[str, Any]]]:
    live = _live_reduce_only_legs(rows, pos_side)
    if len(live) != len(plan):
        return None
    # TP 比对采用 0.05% 相对容差配对，并同时校验单腿尺寸避免 130% 孤儿腿被误判为已就位
    remaining = list(live)
    matched: List[Dict[str, Any]] = []
    sz_tol = max(float(min_sz or 0.0) * 1.05, 1e-6)
    for leg in plan:
        want_sz = float(leg.get("sz") or 0.0)
        hit = next(
            (
                row for row in remaining
                if _close_to(row.get("tpTriggerPx"), leg["tp"])
                and (
                    want_sz <= 0
                    or abs(float(row.get("sz") or 0.0) - want_sz) <= max(sz_tol, want_sz * 0.05)
                )
            ),
            None,
        )
        if hit is None:
            return None
        remaining.remove(hit)
        matched.append(hit)
    if min_sz and any(float(row.get("sz") or 0) < float(min_sz) - 1e-12 for row in live):
        return None
    total = sum(float(row.get("sz") or 0) for row in live)
    need = float(size) if size not in (None, "") else sum(float(leg["sz"]) for leg in plan)
    upper_tol = max(need * 0.05, float(min_sz or 0.0) * 1.05, 1e-6)
    if total < need * (1.0 - MATCH_TOLERANCE_RATIO) - 1e-12:
        return None
    if total > need + upper_tol:
        return None
    return matched


def legs_already_match(rows: Sequence[Dict[str, Any]], plan: Sequence[Dict[str, Any]],
                       pos_side: str, *, size: Any = None, min_sz: float = 0.0) -> bool:
    """判断现有挂单双腿是否已匹配目标几何、单腿比例与总持仓覆盖（幂等判据）。"""
    return _match_live_legs(rows, plan, pos_side, size=size, min_sz=min_sz) is not None


def sync_position_legs(inst_id: str, pos_side: str, size: Any, *,
                       tp1_px: Any, tp2_px: Any, sl_px: Any,
                       ratio: float = 0.5, min_sz: float = 0.0, prec: int = 2,
                       px_prec: Optional[int] = None,
                       okx_rest, simulated: bool = False,
                       tolerance_ratio: float = MATCH_TOLERANCE_RATIO,
                       state: Optional[Dict[str, Any]] = None
                       ) -> Tuple[bool, str]:
    """确保该持仓挂着 [TP1 腿, 余仓腿]；返回 `(是否达成, 说明)`。

    幂等：几何已匹配 ⇒ 立即返回 True 且**不发任何请求**。
    先挂后撤：新腿提交成功后，才撤掉被替代的旧腿。
    `state`（tracker）用于**撤单失败断路器**：上一轮撤不掉的旧腿 id 记在
    `leg_stale_ids`，本轮先重试撤销；撤销仍失败就**不再挂新腿** ——
    否则每轮都会"挂 2 条、撤不掉 3 条"，腿数无界增长。
    """
    if not legs_enabled(simulated=simulated):
        return False, "交易所双腿保护未启用"

    pending_stale = list((state or {}).get("leg_stale_ids") or [])
    if pending_stale:
        try:
            okx_rest.cancel_algo_orders(pending_stale[:10], inst_id=inst_id)
            if state is not None:
                state.pop("leg_stale_ids", None)
        except Exception as exc:
            return False, f"上一轮旧腿未撤销，本轮只重试撤销（不重复挂腿）: {exc}"

    plan = plan_legs(size, tp1_px, tp2_px, sl_px, ratio=ratio, min_sz=min_sz,
                     prec=prec, px_prec=px_prec)
    if not plan:
        return False, "持仓无法安全切成两半（低于最小下单量的 2 倍）"

    try:
        rows = okx_rest.pending_algo_orders(inst_id)
    except Exception as exc:
        return False, f"无法读取现有保护腿: {exc}"

    matched_legs = _match_live_legs(rows, plan, pos_side, size=size, min_sz=min_sz)
    if matched_legs is not None:
        if state is not None and len(matched_legs) >= 2:
            ids = [str(row.get("algoId") or "") for row in matched_legs]
            if ids[0] and ids[1] and not state.get("leg_algo_ids"):
                state["leg_algo_ids"] = {"tp1": ids[0], "tp2": ids[1]}
        return True, "双腿已就位（无需改动）"

    close_side = "sell" if pos_side == "long" else "buy"
    old_legs = _live_reduce_only_legs(rows, pos_side)
    placed: List[str] = []

    def _rollback_partial_legs() -> None:
        if placed:
            try:
                okx_rest.cancel_algo_orders(placed[:10], inst_id=inst_id)
            except Exception:
                if state is not None:
                    stale_prev = list(state.get("leg_stale_ids") or [])
                    state["leg_stale_ids"] = list(dict.fromkeys([*stale_prev, *placed]))

    try:
        from astra_backend.execution.sizing import format_decimal_plain

        for leg in plan:
            payload = leg_payload(leg)
            res = okx_rest.place_algo_oco(
                inst_id, close_side, format_decimal_plain(payload["sz"]), pos_side=pos_side, td_mode="cross",
                tp_trigger_px=payload["tpTriggerPx"], tp_ord_px=payload["tpOrdPx"],
                sl_trigger_px=payload["slTriggerPx"], sl_ord_px=payload["slOrdPx"],
                trigger_px_type=TRIGGER_PX_TYPE,
                reduce_only=True, cxl_on_close_pos=True,
            )
            for row in res or []:
                if row.get("algoId"):
                    placed.append(str(row["algoId"]))
    except Exception as exc:
        # 第 2 腿失败时回滚已挂出的第 1 腿，避免残留 130% 孤儿腿；原有保护单保持不变。
        _rollback_partial_legs()
        return False, f"双腿挂单失败（旧保护单保留）: {exc}"

    if len(placed) != len(plan):
        _rollback_partial_legs()
        return False, f"双腿挂单回执不完整（{len(placed)}/{len(plan)}），旧保护单保留"

    # 登记"角色 → algoId"：这是 UPDATE_TP 认腿的**唯一可靠依据**
    # （靠比价猜腿，一旦模型改了价就会改错腿 —— 半个仓位在错误价位成交）。
    if state is not None:
        state["leg_algo_ids"] = {"tp1": placed[0], "tp2": placed[1]}

    # 新腿已确认，再撤被替代的旧腿；撤单失败不改变"已达成"的结论（覆盖可能超额，
    # 但全部 reduceOnly）—— 只在说明里如实标注，留给下一轮幂等收尾。
    stale = [str(row.get("algoId")) for row in old_legs if row.get("algoId")
             and str(row.get("algoId")) not in placed]
    cancel_note = ""
    if stale:
        try:
            okx_rest.cancel_algo_orders(stale[:10], inst_id=inst_id)
            if state is not None:
                state.pop("leg_stale_ids", None)
        except Exception as exc:
            cancel_note = f"；旧腿撤销失败（下一轮重试）: {exc}"
            if state is not None:
                state["leg_stale_ids"] = stale
    return True, f"双腿已重建（{plan[0]['sz']:g}+{plan[1]['sz']:g}）{cancel_note}"


def split_superseded_by_phase(tracker: Dict[str, Any]) -> bool:
    """分批已完成 ⇒ 不再拆腿（余仓只需一条保护腿）。"""
    try:
        return int((tracker or {}).get("scale_out_phase", 0) or 0) >= 1
    except (TypeError, ValueError):
        return False
