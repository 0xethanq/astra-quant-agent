"""Prometheus 指标采集与文本 exposition 渲染（只读、fail-soft、不泄露 prompt 内容）。"""
from __future__ import annotations

import logging

_logger = logging.getLogger(__name__)

import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from astra_backend.metrics_collectors import (  # noqa: F401
    _BACKLOG_STATES,
    _DELIVERY_BACKLOG_STATES,
    _UNPROTECTED_STATES,
    _event_key,
    _number,
    _parse_utc_seconds,
    collect_circuit_breaker,
    collect_cycle_disclosure,
    collect_execution_backlog,
    collect_market_data_health,
    collect_market_stream_health,
    collect_model_stats,
    collect_parity_audit,
    collect_protection_orphans,
    collect_protection_watchdog,
    collect_risk_limits,
    collect_scale_out_events,
    collect_shared_signal_status,
    collect_venue_health,
    RISK_LIMIT_NAMES,
)

__all__ = [
    "REQUIRED_SOURCES",
    "RISK_LIMIT_NAMES",
    "build_snapshot",
    "render_prometheus",
    "collect_venue_health",
    "collect_model_stats",
    "collect_risk_limits",
    "collect_market_data_health",
    "collect_market_stream_health",
    "collect_cycle_disclosure",
    "collect_protection_watchdog",
    "collect_circuit_breaker",
    "collect_execution_backlog",
    "collect_parity_audit",
]

#: **必需数据源**：缺失即视为故障（告警据此触发）。
#: 不在此列的源是**可选**的：例如公共行情流探测平时并不常驻，若把"没在跑"也算故障，
#: 告警就会**永远在响** —— 而永远在响的告警等于没有告警（运维会学会忽略它）。
#: 故 `astra_metrics_source_ok` 带 `required` 标签，告警只盯 `required="1"`。
REQUIRED_SOURCES: Tuple[str, ...] = ("venue_health", "model_calls", "risk_limits",
                                     "market_data")


def _label_value(value: Any) -> str:
    """Prometheus label 值转义（反斜杠、双引号、换行）。"""
    text = str(value if value is not None else "")
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(value: Any) -> Optional[str]:
    num = _number(value)
    if num is None:
        return None
    if num == int(num):
        return str(int(num))
    return repr(num)


def build_snapshot(*, data_dir: Optional[Path] = None,
                   venue_health: Optional[Dict[str, Any]] = None,
                   model_stats: Optional[Dict[str, Any]] = None,
                   scale_out_events: Optional[Dict[str, Any]] = None,
                   risk_limits: Optional[Dict[str, float]] = None,
                   market_data_health: Optional[Dict[str, Any]] = None,
                   market_stream_health: Optional[Dict[str, Any]] = None,
                   cycle_disclosure: Optional[Dict[str, Any]] = None,
                   protection_orphans: Optional[Dict[str, Any]] = None,
                   protection_watchdog: Optional[Dict[str, Any]] = None,
                   circuit_breaker: Optional[Dict[str, Any]] = None,
                   execution_backlog: Optional[Dict[str, Any]] = None,
                   parity_audit: Optional[Dict[str, Any]] = None,
                   shared_signal: Optional[Dict[str, Any]] = None,
                   now: Optional[float] = None) -> Dict[str, Any]:
    """取数（可注入）。每个源独立 try，失败只影响该源的 `source_ok`。"""
    sources: Dict[str, bool] = {}

    if venue_health is None:
        try:
            from astra_backend.dependencies import DATA_DIR as _DATA_DIR
            base = Path(data_dir) if data_dir is not None else Path(_DATA_DIR)
        except Exception:
            base = Path(data_dir or "data")
        venue_health = collect_venue_health(base)
    sources["venue_health"] = venue_health is not None

    if model_stats is None:
        try:
            from astra_gateway.publisher import DB_PATH
            from astra_gateway.store import GatewayStore
            model_stats = collect_model_stats(GatewayStore(DB_PATH))
        except Exception:
            model_stats = None
    sources["model_calls"] = model_stats is not None

    if risk_limits is None:
        risk_limits = collect_risk_limits()
    sources["risk_limits"] = risk_limits is not None

    if market_data_health is None:
        try:
            from astra_backend.dependencies import DATA_DIR as _MD_DATA_DIR
            md_base = Path(data_dir) if data_dir is not None else Path(_MD_DATA_DIR)
        except Exception:
            md_base = Path(data_dir or "data")
        market_data_health = collect_market_data_health(md_base / "market_data_health.json")
    sources["market_data"] = market_data_health is not None

    if market_stream_health is None:
        try:
            from astra_backend.dependencies import DATA_DIR as _MS_DATA_DIR
            ms_base = Path(data_dir) if data_dir is not None else Path(_MS_DATA_DIR)
        except Exception:
            ms_base = Path(data_dir or "data")
        market_stream_health = collect_market_stream_health(ms_base / "market_stream_health.json")
    sources["market_stream"] = market_stream_health is not None

    if cycle_disclosure is None:
        try:
            from astra_backend.dependencies import DATA_DIR as _CD_DATA_DIR
            cd_base = Path(data_dir) if data_dir is not None else Path(_CD_DATA_DIR)
        except Exception:
            cd_base = Path(data_dir or "data")
        cycle_disclosure = collect_cycle_disclosure(cd_base / "cycle_disclosure.json")
    sources["cycle_disclosure"] = cycle_disclosure is not None
    if scale_out_events is None:
        try:
            from astra_backend.dependencies import DATA_DIR as _SO_DATA_DIR
            so_base = Path(data_dir) if data_dir is not None else Path(_SO_DATA_DIR)
        except Exception:
            so_base = Path(data_dir or "data")
        scale_out_events = collect_scale_out_events(so_base / "scale_out_events.jsonl")
    sources["scale_out"] = scale_out_events is not None

    if protection_orphans is None:
        # 面板缓存由后端进程持有；取不到 ⇒ 不发任何序列（不可判定≠0）
        try:
            import astra_backend.dashboard_cache as _dash
            protection_orphans = collect_protection_orphans(getattr(_dash, "CACHE_DATA", None))
        except Exception:
            protection_orphans = None
    sources["protection_orphans"] = protection_orphans is not None

    if data_dir is not None:
        _opt_base = Path(data_dir)
    else:
        try:
            from astra_backend.dependencies import DATA_DIR as _OPT_DATA_DIR
            _opt_base = Path(_OPT_DATA_DIR)
        except Exception:
            _opt_base = Path("data")

    if protection_watchdog is None:
        protection_watchdog = collect_protection_watchdog(_opt_base / "protection_watchdog_state.json")
    sources["protection_watchdog"] = protection_watchdog is not None

    if circuit_breaker is None:
        circuit_breaker = collect_circuit_breaker(_opt_base / "circuit_breaker.json")
    sources["circuit_breaker"] = circuit_breaker is not None

    if execution_backlog is None:
        gw_db: Optional[Path] = None
        if data_dir is None:
            try:
                from astra_gateway.publisher import DB_PATH as _GW_DB_PATH
                gw_db = Path(_GW_DB_PATH)
            except Exception:
                gw_db = None
        else:
            gw_db = _opt_base / "astra_gateway.db"
        execution_backlog = collect_execution_backlog(_opt_base / "astra_trace.db", gw_db)
    sources["execution_backlog"] = execution_backlog is not None

    if parity_audit is None:
        parity_audit = collect_parity_audit(_opt_base / "parity_audit_latest.json")
    sources["parity_audit"] = parity_audit is not None

    if shared_signal is None:
        shared_signal = collect_shared_signal_status(now=now)
    sources["shared_signal"] = shared_signal is not None

    return {
        "generated_at": float(now if now is not None else time.time()),
        "sources": sources,
        "venue_health": venue_health or {},
        "model_stats": model_stats or {},
        "scale_out": scale_out_events or {},
        "risk_limits": risk_limits or {},
        "market_data_health": market_data_health or {},
        "market_stream_health": market_stream_health or {},
        "cycle_disclosure": cycle_disclosure or {},
        "shared_signal": shared_signal or {},
        "protection_orphans": protection_orphans or {},
        "protection_watchdog": protection_watchdog or {},
        "circuit_breaker": circuit_breaker or {},
        "execution_backlog": execution_backlog or {},
        "parity_audit": parity_audit or {},
    }


def render_prometheus(snapshot: Dict[str, Any]) -> str:
    """将快照渲染为 Prometheus 0.0.4 文本 exposition（按指标族先聚合后输出，避免重复 HELP/TYPE）。"""
    families: "Dict[str, Dict[str, Any]]" = {}

    def emit(name: str, value: Any, labels: Optional[Iterable[Tuple[str, Any]]] = None,
             help_text: str = "", type_text: str = "gauge") -> None:
        text = _fmt(value)
        if text is None:
            return
        family = families.setdefault(name, {"help": help_text, "type": type_text, "lines": []})
        if labels:
            rendered = ",".join(f'{k}="{_label_value(v)}"' for k, v in labels)
            family["lines"].append(f"{name}{{{rendered}}} {text}")
        else:
            family["lines"].append(f"{name} {text}")

    emit("astra_up", 1, help_text="ASTRA 后端进程存活（恒 1；抓不到即 scrape 失败）")

    sources = snapshot.get("sources") or {}
    for source in sorted(sources):
        emit("astra_metrics_source_ok", 1 if sources.get(source) else 0,
             [("source", source), ("required", "1" if source in REQUIRED_SOURCES else "0")],
             help_text="各数据源本次取数是否成功（required=1 缺失才算故障；required=0 是可选源）")

    emit("astra_metrics_generated_at_timestamp_seconds", snapshot.get("generated_at"),
         help_text="本快照生成时刻（epoch 秒）")

    health = snapshot.get("venue_health") or {}
    updated = _parse_utc_seconds(health.get("updated_utc"))
    if updated is not None:
        emit("astra_venue_health_updated_timestamp_seconds", updated,
             help_text="场所健康快照写入时刻（epoch 秒；可算 age 判过期）")
    for venue in sorted((health.get("venues") or {})):
        info = (health.get("venues") or {}).get(venue)
        if not isinstance(info, dict):
            continue
        emit("astra_venue_instruments_ok", len(info.get("ok") or []), [("venue", venue)],
             help_text="该所本轮取数成功的标的数")
        emit("astra_venue_instruments_failed", len(info.get("failed") or {}), [("venue", venue)],
             help_text="该所本轮取数失败的标的数（>0 表示该所数据不全）")
        emit("astra_venue_latency_avg_ms", info.get("avg_ms"), [("venue", venue)],
             help_text="该所平均取数延时（毫秒）")
        emit("astra_venue_testnet", 1 if info.get("testnet") else 0, [("venue", venue)],
             help_text="该所是否演示盘（1=DEMO 数据，勿与实盘曲线混淆）")

    stats = snapshot.get("model_stats") or {}
    emit("astra_model_calls_total", stats.get("total_calls"),
         help_text="大模型调用累计次数", type_text="counter")
    emit("astra_model_calls_successful_total", stats.get("successful_calls"),
         help_text="大模型调用累计成功次数", type_text="counter")
    emit("astra_model_call_duration_ms_avg", stats.get("avg_duration_ms"),
         help_text="大模型调用平均耗时（毫秒）")
    emit("astra_model_tokens_total", stats.get("total_tokens"),
         help_text="累计 token 消耗（成本观测）", type_text="counter")
    # 前缀缓存指标：仅当存在上游上报样本时输出命中率，避免把未上报混为 0%
    emit("astra_llm_cached_tokens_total", stats.get("cached_tokens_total"),
         help_text="命中前缀缓存的累计 token 数（上游上报口径）", type_text="counter")
    emit("astra_llm_cache_hit_calls_total", stats.get("cache_hit_calls"),
         help_text="上报到缓存命中的调用次数", type_text="counter")
    emit("astra_llm_cache_reporting_calls_total", stats.get("cache_reporting_calls"),
         help_text="上游确实上报了缓存字段的调用次数（命中率分母；无上报则不可判定）", type_text="counter")
    emit("astra_llm_cache_hit_rate", stats.get("cache_hit_rate"),
         help_text="缓存命中率（%，仅统计上游有上报的调用）")
    emit("astra_model_estimated_cost_usd_total", stats.get("total_estimated_cost_usd"),
         help_text="大模型累计估算费用总计（USD）", type_text="counter")
    for mrow in stats.get("by_model") or []:
        if not isinstance(mrow, dict) or not mrow.get("model"):
            continue
        mlabel = [("model", mrow["model"])]
        emit("astra_model_calls_by_model_total", mrow.get("total_calls"), mlabel,
             help_text="按模型统计的大模型调用累计次数", type_text="counter")
        emit("astra_model_failures_by_model_total", mrow.get("failed_calls"), mlabel,
             help_text="按模型统计的大模型调用失败累计次数", type_text="counter")
        emit("astra_model_latency_avg_ms_by_model", mrow.get("avg_duration_ms"), mlabel,
             help_text="按模型统计的大模型调用平均耗时（毫秒）")
        emit("astra_model_cost_usd_by_model_total", mrow.get("estimated_cost_usd"), mlabel,
             help_text="按模型统计的大模型累计估算费用（USD）", type_text="counter")

    scale_out = snapshot.get("scale_out") or {}
    emit("astra_scale_out_executions_total", scale_out.get("total"),
         help_text="分批止盈执行次数（交易所侧腿成交 + 软件平仓，见 data/scale_out_events.jsonl）",
         type_text="counter")
    emit("astra_scale_out_realized_pnl_total", scale_out.get("realized_pnl"),
         help_text="分批止盈首批落袋的累计已实现盈亏（U）", type_text="counter")
    for _mode, _count in sorted((scale_out.get("by_mode") or {}).items()):
        emit("astra_scale_out_executions_by_mode", _count, [("mode", _mode)],
             help_text="分批止盈执行次数（按执行方式：exchange_leg=交易所侧腿 / software=15 分钟巡检平仓）",
             type_text="counter")

    for name in sorted((snapshot.get("risk_limits") or {})):
        emit("astra_risk_limit", (snapshot.get("risk_limits") or {}).get(name), [("name", name)],
             help_text="执行层风控生效值（与引擎同一常量模块）")

    # 行情取数健康指标（由 worker 进程落盘至 market_data_health.json）
    md = snapshot.get("market_data_health") or {}

    def _seconds(value: Any, digits: int = 6) -> Optional[float]:
        """毫秒 → 秒，并**四舍五入**：`repr()` 会把 83.347ms 印成
        `0.08334699999999999`，抓取器能读但人读不了（可观测性也要给人看）。"""
        num = _number(value)
        return None if num is None else round(num / 1000.0, digits)

    def _age(ms_value: Any, digits: int = 3) -> Optional[float]:
        num = _number(ms_value)
        if num is None:
            return None
        return round(max(0.0, (snapshot.get("generated_at") or time.time()) - num / 1000.0), digits)

    emit("astra_market_data_snapshot_age_seconds", _age(md.get("written_at_ms")),
         help_text="行情健康快照的年龄（秒；worker 断档时会持续变大）")
    for kind in sorted((md.get("calls") or {})):
        emit("astra_market_data_calls_total", (md.get("calls") or {}).get(kind), [("kind", kind)],
             help_text="行情取数调用累计次数（含成功与失败）", type_text="counter")
        emit("astra_market_data_call_failures_total", (md.get("failed_calls") or {}).get(kind),
             [("kind", kind)], help_text="行情取数调用累计失败次数", type_text="counter")
        latency = (md.get("latency") or {}).get(kind) or {}
        emit("astra_market_data_latency_p50_seconds", _seconds(latency.get("p50_ms")),
             [("kind", kind)], help_text="行情取数耗时中位数（秒）")
        emit("astra_market_data_latency_p95_seconds", _seconds(latency.get("p95_ms")),
             [("kind", kind)], help_text="行情取数耗时 p95（秒；尾延时是卡顿的先行信号）")
        emit("astra_market_data_last_success_age_seconds", _age((md.get("last_success_ms") or {}).get(kind)),
             [("kind", kind)], help_text="该 kind 距上次取数成功的秒数（成功路径永不老化）")
    for kind in sorted((md.get("failures", {}).get("by_kind") or {})):
        emit("astra_market_data_failures_reported_total",
             (md.get("failures", {}).get("by_kind") or {}).get(kind), [("kind", kind)],
             help_text="取数失败计数（与 calls/failures 同源，便于与第 137 刀的口径对齐）",
             type_text="counter")

    # 公共行情流（只读探测；**不常驻** ⇒ 这条族平时可能整块缺失 —— 那是"没在跑"，
    # 不是"流坏了"；两者由 source_ok + 快照年龄共同区分（别把"没跑"读成"坏了"）。
    st = snapshot.get("market_stream_health") or {}
    st_written = _number(st.get("written_at_ms"))
    if st_written is not None:
        emit("astra_market_stream_snapshot_age_seconds",
             round(max(0.0, (snapshot.get("generated_at") or time.time()) - st_written / 1000.0), 3),
             help_text="行情流健康快照的年龄（秒）")
    for venue in sorted((st.get("venues") or {})):
        info = (st.get("venues") or {}).get(venue) or {}
        emit("astra_market_stream_frames_total", info.get("frames"), [("venue", venue)],
             help_text="公共行情流收到的帧数（含控制帧/错误帧）", type_text="counter")
        emit("astra_market_stream_ticks_total", info.get("ticks"), [("venue", venue)],
             help_text="公共行情流归一出的 tick 数", type_text="counter")
        emit("astra_market_stream_parse_errors_total", info.get("parse_errors"), [("venue", venue)],
             help_text="帧解析失败数（非 0 说明上游改了格式或我们读错字段）", type_text="counter")
        emit("astra_market_stream_errors_total", info.get("errors"), [("venue", venue)],
             help_text="连接/订阅类错误数（含『已连接但零数据帧』）", type_text="counter")
        tick_age = info.get("tick_age_s")
        # 从未收到 tick ⇒ **不发这一条**（不可判定≠0；发 0 会被读成"刚刚有数据"）
        if tick_age is not None:
            emit("astra_market_stream_tick_age_seconds", tick_age, [("venue", venue)],
                 help_text="该所距上次收到 tick 的秒数（无 tick 时不输出该序列）")

    cd = snapshot.get("cycle_disclosure") or {}
    if isinstance(cd, dict) and cd:
        emit("astra_cycle_disclosure_snapshot_age_seconds", _age(cd.get("written_at_ms")),
             help_text="周期披露快照距写入的秒数（worker 每轮写一次）")
        emit("astra_cycle_disclosure_broken_venues", cd.get("broken_venue_count"),
             help_text="本轮因凭证坏被跳过的交易所数量（未计入配额/敞口）")
        emit("astra_cycle_disclosure_shape_violations", cd.get("shape_violation_count"),
             help_text="本轮生产数据形状违规条数（读得到但形状不对）")
        emit("astra_cycle_disclosure_entries_blocked", 1 if cd.get("entries_blocked") else 0,
             help_text="本轮是否因对账失败禁止新开仓（1=是）")
        # 仅在快照显式包含 session_restricted 时输出该指标，缺键不补 0
        if "session_restricted" in cd:
            emit("astra_cycle_session_restricted", 1 if cd.get("session_restricted") else 0,
                 help_text="本轮是否因交易时段窗口外而降级（1=只做机械风控/完全停跑）")
        emit("astra_cycle_disclosure_watchdog_enabled", 1 if cd.get("watchdog_enabled") else 0,
             help_text="跨所保护巡检本轮是否开闸（0=没在跑的保护，属应当被看见的事实）")
        # 未开闸时**不发**错误计数：没跑就没有"错误数"，发 0 会被读成"跑了且没问题"
        if cd.get("watchdog_enabled"):
            emit("astra_cycle_disclosure_watchdog_errors", cd.get("watchdog_errors"),
                 help_text="跨所保护巡检本轮错误数")
            emit("astra_cycle_disclosure_watchdog_critical", cd.get("watchdog_critical"),
                 help_text="跨所保护巡检本轮严重缺口数（无止损腿/覆盖不可判定）")

    po = snapshot.get("protection_orphans") or {}
    if isinstance(po, dict):
        for venue, info in po.items():
            if not isinstance(info, dict):
                continue
            labels = [("venue", venue)]
            emit("astra_protection_orphans_readable", 1 if info.get("readable") else 0, labels,
                 help_text="该所孤儿腿情况是否可判定（0=腿读取失败 ⇒ 计数不发，读不到≠没有）")
            if info.get("readable"):
                emit("astra_protection_orphan_candidates", info.get("candidates"), labels,
                     help_text="该所**可归因孤儿腿**条数（同币再开仓会被旧触发价减仓，"
                               "须运营核对后显式撤销；系统绝不自动撤）")
                emit("astra_protection_orphan_unattributed", info.get("unattributed"), labels,
                     help_text="该所**归属不可判定**的孤儿腿条数（可能是用户手单，一律不碰）")
                emit("astra_protection_orphans_ledger_evidence",
                     1 if info.get("ledger_evidence") else 0, labels,
                     help_text="归属取证是否用上台账（0=台账读不到 ⇒ 候选可能偏少）")
                # 方向/量与任何持仓都对不上：**分开两种语义**（面板/提示词同口径）
                # ⚠️ 两种 mismatch 的**语义不同** ⇒ 必须是两个指标名（同一名字只能有一个 HELP；
                # "名字即语义"：共用名字会把"不计覆盖"和"仍计覆盖"混成一个数）。
                emit("astra_protection_side_mismatch_legs", info.get("side_mismatch"), labels,
                     help_text="方向与任何持仓都对不上的腿（**不计入覆盖**：反向腿保护不了本仓）")
                emit("astra_protection_size_mismatch_legs", info.get("size_mismatch"), labels,
                     help_text="量与任何持仓都对不上的腿（**正被计入覆盖**，但归属存疑，"
                               "可能是旧仓遗留；价格触及仍会减仓）")
                # "读到了但认不出"：语义也分两种 ⇒ 各自一个名字（同名多 HELP 只会发出首个）
                emit("astra_protection_foreign_legs", info.get("foreign"), labels,
                     help_text="认不出类型的腿（无本方标签、类型名也不认识 ⇒ **不计入覆盖**；"
                               "若其实是保护腿，覆盖会被低估 ⇒ 须人工核对）")
                emit("astra_protection_unparsed_legs", info.get("unparsed"), labels,
                     help_text="行本身解析不了的腿（**不计入覆盖**，属取数/形状问题）")

    pw = snapshot.get("protection_watchdog") or {}
    if isinstance(pw, dict) and pw:
        gen_ts = float(snapshot.get("generated_at") or time.time())
        pw_ts = _number(pw.get("ts"))
        if pw_ts is not None:
            emit("astra_protection_watchdog_last_run_timestamp_seconds", pw_ts,
                 help_text="30s 保护看门狗最近一次巡检时刻（epoch 秒）")
            emit("astra_protection_watchdog_age_seconds", round(max(0.0, gen_ts - pw_ts), 3),
                 help_text="距最近一次保护看门狗巡检经过的秒数")
        emit("astra_protection_watchdog_checked_positions", pw.get("checked_positions"),
             help_text="最近一次保护看门狗检查的持仓数量")
        emit("astra_protection_watchdog_repaired_count", pw.get("repaired_count"),
             help_text="最近一次保护看门狗自动补挂保护腿次数")
        emit("astra_protection_watchdog_renewed_count", pw.get("renewed_count"),
             help_text="最近一次保护看门狗续期保护腿次数")
        emit("astra_protection_watchdog_warnings_count", pw.get("warnings_count"),
             help_text="最近一次保护看门狗警告计数")
        emit("astra_protection_watchdog_errors_count", pw.get("errors_count"),
             help_text="最近一次保护看门狗错误计数")

    cb = snapshot.get("circuit_breaker") or {}
    if isinstance(cb, dict) and cb:
        gen_ts = float(snapshot.get("generated_at") or time.time())
        raw_active = bool(cb.get("active"))
        exp_ts = _number(cb.get("expires_at_ts")) or 0.0
        effective_active = 1 if (raw_active and (exp_ts <= 0 or gen_ts < exp_ts)) else 0
        emit("astra_circuit_breaker_active", effective_active,
             help_text="熔断器当前是否处于激活拦截状态（1=是，0=否）")
        if exp_ts > 0:
            emit("astra_circuit_breaker_remaining_seconds", round(max(0.0, exp_ts - gen_ts), 3),
                 help_text="熔断状态距到期的剩余秒数")

    eb = snapshot.get("execution_backlog") or {}
    if isinstance(eb, dict) and eb:
        intents = eb.get("order_intents")
        if isinstance(intents, dict):
            for state in sorted(intents):
                emit("astra_execution_order_intents_backlog", intents[state], [("state", state)],
                     help_text="非终态委托意图积压数（按 state 统计）")
        if "unprotected_intents" in eb and eb.get("unprotected_intents") is not None:
            emit("astra_execution_order_intents_unprotected", eb.get("unprotected_intents"),
                 help_text="保护状态为 missing/failed/unverified/degraded 的委托意图数")
        deliveries = eb.get("deliveries")
        if isinstance(deliveries, dict):
            for status in sorted(deliveries):
                emit("astra_gateway_deliveries_backlog", deliveries[status], [("status", status)],
                     help_text="网关事件投递队列积压数（按 status 统计）")

    pa = snapshot.get("parity_audit") or {}
    if isinstance(pa, dict) and pa:
        gen_ts = float(snapshot.get("generated_at") or time.time())
        pa_ts = _number(pa.get("ts"))
        if pa_ts is not None:
            emit("astra_parity_audit_age_seconds", round(max(0.0, gen_ts - pa_ts), 3),
                 help_text="距最近一次实盘与回测一致性审计经过的秒数")
        emit("astra_parity_checked_cycles", pa.get("checked_cycles"),
             help_text="最近一次一致性审计核查的实盘决策周期数")
        emit("astra_parity_intent_match_rate", pa.get("intent_match_rate_pct"),
             help_text="实盘记录意图与回放引擎复算意图的一致率（%）")
        emit("astra_parity_geometry_drift_bps", pa.get("geometry_drift_bps_median"),
             help_text="实盘与回放计划价格几何偏差中位数（bps）")
        emit("astra_parity_slippage_drift_bps", pa.get("slippage_drift_bps_median"),
             help_text="实盘成交滑点与成本模型预期偏差中位数（bps）")
        emit("astra_parity_drift_alerts_count", pa.get("drift_alerts_count"),
             help_text="最近一次一致性审计触发的漂移告警数量")

    out: List[str] = []
    for name, family in families.items():
        if family["help"]:
            out.append(f"# HELP {name} {family['help']}")
            out.append(f"# TYPE {name} {family['type']}")
        out.extend(family["lines"])
    return "\n".join(out) + "\n"
