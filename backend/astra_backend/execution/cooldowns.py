"""止损冷却读写与判定（仅依赖标准库；路径与时长由调用方在调用期传入以保证测试注入生效）。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
import logging
_logger = logging.getLogger(__name__)


REENTRY_EVIDENCE_SECONDS = 2 * 60 * 60
_REENTRY_STOP_REASONS = ("硬止损", "4H吊灯止损", "云端止损冷却", "入场结构失效", "逆势减险")


def recent_reentry_stops(cooldown_file, *, environment, account, now_ms):
    """Read recent directional exits that require a new entry confirmation."""
    rows, corrupt = read_stop_cooldowns_state(cooldown_file)
    recent = {}
    for key, row in rows.items():
        if not isinstance(row, dict) or row.get("reason") not in _REENTRY_STOP_REASONS:
            continue
        if row.get("environment") not in (None, "", environment):
            continue
        if row.get("account") not in (None, "", account):
            continue
        ts = row.get("ts")
        if type(ts) is not int:
            continue
        stopped_ms = ts * 1000
        if 0 <= now_ms - stopped_ms < REENTRY_EVIDENCE_SECONDS * 1000:
            inst_k = str(row.get("instId") or "")
            side_k = str(row.get("side") or "").lower()
            norm_key = f"{inst_k}_{side_k}" if (inst_k and side_k) else (key.split(":", 1)[1] if ":" in str(key) else str(key))
            prev = recent.get(norm_key)
            if prev is None or stopped_ms > prev["stopped_ms"]:
                recent[norm_key] = {"stopped_ms": stopped_ms, "reason": row["reason"]}
    return recent, corrupt


def read_stop_cooldowns_state(cooldown_file) -> Tuple[Dict[str, Any], bool]:
    """读冷却文件，返回 `(data, corrupt)`。

    ⚠️ **损坏与缺失不同权**：

    - 文件**不存在** → `({}, False)`：真的没有冷却记录；
    - 文件存在但**解析失败 / 不是 dict** → `({}, True)`：
    不可判定，调用方必须按「仍在冷却」fail-closed。
    """
    path = Path(cooldown_file)
    if not os.path.exists(path):
        return {}, False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}, True
        return data, False
    except Exception:
        return {}, True


def _resolve_env_axis(env: Optional[str] = None) -> str:
    """Callers inject the frozen trading environment. Unknown means check both axes."""
    return str(env or "").strip().lower()


def _cooldown_keys(inst_id: str, side: str, environment: Optional[str]) -> Tuple[str, str]:
    legacy_key = f"{inst_id}_{side}"
    env_axis = _resolve_env_axis(environment)
    scoped_key = f"{env_axis}:{legacy_key}" if env_axis else legacy_key
    return scoped_key, legacy_key


def is_in_stop_cooldown(inst_id: str, side: str, cooldown_file,
                        cooldown_seconds: int, environment: Optional[str] = None) -> bool:
    """`inst_id` 的 `side` 方向是否仍在止损冷却期内。

    ⚠️ fail-closed：读取状态 corrupt 时返回 `True`（不放松）。
    ⚠️ `cooldowns[key].get("ts", 0)` 保留原语义：缺 `ts` 的条目按 epoch 0 计算，
    即**视为早已过期**。（这是既有的怪癖行为，勿"顺手"改成 fail-closed。）
    """
    cooldowns, corrupt = read_stop_cooldowns_state(cooldown_file)
    if corrupt:
        return True  # 不可判定=不放松：损坏按仍在冷却处理
    query_env = _resolve_env_axis(environment)
    scoped_key, legacy_key = _cooldown_keys(inst_id, side, environment)
    keys = (scoped_key, legacy_key) if query_env else (legacy_key, f"demo:{legacy_key}", f"live:{legacy_key}")
    for key in dict.fromkeys(keys):
        if key not in cooldowns:
            continue
        rec = cooldowns[key]
        if not isinstance(rec, dict):
            continue
        item_env = str(rec.get("environment") or "").lower()
        # 环境隔离：记录与当前环境明确不同时不生效，缺环境标签的历史记录保守生效
        if item_env and query_env and item_env != query_env:
            continue
        rem_sec = cooldown_seconds - (int(time.time()) - rec.get("ts", 0))
        if rem_sec > 0:
            return True
    return False


def load_stop_cooldowns(cooldown_file) -> Dict[str, Any]:
    """兼容旧契约的**只读展示面**：只返回数据，丢弃 corrupt 标记。

    ⚠️ 风控判断路径一律走 `is_in_stop_cooldown` / `read_stop_cooldowns_state`，
    不要用本函数做放开判定（它拿不到 corrupt 信号）。
    """
    return read_stop_cooldowns_state(cooldown_file)[0]

def add_stop_cooldown(inst_id: str, side: str, cooldown_file, *, reason: str = "止损冷却",
                      atomic_write_json, log=print, environment: Optional[str] = None,
                      account: Optional[str] = None, lock=None) -> None:
    """登记止损冷却（状态文件损坏时拒绝合并写回以保全现场，落盘失败仅告警）。"""
    args = (inst_id, side, cooldown_file, reason, atomic_write_json, log, environment, account)
    if lock is None:
        return _record_stop(*args)
    with lock(cooldown_file):
        return _record_stop(*args)


def _record_stop(inst_id, side, cooldown_file, reason, atomic_write_json, log, environment, account):
    cooldowns, corrupt = read_stop_cooldowns_state(cooldown_file)
    if corrupt:
        log(f"[止损冷却] CRITICAL 状态文件损坏，拒绝合并写回以保全现场"
            f"（期间所有标的按『仍在冷却』fail-closed）: {cooldown_file}")
        return
    env_norm = str(environment).strip().lower() if (environment is not None and str(environment).strip()) else ""
    key = f"{env_norm}:{inst_id}_{side}" if env_norm else f"{inst_id}_{side}"
    rec = {
        "instId": inst_id,
        "side": side,
        "ts": int(time.time()),
        "reason": reason,
    }
    if env_norm:
        rec["environment"] = env_norm
    if account:
        rec["account"] = account
    previous = cooldowns.get(key) or {}
    history = []
    if isinstance(previous, dict) and previous.get("account") == rec.get("account"):
        history = _stop_times(previous, rec["ts"])
    if reason in MARKET_STOPS:
        history.append(rec["ts"])
    if history:
        rec["market_stops"] = sorted(set(history))[-64:]
    cooldowns[key] = rec
    try:
        atomic_write_json(cooldown_file, cooldowns)
    except Exception as e:      # noqa: BLE001 - 冷却丢失只告警，绝不打断平仓流程
        log(f"[止损冷却] warn 落盘失败（本笔冷却丢失，依赖云端SL兜底）: {e}")


_NON_MARKET_STOP_TOKENS = ("锁利", "盈利", "止盈", "保本", "云端保护失效")


def _cluster_stop_waves(timestamps: list[int], cluster_window_seconds: int) -> list[int]:
    """Merge near-simultaneous stop-outs (one market shock) into distinct stop waves."""
    if not timestamps:
        return []
    ordered = sorted(timestamps)
    if cluster_window_seconds <= 0:
        return ordered
    waves: list[int] = [ordered[0]]
    for ts in ordered[1:]:
        if ts - waves[-1] > cluster_window_seconds:
            waves.append(ts)
        else:
            waves[-1] = ts
    return waves


def is_direction_in_streak_cooldown(
    side: str,
    cooldown_file,
    *,
    min_stops: int = 3,
    window_seconds: int = 6 * 3600,
    cooldown_seconds: int = 4 * 3600,
    cluster_window_seconds: int = 0,
    environment: Optional[str] = None,
    now_s: Optional[float] = None,
) -> Tuple[bool, int]:
    """Return (blocked, recent_stop_count) when >=min_stops symbols/waves stopped out on `side` recently."""
    side_l = str(side or "").strip().lower()
    if side_l not in ("long", "short") or not cooldown_file:
        return False, 0
    cooldowns, corrupt = read_stop_cooldowns_state(cooldown_file)
    if corrupt:
        return True, min_stops
    now = int(now_s if now_s is not None else time.time())
    query_env = _resolve_env_axis(environment)
    by_symbol_ts: Dict[str, int] = {}
    for raw_key, rec in cooldowns.items():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("side") or "").strip().lower() != side_l:
            continue
        reason = str(rec.get("reason") or "").strip()
        if reason and any(tok in reason for tok in _NON_MARKET_STOP_TOKENS):
            continue
        item_env = str(rec.get("environment") or "").lower()
        if item_env and query_env and item_env != query_env:
            continue
        try:
            ts = int(rec.get("ts", 0) or 0)
        except (TypeError, ValueError) as exc:
            _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
            continue
        if ts <= 0:
            continue
        age = now - ts
        if 0 <= age <= int(window_seconds):
            inst_k = str(rec.get("instId") or "").strip().upper()
            if not inst_k:
                key_body = str(raw_key).split(":", 1)[1] if ":" in str(raw_key) else str(raw_key)
                suffix = f"_{side_l}"
                inst_k = key_body[:-len(suffix)].upper() if key_body.lower().endswith(suffix) else key_body.upper()
            prev_ts = by_symbol_ts.get(inst_k)
            if prev_ts is None or ts > prev_ts:
                by_symbol_ts[inst_k] = ts
    waves = _cluster_stop_waves(list(by_symbol_ts.values()), int(cluster_window_seconds or 0))
    if len(waves) >= int(min_stops) and (now - max(waves)) < int(cooldown_seconds):
        return True, len(waves)
    return False, len(waves)


MARKET_STOPS = (*_REENTRY_STOP_REASONS, "阶梯减险", "停滞减险")


def _stop_times(row: dict, now: int) -> list[int]:
    history = row.get("market_stops")
    stamps = list(history) if isinstance(history, list) else []
    if row.get("reason") in MARKET_STOPS:
        stamps.append(row.get("ts"))
    return [ts for ts in stamps if type(ts) is int and 0 <= now - ts < 43200]


def portfolio_pause(path, *, environment: str, account: str, side: str, now: int) -> str:
    """One hour same side, three after two waves, six globally after three."""
    rows, corrupt = read_stop_cooldowns_state(path)
    if corrupt:
        return "stop_history_unreadable"
    times = {"long": [], "short": []}
    for row in rows.values():
        if not isinstance(row, dict) or row.get("side") not in times:
            continue
        if row.get("environment") != environment or row.get("account") != account:
            continue
        times[row["side"]].extend(_stop_times(row, now))
    all_waves = _cluster_stop_waves(times["long"] + times["short"], 900)
    for a, c in zip(all_waves, all_waves[2:]):
        if c - a <= 21600 and now - c < 21600:
            return "portfolio_three_stop_waves"
    waves = _cluster_stop_waves(times[side], 900)
    for a, b in zip(waves, waves[1:]):
        if b - a <= 10800 and now - b < 10800:
            return "direction_two_stop_waves"
    return "direction_stop_pause" if waves and now - waves[-1] < 3600 else ""
