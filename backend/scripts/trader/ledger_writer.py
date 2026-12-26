"""交易台账与开仓意图写入（依赖由门面调用期注入）。"""
from __future__ import annotations

import json
import logging
import os
import time

from astra_backend.logging_setup import get_stdout_logger

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)


def record_open_intent(inst_id: str, side: str, ts_ms: int = None, *,
                       OPEN_INTENT_FILE: str, OPEN_INTENT_TTL_MS: int,
                       _atomic_write_json, entry_plan=None) -> None:
    """下单成功后记录本地开仓意图，供重启后挂单对账归属使用。"""
    from astra_backend.file_locks import file_lock

    try:
        with file_lock(OPEN_INTENT_FILE):
            intents = []
            if os.path.exists(OPEN_INTENT_FILE):
                try:
                    with open(OPEN_INTENT_FILE, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, list):
                        intents = raw
                except (ValueError, OSError):
                    intents = []  # 空文件/损坏文件：从空重建，不影响本单交易
            _now_ms = int(time.time() * 1000)
            intents = [i for i in intents
                       if isinstance(i, dict) and _now_ms - int(i.get("ts", 0) or 0) <= OPEN_INTENT_TTL_MS]
            _side_l = str(side).lower()
            intents = [i for i in intents
                       if not (str(i.get("instId")) == inst_id and str(i.get("side", "")).lower() == _side_l)]
            intent = {"instId": inst_id, "side": side, "ts": int(ts_ms or _now_ms)}
            if entry_plan:
                intent["entry_plan"] = entry_plan
                if isinstance(entry_plan, dict):
                    _ep_px = entry_plan.get("px") or entry_plan.get("limit_px") or entry_plan.get("entry_price")
                    if _ep_px is not None:
                        intent["px"] = _ep_px
                    if entry_plan.get("limit_px") is not None:
                        intent["limit_px"] = entry_plan.get("limit_px")
            intents.append(intent)
            # 原子替换写入，避免半截 JSON 导致重启用途判断失真
            _atomic_write_json(OPEN_INTENT_FILE, intents[-200:])
    except Exception as e:
        _out_log.warning("[挂单对账] 记录开仓意图失败（不影响本单交易）: %s", e)


from astra_backend.editions import active_venue as _active_venue


def record_trade(trade_data, *, LEDGER_JSON_FILE: str, _atomic_write_json,
                 record_trade_sqlite, current_environment, __version__: str):
    # G10 场所标注：按当前专版补默认 venue；setdefault 不覆盖显式值，旧调用方无感。
    trade_data.setdefault("venue", _active_venue())
    if not isinstance(trade_data, dict):
        return
    if "policy_version" not in trade_data:
        try:
            from policy_snapshot import generate_policy_snapshot
            trade_data["policy_version"] = generate_policy_snapshot().get("policy_version", f"v{__version__}@unknown")
        except Exception:
            trade_data["policy_version"] = f"v{__version__}@unknown"
    try:
        from astra_backend.file_locks import file_lock

        with file_lock(LEDGER_JSON_FILE):
            ledger = []
            if os.path.exists(LEDGER_JSON_FILE):
                with open(LEDGER_JSON_FILE, "r", encoding="utf-8") as f:
                    ledger = json.load(f)
            ledger.append(trade_data)
            # 生产台账直 open("w") 覆写 → 原子替换。读者（熔断/
            # 日报/备份/面板）不再可能撞见半截 JSON。
            _atomic_write_json(LEDGER_JSON_FILE, ledger)
    except Exception as e:
        _out_log.error("Failed to record trade to JSON: %s", e)

    try:
        if record_trade_sqlite:
            # OKX 生产写方按冻结环境写入 live|demo；环境不可证明时由 db_manager 记为 unknown_legacy
            sqlite_row = dict(trade_data)
            try:
                sqlite_row.setdefault("environment", current_environment().mode)
            except Exception as env_exc:
                _logger.warning("Failed to resolve environment for trade SQLite record: %s", env_exc)
            record_trade_sqlite(sqlite_row)
    except Exception as e:
        _out_log.error("Failed to record trade to SQLite: %s", e)

