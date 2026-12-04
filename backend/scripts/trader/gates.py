"""单笔保证金闸门与 TradFi 交易时段判定。

提供 `order_margin_gate`、`equity_margin_cap` 与 `is_tradfi_market_liquid`，
全部风控常量在调用期从门面传入，以确保配置重载与测试 patch 生效。
"""
import datetime


def order_margin_gate(planned_margin: float, *, size: float, price: float, ct_val: float,
                      leverage: float, usdt_available: float,
                      max_single_asset_margin=None, max_margin_equity_ratio=None) -> float:
    """OKX 下单保证金闸门。

    「可用余额占比硬顶 / 单标的绝对封顶 / 已夹张数隐含额」就会全部失效
    （配置硬顶 20%、单标的绝对封顶 600U 形同虚设）。

    生效口径 = min(AI 计划额, 执行层已夹张数隐含保证金, 权益×占比, 单标的绝对封顶)。
    权益不可得（缺失≠0）时不臆造占比上限，但仍受绝对封顶与张数隐含额约束。
    """
    # 注入项解析：门面显式传；为兼容按 AST 抽取本函数体的隔离调用，None 时回退
    # 到 globals() 的同名值（不要写默认值常量 —— 那会固化成 import 期快照）。
    if max_single_asset_margin is None or max_margin_equity_ratio is None:
        _g = globals()
        if max_single_asset_margin is None:
            max_single_asset_margin = _g["MAX_SINGLE_ASSET_MARGIN"]
        if max_margin_equity_ratio is None:
            max_margin_equity_ratio = _g["MAX_MARGIN_EQUITY_RATIO"]
    lev = max(1.0, float(leverage or 1.0))
    try:
        size_implied = max(0.0, float(size) * float(ct_val) * float(price)) / lev
    except (TypeError, ValueError):
        size_implied = 0.0
    try:
        planned = max(0.0, float(planned_margin or 0.0))
    except (TypeError, ValueError):
        planned = 0.0
    caps = [c for c in (planned if planned > 0 else size_implied, size_implied,
                        float(max_single_asset_margin or 0.0)) if c > 0]
    try:
        equity = float(usdt_available or 0.0)
    except (TypeError, ValueError):
        equity = 0.0
    if equity > 0:
        caps.append(equity * max_margin_equity_ratio)
    return round(min(caps), 4) if caps else 0.0


def equity_margin_cap(usdt_available: float, *, max_margin_equity_ratio=None) -> float:
    """权益占比硬顶（0 = 权益不可得 → 不臆造上限，仅由绝对封顶兜底）。"""
    if max_margin_equity_ratio is None:
        max_margin_equity_ratio = globals()["MAX_MARGIN_EQUITY_RATIO"]
    try:
        equity = float(usdt_available or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(equity * max_margin_equity_ratio, 4) if equity > 0 else 0.0


def is_tradfi_market_liquid(asset_type: str) -> bool:
    """Strict US Regular Trading Window (BJ 21:30 ~ 次日 04:00)"""
    if asset_type in ["crypto", "commodity"]:
        return True
    
    tz_bj = datetime.timezone(datetime.timedelta(hours=8))
    now_bj = datetime.datetime.now(tz_bj)
    weekday = now_bj.weekday()
    hour = now_bj.hour
    minute = now_bj.minute

    # Weekend check
    if weekday == 5 and hour >= 5: return False
    if weekday == 6: return False
    if weekday == 0 and (hour < 21 or (hour == 21 and minute < 30)): return False

    # Mon-Fri Core Hours
    if (hour == 21 and minute >= 30) or (hour >= 22) or (hour < 4):
        return True
    return False
