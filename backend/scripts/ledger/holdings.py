"""持仓行构造判定助手（`scripts/ledger/` 组件）。

提供净模式/双向模式持仓方向判定 `judge_position_side` 与持仓时长格式化
`format_holding_duration`，两函数均为纯计算且不执行 I/O。
"""
def judge_position_side(*,
        p,
        side_raw):
    # 审计 C8：net-mode 行 posSide="net"，旧式 `"long" in side_raw` 恒 False
    # → 净模式多仓被系统性标成"空"（策略/追踪 join 全错位）。按符号回退判向，
    # 符号不可判 → 诚实标"未知"，绝不猜。
    if "long" in side_raw:
        side = "多"
    elif "short" in side_raw:
        side = "空"
    else:
        try:
            _signed = float(p.get("pos", 0) or 0)
        except (TypeError, ValueError):
            _signed = 0.0
        side = "多" if _signed > 0 else ("空" if _signed < 0 else "未知")
    return side


def format_holding_duration(*,
        datetime,
        open_time,
        tz_bj):
    try:
        # 兼容历史墙上文本（按注入的 tz_bj 解释）与新的带 offset ISO-8601。
        import datetime as _real_dt
        raw = str(open_time or "").strip()
        try:
            t1 = _real_dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if t1.tzinfo is None:
                t1 = t1.replace(tzinfo=tz_bj)
        except ValueError:
            t1 = datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz_bj)
        now_dt = datetime.datetime.now(tz_bj)
        dur_mins = max(0, int((now_dt - t1).total_seconds() / 60))
        duration_str = f"{dur_mins}分钟" if dur_mins < 60 else f"{dur_mins//60}时{dur_mins%60}分"
    except Exception:
        duration_str = "--"
    return duration_str


def purge_stale_holding_rows(*,
        _holding_rows,
        _queried_venues,
        trades_map):
    # 幽灵持仓清理：台账 holding 行必须以「本轮成功取数的场所的实时持仓」为准，
    # 及时移除已平仓但残留的旧 holding 行。
    # 仅对 _queried_venues 内的场所生效：取数失败的场所保守保留旧行（缺失≠已平仓）。
    _live_holding_ids = {t["id"] for t in _holding_rows}
    _purged_holdings = []
    for _oid in [k for k, v in trades_map.items()
                 if isinstance(v, dict) and v.get("status") == "holding"
                 and str(v.get("venue") or "").lower() in _queried_venues
                 and k not in _live_holding_ids]:
        trades_map.pop(_oid)
        _purged_holdings.append(_oid)
    return _purged_holdings
