"""Prometheus metric collectors for ASTRA operational sources (read-only, fail-soft)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astra_backend.sqlite_kit import open_sqlite, sql_placeholders

_logger = logging.getLogger(__name__)

RISK_LIMIT_NAMES: Tuple[Tuple[str, str], ...] = (
    ("max_leverage", "MAX_LEVERAGE"),
    ("min_leverage", "MIN_LEVERAGE"),
    ("max_margin_equity_ratio", "MAX_MARGIN_EQUITY_RATIO"),
    ("single_asset_equity_ratio", "SINGLE_ASSET_EQUITY_RATIO"),
    ("max_single_asset_margin_usdt", "MAX_SINGLE_ASSET_MARGIN"),
    ("min_risk_reward_ratio", "MIN_RISK_REWARD_RATIO"),
    ("max_risk_reward_ratio", "MAX_RISK_REWARD_RATIO"),
    ("min_entry_confidence", "MIN_ENTRY_CONFIDENCE"),
    ("max_daily_loss_usdt", "MAX_DAILY_LOSS_USDT"),
    ("daily_loss_equity_ratio", "DAILY_LOSS_EQUITY_RATIO"),
    ("max_total_exposure_usdt", "MAX_TOTAL_EXPOSURE_USDT"),
    ("portfolio_risk_budget_usdt", "PORTFOLIO_RISK_BUDGET_USDT"),
    ("max_same_direction_positions", "MAX_SAME_DIRECTION_POSITIONS"),
    ("time_stop_hours", "TIME_STOP_HOURS"),
)

_BACKLOG_STATES: Tuple[str, ...] = (
    "submitted",
    "submit_unverified",
    "order_unresolved",
    "pending",
    "partially_filled",
)
_UNPROTECTED_STATES: Tuple[str, ...] = ("missing", "failed", "unverified", "degraded")
_DELIVERY_BACKLOG_STATES: Tuple[str, ...] = ("pending", "retry", "failed")


def _number(value: Any) -> Optional[float]:
    """只输出有限数：NaN/Inf 会让部分抓取器整条丢弃，故一律降级为 None。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_utc_seconds(text: Any) -> Optional[float]:
    """`venue_health.json` 的 `updated_utc`（"YYYY-MM-DD HH:MM:SS"，UTC）→ epoch 秒。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        stamp = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return stamp.timestamp()


def collect_venue_health(data_dir: Path) -> Optional[Dict[str, Any]]:
    """读 `data/venue_health.json`；文件缺失/损坏返回 None（由调用方标 source_ok=0）。"""
    try:
        payload = json.loads((Path(data_dir) / "venue_health.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    venues = payload.get("venues")
    return {
        "updated_utc": payload.get("updated_utc"),
        "package_count": payload.get("package_count"),
        "venues": venues if isinstance(venues, dict) else {},
    }


def collect_model_stats(store: Any) -> Optional[Dict[str, Any]]:
    """取大模型调用汇总（结构化数字，不含任何 prompt/响应/fingerprint）。"""
    try:
        stats = store.model_stats()
    except Exception:
        return None
    if not isinstance(stats, dict):
        return None
    out = dict(stats)
    breakdown_fn = getattr(store, "model_stats_breakdown", None)
    if callable(breakdown_fn):
        try:
            bd = breakdown_fn()
            if isinstance(bd, dict):
                out["by_model"] = list(bd.get("by_model") or [])
                out["total_estimated_cost_usd"] = bd.get("total_estimated_cost_usd")
        except Exception as exc:
            _logger.debug("model_stats_breakdown skipped in metrics: %s", exc)
    return out


def collect_risk_limits(module: Any = None) -> Optional[Dict[str, float]]:
    """按白名单读风控生效值；取不到的键**跳过**（绝不补 0 冒充阈值）。"""
    if module is None:
        try:
            from scripts import risk_constants as module  # type: ignore[no-redef]
        except Exception:
            try:
                import risk_constants as module  # type: ignore[no-redef]
            except Exception:
                return None
    out: Dict[str, float] = {}
    for metric_name, attr in RISK_LIMIT_NAMES:
        try:
            raw = getattr(module, attr)
        except Exception as exc:
            _logger.debug("Risk limit %s unavailable: %s", attr, exc)
            continue
        if isinstance(raw, bool):
            raw = 1.0 if raw else 0.0
        num = _number(raw)
        if num is not None:
            out[metric_name] = num
    return out or None


def collect_market_data_health(path: Path) -> Optional[Dict[str, Any]]:
    """读 worker 写的行情取数健康快照（`data/market_data_health.json`）。"""
    try:
        try:
            from scripts import market_data_health as _mdh
        except Exception:
            import market_data_health as _mdh  # type: ignore[no-redef]
        payload = _mdh.load_snapshot(str(path))
    except Exception:
        return None
    return payload or None


def collect_cycle_disclosure(path: Path) -> Optional[Dict[str, Any]]:
    """读取 worker 写入的周期披露快照（`data/cycle_disclosure.json`）；缺失或损坏返回 None。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except Exception:
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _event_key(item: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """事件身份 = (`ts`, `instId`) —— 更正行用它指向被更正的原行。"""
    if not isinstance(item, dict):
        return None
    ts = str(item.get("ts") or "")
    inst = str(item.get("instId") or item.get("inst") or "")
    if not ts or not inst:
        return None
    return (ts, inst)


def collect_scale_out_events(path: Path) -> Optional[Dict[str, Any]]:
    """读取分批止盈事件流水（data/scale_out_events.jsonl）；文件不可读时返回 None。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except Exception:
        return None
    rows: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception as exc:
            _logger.debug("Skipped malformed scale_out_events line: %s", exc)
            continue
        if isinstance(item, dict):
            rows.append(item)
    by_mode: Dict[str, int] = {}
    for item in rows:
        mode = str(item.get("mode") or "unknown")
        by_mode[mode] = by_mode.get(mode, 0) + 1
    corrected_keys = set()
    for item in rows:
        if str(item.get("mode") or "") != "correction":
            continue
        fixes = item.get("fixes") or {}
        key = _event_key(fixes)
        if key:
            corrected_keys.add(key)
    realized = 0.0
    corrected = 0
    for item in rows:
        if str(item.get("mode") or "") == "correction":
            corrected += 1
            try:
                realized += float(item.get("realized_pnl") or 0.0)
            except (TypeError, ValueError) as exc:
                _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if _event_key(item) in corrected_keys:
            continue
        try:
            realized += float(item.get("realized_pnl") or 0.0)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
    return {
        "total": len(rows),
        "by_mode": by_mode,
        "realized_pnl": round(realized, 4),
        "corrected": corrected,
        "last": (rows[-1] if rows else None),
    }


def collect_parity_audit(path: Path) -> Optional[Dict[str, Any]]:
    """读取实盘与回测一致性审计最新快照（`data/parity_audit_latest.json`）；缺失或损坏返回 None。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def collect_market_stream_health(path: Path) -> Optional[Dict[str, Any]]:
    """读行情流健康快照（`data/market_stream_health.json`，探测进程写、这里读）。"""
    try:
        try:
            from scripts import market_stream as _ms
        except Exception:
            import market_stream as _ms  # type: ignore[no-redef]
        payload = _ms.load_snapshot(str(path))
    except Exception:
        return None
    return payload or None


def collect_protection_orphans(cache_payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """从**面板缓存**里汇总各所孤儿保护腿。"""
    if not isinstance(cache_payload, dict):
        return None
    positions = cache_payload.get("positions")
    if not isinstance(positions, list):
        return None
    out: Dict[str, Any] = {}
    for row in positions:
        if not isinstance(row, dict):
            continue
        info = row.get("protectionOrphans")
        venue = str(row.get("venue") or "").strip().lower()
        if not venue or not isinstance(info, dict):
            continue
        if info.get("readable") is False:
            out.setdefault(
                venue,
                {
                    "readable": False,
                    "candidates": None,
                    "unattributed": None,
                    "side_mismatch": None,
                    "size_mismatch": None,
                    "foreign": None,
                    "unparsed": None,
                    "ledger_evidence": None,
                },
            )
            continue
        if info.get("readable") is not True:
            continue
        attributed = info.get("attributed") if isinstance(info.get("attributed"), list) else []
        unattributed = info.get("unattributed") if isinstance(info.get("unattributed"), list) else []
        foreign = info.get("foreignCount")
        unparsed = info.get("unparsedCount")
        side_mism = info.get("sideMismatch") if isinstance(info.get("sideMismatch"), list) else []
        size_mism = info.get("sizeMismatch") if isinstance(info.get("sizeMismatch"), list) else []
        out[venue] = {
            "readable": True,
            "candidates": len(attributed),
            "unattributed": len(unattributed),
            "side_mismatch": len(side_mism),
            "size_mismatch": len(size_mism),
            "foreign": foreign if isinstance(foreign, int) else None,
            "unparsed": unparsed if isinstance(unparsed, int) else None,
            "ledger_evidence": info.get("ledgerRows") == "ok",
        }
    return out or None


def collect_protection_watchdog(path: Path) -> Optional[Dict[str, Any]]:
    """读取 `data/protection_watchdog_state.json`（可选源，缺失/损坏返回 None）。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    out: Dict[str, Any] = {}
    ts = _number(payload.get("ts"))
    if ts is not None:
        out["ts"] = ts
    if "checked_positions" in payload:
        checked = _number(payload.get("checked_positions"))
        if checked is not None:
            out["checked_positions"] = checked
    for list_key, out_key in (
        ("repaired", "repaired_count"),
        ("renewed", "renewed_count"),
        ("warnings", "warnings_count"),
        ("errors", "errors_count"),
    ):
        raw_val = payload.get(list_key)
        if isinstance(raw_val, list):
            out[out_key] = len(raw_val)
    return out or None


def collect_circuit_breaker(path: Path) -> Optional[Dict[str, Any]]:
    """读取 `data/circuit_breaker.json`（可选源，缺失/损坏返回 None）。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    exp = _number(payload.get("expires_at_ts"))
    return {
        "active": bool(payload.get("active")) or str(payload.get("status") or "").strip().lower() == "triggered",
        "expires_at_ts": exp if exp is not None else 0.0,
    }


def collect_execution_backlog(
    trace_db_path: Path,
    gateway_db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """只读统计订单意图与事件投递积压（可选源，库缺失/不可读返回 None，用完立即关闭连接）。"""
    out: Dict[str, Any] = {}
    t_path = Path(trace_db_path)
    if t_path.is_file():
        try:
            with open_sqlite(t_path, timeout=1.0, readonly=True) as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_intents'"
                ).fetchone()
                if has_table is not None:
                    counts = {s: 0 for s in _BACKLOG_STATES}
                    placeholders = sql_placeholders(len(_BACKLOG_STATES))
                    sql_states = (
                        f"SELECT state, COUNT(*) FROM order_intents WHERE state IN ({placeholders}) GROUP BY state"
                    )
                    for state, cnt in conn.execute(sql_states, _BACKLOG_STATES):
                        counts[str(state)] = int(cnt)
                    u_placeholders = sql_placeholders(len(_UNPROTECTED_STATES))
                    sql_unprotected = (
                        f"SELECT COUNT(*) FROM order_intents WHERE protection_state IN ({u_placeholders})"
                    )
                    unprotected_row = conn.execute(sql_unprotected, _UNPROTECTED_STATES).fetchone()
                    out["order_intents"] = counts
                    out["unprotected_intents"] = int(unprotected_row[0]) if unprotected_row else 0
        except Exception as exc:
            _logger.debug("Trace metrics collection skipped: %s", exc)

    if gateway_db_path is not None:
        g_path = Path(gateway_db_path)
        if g_path.is_file():
            try:
                with open_sqlite(g_path, timeout=1.0, readonly=True) as conn:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'"
                    ).fetchone()
                    if has_table is not None:
                        d_counts = {s: 0 for s in _DELIVERY_BACKLOG_STATES}
                        d_placeholders = sql_placeholders(len(_DELIVERY_BACKLOG_STATES))
                        sql_deliveries = (
                            f"SELECT status, COUNT(*) FROM deliveries WHERE status IN ({d_placeholders}) GROUP BY status"
                        )
                        for st, cnt in conn.execute(sql_deliveries, _DELIVERY_BACKLOG_STATES):
                            d_counts[str(st)] = int(cnt)
                        out["deliveries"] = d_counts
            except Exception as exc:
                _logger.debug("Gateway delivery metrics collection skipped: %s", exc)

    return out or None


def collect_shared_signal_status(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """只读采集跨所共享信号总线状态（fail-soft，不含文件路径）。"""
    try:
        from astra_backend.brain.shared_signal import build_shared_signal_status

        return build_shared_signal_status(now_s=now, include_topology=True)
    except Exception as exc:
        _logger.debug("Shared signal status collection skipped: %s", exc)
        return None
