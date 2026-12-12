"""Language-agnostic canonical enum normalization for ledger and dashboard rows."""
from __future__ import annotations

from typing import Any

from astra_backend.time_utils import parse_instant

_SIDE_LONG = {"多", "做多", "long", "buy", "b", "open_long", "close_long"}
_SIDE_SHORT = {"空", "做空", "short", "sell", "s", "open_short", "close_short"}


def infer_side_code(row: dict[str, Any]) -> str:
    explicit = str(row.get("side_code") or "").strip().lower()
    if explicit in {"long", "short", "flat"}:
        return explicit
    raw = str(row.get("side") or row.get("posSide") or row.get("direction") or "").strip().lower()
    if any(tok in raw for tok in _SIDE_LONG) or raw == "多":
        return "long"
    if any(tok in raw for tok in _SIDE_SHORT) or raw == "空":
        return "short"
    return "flat"


def infer_status_code(row: dict[str, Any]) -> str:
    explicit = str(row.get("status_code") or "").strip().lower()
    if explicit in {"holding", "closed", "canceled"}:
        return explicit
    raw = str(row.get("status") or "").strip().lower()
    if raw in {"holding", "open", "持仓中"}:
        return "holding"
    if raw in {"canceled", "cancelled", "已撤单"}:
        return "canceled"
    return "closed"


def infer_strategy_code(row: dict[str, Any]) -> str:
    explicit = str(row.get("strategy_code") or "").strip().lower()
    if explicit:
        return explicit
    raw = str(row.get("strategy") or "").strip().lower()
    if "顺势" in raw or "trend_long" in raw or "trend" in raw:
        return "trend_long"
    if "高空" in raw or "阻力" in raw or "resistance_short" in raw or "resistance" in raw:
        return "resistance_short"
    if "反转" in raw or "reversal" in raw:
        return "reversal"
    return "momentum"


def infer_exit_reason_code(row: dict[str, Any]) -> str:
    explicit = str(row.get("exit_reason_code") or "").strip().lower()
    if explicit:
        return explicit
    cause = str(row.get("exit_cause") or "").strip().lower()
    reason = str(row.get("exit_reason") or "").strip()
    combined = f"{cause} {reason}".strip()
    combined_lower = combined.lower()

    if cause in {"time_stop", "ratchet_lock", "momentum_tp", "scale_out", "hard_stop",
                 "breakeven", "ai_close", "protection_fail", "liquidation"}:
        return cause
    if "时间止损" in combined or "超时" in combined or "timeout" in combined_lower:
        return "time_stop"
    if "阶梯锁利" in combined or "ratchet" in combined_lower:
        return "ratchet_lock"
    if "移动止盈" in combined or "trailing tp" in combined_lower:
        return "momentum_tp"
    if "分批止盈后" in combined:
        return "scale_out_sl"
    if "分批" in combined or row.get("is_scale_out_leg") is True:
        return "scale_out"
    if "强平" in combined or "liquidation" in combined_lower:
        return "liquidation"
    if "保护失效" in combined:
        return "protection_fail"
    if "移动止损" in combined or "移损保本" in combined:
        return "trailing_breakeven"
    if "云端止损" in combined or "硬止损" in combined:
        return "cloud_sl"
    if "目标止盈" in combined:
        return "cloud_tp"
    if "ai 主动止盈" in combined_lower or "ai_tp" in combined_lower:
        return "ai_tp"
    if "ai 主动" in combined_lower or "ai_close" in combined_lower:
        return "ai_close"
    if "止盈推定" in combined:
        return "inferred_tp"
    if "止损推定" in combined:
        return "inferred_sl"
    if "保本" in combined or "breakeven" in combined_lower:
        return "breakeven"
    if "止损" in combined or "stop" in combined_lower:
        return "sl"
    if "止盈" in combined or "profit" in combined_lower:
        return "tp"
    if "手动" in combined or "manual" in combined_lower:
        return "manual"
    if cause == "exchange_closed":
        try:
            return "tp" if float(row.get("net_pnl") or row.get("pnl") or 0) > 0 else "sl"
        except (TypeError, ValueError):
            return "external"
    return "other"


def compute_duration_seconds(row: dict[str, Any]) -> int | None:
    raw_sec = row.get("duration_seconds")
    if isinstance(raw_sec, (int, float)) and raw_sec >= 0:
        return int(raw_sec)
    open_dt = parse_instant(row.get("open_time"))
    close_dt = parse_instant(row.get("close_time"))
    if open_dt is not None and close_dt is not None:
        return max(0, int((close_dt - open_dt).total_seconds()))
    return None


def canonicalize_ledger_row(row: Any) -> Any:
    """Attach canonical language-agnostic codes non-destructively in place."""
    if not isinstance(row, dict):
        return row
    row.setdefault("side_code", infer_side_code(row))
    row.setdefault("status_code", infer_status_code(row))
    row.setdefault("strategy_code", infer_strategy_code(row))
    if row.get("status_code") != "holding":
        row.setdefault("exit_reason_code", infer_exit_reason_code(row))
    dur = compute_duration_seconds(row)
    if dur is not None:
        row.setdefault("duration_seconds", dur)
    return row


def canonicalize_ledger_rows(rows: Any) -> Any:
    if isinstance(rows, list):
        for row in rows:
            canonicalize_ledger_row(row)
    return rows
