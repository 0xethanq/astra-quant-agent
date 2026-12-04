"""入场闸门统一入口（顺序执行同向敞口检查与持仓模式核验，IO 由调用方注入）。"""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

__all__ = ["venue_entry_gate"]


def _resolve(value: Any) -> Any:
    """惰性探针契约：值或零参可调用。

    惰性是有意的：本仓明确要求「闸门拒单时**不产生额外网络调用**」——
    若在进闸门前就把模式探针跑掉，静态拒单也会去触网。
    """
    return value() if callable(value) else value


def venue_entry_gate(
    *,
    venue: str,
    asset: str,
    exposure_fail: Optional[Dict[str, Any]] = None,
    position_mode: Any = None,
    declared_modes: Sequence[str] = (),
    entry_ready_modes: Sequence[str] = (),
    mode_checked: bool = False,
    mode_hazard: str = "",
    mode_hazards: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """共用的入场闸门。`None` = 全部通过；否则返回拒单载荷。

    ### 入参（全部由调用方备好 —— 本函数零 IO、零 import 期绑定）

    - `exposure_fail`：调用方用 `risk_gates.check_total_exposure(...)` **算好的结果**
      （已含 `positions_reader` 与 fail-closed 语义）。传 `None` 表示无敞口问题。
      之所以把 IO 留在调用方：持仓读取是**多条网络路径 + fail-closed 抛错**，
      塞进纯函数会让"读不到"与"没有敞口"两种情形难以分辨。
    - `position_mode`：**可以是值，也可以是零参可调用**（惰性探针）。
    - `mode_checked`：调用方是否**真的实现了**只读模式探测。`False` ⇒ 跳过体检。
      这是刻意的不对称：适配器没实现 `detect_position_mode` 时，
      「声明了就体检、探测不到就拒」会**直接把该所新开仓全部停掉**。
    """
    # ① 同向敞口（**拒**不是夹；超限说明不该再开）
    if exposure_fail is not None:
        return exposure_fail

    # ② 持仓模式只读体检（本系统**永不自动切换**用户账户的持仓模式）
    if mode_checked:
        mode = str(_resolve(position_mode) or "unknown").strip().lower()
        declared = tuple(str(m) for m in (declared_modes or ()))
        ready = tuple(str(m) for m in (entry_ready_modes or ()))
        if mode not in declared:
            return {"stage": "position_mode",
                    "detail": (f"{asset} 无法只读确认持仓模式（探测={mode}，该所声明支持="
                               f"{'/'.join(declared)}）——禁新开仓；"
                               f"本系统不自动切换账户模式"),
                    "venue": venue, "position_mode": mode}
        if ready and mode not in ready:
            hazard = ((mode_hazards or {}).get(mode) or mode_hazard
                      or "该模式下单/保护腿载荷未核验")
            return {"stage": "position_mode",
                    "detail": (f"{asset} 账户持仓模式={mode}（{hazard}）——本系统仅在 "
                               f"{'/'.join(ready)} 下核验过下单与保护腿载荷，禁新开仓；"
                               "请在交易所侧改回受支持模式或人工处理"),
                    "venue": venue, "position_mode": mode}
    return None
