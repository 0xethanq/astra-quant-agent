"""AI 批次决策的持仓全景装配（OKX 专用）。

通过 `collect_okx_position_payloads` 从 `all_factors` 提取当前在仓记录，使用
`f"{instId}_{side}"` 匹配追踪器（`trailingStopPx` / `highWaterMark` / `lowWaterMark` /
`takeProfitPx` / `stage_desc`）并补充 ATR 字段；仅消费入参，不执行 I/O。
"""
from __future__ import annotations

from typing import Any, Dict, List

from astra_backend.editions import active_venue as _active_venue

__all__ = ["collect_okx_position_payloads"]


def collect_okx_position_payloads(all_factors: List[Dict[str, Any]],
                                  trackers: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从因子快照摘出在仓，补上追踪器字段与 ATR。

    - 无 `position` 的因子项跳过；
    - `venue` 用 `setdefault`（**尊重**因子快照里已有的值）；
    - 追踪器键为 `f"{instId}_{position.get('side','')}"`；
    - 追踪器缺失时字段为 `None`（`stage_desc` 例外，给 `""`）。
    """
    active_pos_list: List[Dict[str, Any]] = []
    for f in all_factors:
        position = f.get("position")
        if not position:
            continue
        position_payload = dict(position)
        position_payload.setdefault("venue", _active_venue())
        tracker = trackers.get(f"{f['instId']}_{position.get('side', '')}", {})
        position_payload["trailingStopPx"] = tracker.get("trailingStopPx")
        position_payload["highWaterMark"] = tracker.get("highWaterMark")
        position_payload["lowWaterMark"] = tracker.get("lowWaterMark")
        position_payload["takeProfitPx"] = tracker.get("takeProfitPx")
        position_payload["stage_desc"] = tracker.get("stage_desc", "")
        position_payload["atr"] = f.get("atr", 0.0)
        if f.get("atr_1h"):
            position_payload["atr_1h"] = f["atr_1h"]
        for key in ("confidence_tier", "time_stop_mult", "real_entry_atr"):
            if key in tracker:
                position_payload[key] = tracker[key]
        if tracker.get("market_regime"):
            position_payload["entry_regime"] = tracker["market_regime"]
        if f.get("ctVal") is not None and "ctVal" not in position_payload:
            position_payload["ctVal"] = f["ctVal"]
        if tracker.get("entryTs"):
            position_payload["entryTs"] = tracker.get("entryTs")
        if tracker.get("initialStopPx"):
            position_payload["initialStopPx"] = tracker.get("initialStopPx")
        if tracker.get("position_uid"):
            position_payload["position_uid"] = tracker["position_uid"]
        if tracker.get("strategy_version"):
            position_payload["strategy_version"] = tracker["strategy_version"]
        _cp = tracker.get("cloudProtection")
        if isinstance(_cp, dict) and _cp.get("verifiedAt") and not position_payload.get("protectionStatus"):
            position_payload["protectionStatus"] = "fully_protected"
        if isinstance(tracker.get("thesis_card"), dict):
            position_payload["thesis_card"] = tracker["thesis_card"]
        for extra_k in ("playbook", "entry_playbook", "invalidation_rule", "expected_horizon_hours", "candidate_id", "atr_4h"):
            if tracker.get(extra_k) is not None:
                position_payload[extra_k] = tracker[extra_k]
            if tracker.get("entry_score") is not None:
                position_payload["entry_score"] = tracker.get("entry_score")
            if f.get("market_regime"):
                position_payload["current_regime"] = f.get("market_regime")
            _qf_live = f.get("quant_factors") if isinstance(f.get("quant_factors"), dict) else {}
            _live_alpha = f.get("composite_alpha_score")
            if _live_alpha is None:
                _live_alpha = _qf_live.get("composite_alpha_score")
            if _live_alpha is not None:
                position_payload["live_alpha_score"] = _live_alpha
        active_pos_list.append(position_payload)
    return active_pos_list
