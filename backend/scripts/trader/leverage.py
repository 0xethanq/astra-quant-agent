"""AI 决策盘口的杠杆夹取。

按固定顺序执行 `clamp_ai_leverage`：先将杠杆限制在全局 `[MIN_LEVERAGE, MAX_LEVERAGE]` 区间，
再以池内单标的上限 `inst_lever_cap` 收紧，返回 `(leverage, tightened)`。
"""
from __future__ import annotations


def clamp_ai_leverage(ai_lever, *, min_leverage, max_leverage, inst_lever_cap):
    """把 AI 杠杆夹进配置区间，再用池内单标的上限收紧。

    逐字保留原实现的语义：

    - 下限：`min(max(ai_lever, float(MIN_LEVERAGE or 0.0) or 1.0), float(MAX_LEVERAGE or 20.0))`
      —— 注意 `MIN_LEVERAGE or 0.0` 后还有 `or 1.0`：**配置缺省或为 0 时兜底到 1x**，
      而不是 0x；`MAX_LEVERAGE` 缺省兜底到 20x。
    - `inst_lever_cap <= 0` 视为"无池内上限"，不收紧（原实现即如此）。
    - 池值收紧**不做下限保护** —— 若池值本身低于 `MIN_LEVERAGE`，结果就低于下限。
      这是原实现的行为（池文件是本地可信配置），此处**原样保留**，不擅自"修好"。

    参数全部入参，不在 import 期绑定风控常量 —— 门面会被
    `pin_baseline_risk_env()` 原地重载（`astra_backend/README.md` §5）。
    """
    lev = min(max(ai_lever, float(min_leverage or 0.0) or 1.0),
              float(max_leverage or 20.0))
    tightened = False
    if inst_lever_cap > 0 and lev > inst_lever_cap:
        lev = inst_lever_cap
        tightened = True
    return lev, tightened
