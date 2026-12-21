"""场所视角查询与平仓确认状态判定。

提供 `query_positions`、`venue_execution_ready`、`fetch_other_venue_positions`、
`_venue_health_stamp` 与 `close_position_confirmed`；依赖及状态集合（含 `_BROKEN_VENUES` 引用）
均在调用期由门面传入，非活跃场所持仓一律只读拒绝。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple


from astra_backend.editions import active_venue as _active_venue
from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def query_positions(
                              *,
                              okx_rest) -> Tuple[bool, List[Dict[str, Any]], str]:
    """Distinguish an exchange-confirmed empty account from a failed query."""
    try:
        rows = okx_rest.positions()
    except Exception as exc:
        return False, [], f"invalid positions response: {exc}"
    return True, rows, ""


def venue_execution_ready(venue: str, environment: str,
                              *,
                              venue_registry,
                              current_environment,
                              _BROKEN_VENUES) -> bool:
    """该所在该资金环境下能否真实下单——一律读 registry/能力表，不写死场所名单。"""
    key = str(venue or "").strip().lower()
    try:
        if not venue_registry.is_registered(key):
            return False
        if key == _active_venue():
            env = current_environment()
            return bool(env.configured) and str(env.mode) == str(environment)
        # 当前周期认证失败记入 _BROKEN_VENUES 的场所不参与可执行路由
        if key in _BROKEN_VENUES:
            return False
        return bool(venue_registry.execution_open(key, environment))
    except Exception as exc:
        _out_log.warning("[选所路由] warn 场所 %s 能力表读取失败，按不可执行处理: %s", key, exc)
        return False


def fetch_other_venue_positions(environment: str,
                              *,
                              venue_registry,
                              venue_execution_ready) -> Tuple[bool, Dict[str, List[Dict[str, Any]]], str]:
    """跨所持仓快照（多所封顶用）：非 OKX 且已开闸场所的活跃持仓。

    登记场所集今天已经收敛为 `{"okx"}` ⇒ 本函数结构性返回 `(True, {}, "")`：
    OKX 自身的仓位走直签链路单独计数，不重复计入这里。保留本函数是为了守住
    "多所"这一层的接口形状（将来重新登记新所即自动生效）。

    语义（fail-closed）：
    - 返回 (ok, {venue: [normalized_pos...]}, error)。任一开闸所读取失败 →
      ok=False，调用方本周期禁止新增开仓（宁可不计数错杀，不可漏计超卖）；
    - 未开闸所不参与读取也不构成失败（结构性无仓位来源）；
    - 孤儿持仓纪律：本函数**只计数不处置**——外所来源不明的仓可能是用户
      手动仓位，绝不清算，仅 warn 提示并占用额度；
    - 每所单次读取，异常捕获后连同场所名返回，不静默吞。
    """
    snapshot: Dict[str, List[Dict[str, Any]]] = {}
    try:
        names = list(venue_registry.registered_venues())
    except Exception as exc:
        return False, {}, f"registry 场所清单不可用: {exc}"
    active_venue = _active_venue()
    for name in names:
        if name == active_venue:
            continue
        if not venue_execution_ready(name, environment):
            continue
        try:
            # 通过 adapter_environment 规范化映射场所环境参数
            from astra_backend.close_intent import adapter_environment as _adapter_env
            ad = venue_registry.get_adapter(name, environment=_adapter_env(name, environment or ""))
            rows = ad.positions() or []
            live = [p for p in rows if abs(float(p.get("size_signed") or 0)) > 1e-12]
            snapshot[name] = live
            # 保持查询静默，逐仓日志由主周期聚合打印
        except Exception as exc:
            return False, {}, f"{name} 持仓读取失败: {exc}"
    return True, snapshot, ""


def _venue_health_stamp(
                              *,
                              VENUE_HEALTH_FILE) -> Tuple[Optional[str], Dict[str, Any]]:
    """venue_health.json → (UTC ISO 观测时刻 | None, venues 观测表)。

    缺文件/坏文件 → (None, {})：跨所观测不存在，绝不编造新鲜度。
    """
    try:
        with open(VENUE_HEALTH_FILE, "r", encoding="utf-8") as handle:
            raw = json.load(handle) or {}
        venues = raw.get("venues") if isinstance(raw.get("venues"), dict) else {}
        stamp = str(raw.get("updated_utc") or "").strip()
        if stamp:
            # 文件里是 "YYYY-MM-DD HH:MM:SS" 的 UTC 时刻，补 T/Z 供路由按 UTC 解析
            stamp = stamp.replace(" ", "T")
            if not stamp.endswith("Z"):
                stamp += "Z"
            return stamp, venues
    except Exception as exc:
        _logger.warning("Failed to read venue_health.json: %s", exc)
    return None, {}


def close_position_confirmed(inst_id: str, pos_side: str, before_size: float, venue: Optional[str] = None,
                              *,
                              okx_rest,
                              current_environment,
                              query_positions,
                              fetch_other_venue_positions) -> Tuple[bool, str]:
    """Close a position and verify at the exchange before changing local state."""
    active_venue = _active_venue()
    target_venue = str(venue or active_venue).lower()
    if target_venue != active_venue:
        if active_venue == "okx":
            return False, (f"{target_venue.upper()} 场所已移除，跳过平仓确认"
                           f"（只读容错：本系统为 OKX 专用）")
        return False, (f"{target_venue.upper()} 场所非当前专版({active_venue.upper()})，跳过平仓确认"
                       f"（只读容错）")

    # Pre-cancel any conflicting pending/reduce-only orders for this instrument to release available size
    try:
        for o in okx_rest.pending_orders(inst_id):
            o_side = str(o.get("posSide", "net")).lower()
            if o_side in (pos_side.lower(), "net"):
                o_id = str(o.get("ordId") or "")
                if o_id:
                    okx_rest.cancel_order(inst_id, o_id)
    except Exception as e:
        _out_log.warning("[Close Pre-Clean] Warning cancelling pending orders for %s: %s", inst_id, e)

    # Determine actual exchange posSide (OKX net-mode accounts require posSide="net" instead of "long"/"short").
    close_pos_side = pos_side
    if target_venue == "okx" and str(pos_side).lower() in ("long", "short"):
        try:
            q_ok, q_pos, _ = query_positions()
            if q_ok:
                for p in q_pos:
                    if p.get("instId") == inst_id and abs(float(p.get("pos", 0) or 0)) > 1e-12:
                        raw_ps = str(p.get("posSide") or "").lower()
                        if raw_ps == "net":
                            close_pos_side = "net"
                            break
        except Exception as exc:
            _logger.debug("Pre-close posSide detection skipped for %s: %s", inst_id, exc)

    close_exc: Optional[Exception] = None
    bucket = int(time.time() // 60)
    ord_cl_id = "CL" + hashlib.sha256(f"{target_venue}|{inst_id}|{close_pos_side}|{bucket}".encode("utf-8")).hexdigest()[:14]
    try:
        try:
            okx_rest.close_position(inst_id, close_pos_side, td_mode="cross", auto_cxl=True, cl_ord_id=ord_cl_id)
        except TypeError:
            okx_rest.close_position(inst_id, close_pos_side, td_mode="cross", auto_cxl=True)
    except Exception as exc:
        from scripts.trader.order_dispatch import is_ambiguous_transport_error

        if not is_ambiguous_transport_error(exc):
            return False, f"close command failed: {exc}"
        close_exc = exc

    try:
        from astra_backend.trace_store import get_trace_store

        env_info = current_environment()
        get_trace_store().upsert_order_intent(
            client_order_id=ord_cl_id,
            intent_id=f"close_{ord_cl_id}",
            cycle_id="",
            account_key=str(getattr(env_info, "identity", "") or "default"),
            venue=target_venue,
            environment=str(getattr(env_info, "mode", "") or "live"),
            inst_id=inst_id,
            side="sell" if str(pos_side).lower() == "long" else "buy",
            pos_side=close_pos_side,
            order_type="market_close",
            intent_kind="close",
            requested_sz=abs(float(before_size or 0.0)),
            state="ambiguous" if close_exc is not None else "submitted",
            protection_state="not_applicable",
        )
    except Exception as trace_exc:
        _logger.debug("Close order_intent trace skipped for %s: %s", inst_id, trace_exc)

    saw_successful_query = False
    last_remaining = abs(float(before_size or 0.0))
    # Progressive polling backoff (0.15s, 0.3s, 0.5s, 0.7s, 0.9s, 1.0s) cuts median close latency while verifying ambiguous errors.
    poll_delays = (0.15, 0.3, 0.5, 0.7, 0.9, 1.0) if close_exc is None else (0.3, 0.7)
    for delay in poll_delays:
        time.sleep(delay)
        query_ok, positions, query_error = query_positions()
        if not query_ok:
            continue
        saw_successful_query = True
        remaining = 0.0
        for position in positions:
            # 净持仓模式下 posSide 为 "net"，匹配时统一兼容 {pos_side, "net"}
            if (position.get("instId") == inst_id
                    and str(position.get("posSide", "net")).lower() in {pos_side, "net"}):
                remaining = abs(float(position.get("pos", 0) or 0))
                break
        last_remaining = remaining
        if remaining < max(1e-12, abs(before_size) * 0.001):
            return True, "exchange position closed"
    if close_exc is not None:
        return False, f"close command failed: {close_exc}"
    if not saw_successful_query:
        return False, "position verification failed: no successful exchange response"
    return False, f"exchange still reports an open position after close request (before={before_size}, remaining={last_remaining:g})"

