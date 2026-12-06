"""Built-in deterministic Golden Replay Scenarios for Legacy vs PortfolioPlanV2 A/B validation."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
import json
from pathlib import Path
import tempfile
from typing import Any, Callable, Dict, List, Optional

from astra_backend.sandbox.data_warehouse import MarketReplayWarehouse

BAR_MS = 15 * 60_000
FOUR_HOURS_MS = 16 * BAR_MS

__all__ = [
    "GOLDEN_SCENARIO_IDS",
    "list_golden_scenarios",
    "build_golden_scenario",
    "run_golden_scenario_comparison",
]

GOLDEN_SCENARIO_IDS = (
    "trend_breakdown_reversal",
    "chop_false_breakout_whipsaw",
    "btc_crash_correlated_stress",
)

_SCENARIO_START_DATE = date(2026, 6, 1)
_SCENARIO_END_DATE = date(2026, 6, 2)

_SCENARIO_CATALOG: Dict[str, Dict[str, Any]] = {
    "trend_breakdown_reversal": {
        "id": "trend_breakdown_reversal",
        "title": "趋势破位与变盘反转",
        "description": "4H 多头延续后突现放量破位下跌；对比 Legacy 被动扛单止损 vs PortfolioPlanV2 主动平仓并触发 Stage 5 同周期反手做空。",
        "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
        "tags": ["trend-reversal", "stage5-reeval", "close-market"],
        "expected_v2_edge": "Higher return via active invalidation close + same-bar reversal capture",
    },
    "chop_false_breakout_whipsaw": {
        "id": "chop_false_breakout_whipsaw",
        "title": "震荡假突破洗盘",
        "description": "宽幅震荡中多次出现脉冲假突破随后回落均值；对比 Legacy 市价追高反复扫损 vs PortfolioPlanV2 被动 Maker 限价回踩与挂单撤单控制成本。",
        "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
        "tags": ["chop", "post-only-maker", "cancel-pending"],
        "expected_v2_edge": "Lower fees and superior return/drawdown via maker pullback & stale cancel",
    },
    "btc_crash_correlated_stress": {
        "id": "btc_crash_correlated_stress",
        "title": "BTC 急跌多仓共振压力",
        "description": "顺风多头中途遭遇 BTC -8% 带动山寨 -11%/-14% 级联急跌；对比 Legacy 满额同向共振多仓硬抗 vs PortfolioPlanV2 相关性 R 上限与分批减仓/收紧止损。",
        "symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"],
        "tags": ["correlated-crash", "reduce-partial", "correlated-r"],
        "expected_v2_edge": "Strictly lower max drawdown through correlated-R cap and partial de-risking",
    },
}


def _day_ms(day: date) -> int:
    return int(datetime.combine(day, time(), tzinfo=timezone.utc).timestamp() * 1000)


def _bars_from_closes(
    start_ms: int,
    step_ms: int,
    closes: List[float],
    *,
    wick_pct: float = 0.002,
    high_overrides: Optional[Dict[int, float]] = None,
    low_overrides: Optional[Dict[int, float]] = None,
) -> List[List[Any]]:
    rows: List[List[Any]] = []
    prev_c = closes[0]
    hi_ovr = high_overrides or {}
    lo_ovr = low_overrides or {}
    for idx, c in enumerate(closes):
        ts = start_ms + idx * step_ms
        o = prev_c if idx > 0 else c * 0.999
        hi = max(o, c) * (1.0 + wick_pct)
        lo = min(o, c) * (1.0 - wick_pct)
        if idx in hi_ovr:
            hi = max(hi, float(hi_ovr[idx]))
        if idx in lo_ovr:
            lo = min(lo, float(lo_ovr[idx]))
        rows.append([ts, round(o, 4), round(hi, 4), round(lo, 4), round(c, 4), round(1200.0 + (idx % 7) * 80.0, 2)])
        prev_c = c
    return rows


def _make_aligned_4h_and_marks(
    warmup_start_ms: int,
    start_ms: int,
    end_ms: int,
    fast_bars: List[List[Any]],
    pre_trend: str = "bull",
    base_px: float = 60_000.0,
) -> tuple[List[List[Any]], List[List[Any]]]:
    bars_4h: List[List[Any]] = []
    warmup_count = (start_ms - warmup_start_ms) // FOUR_HOURS_MS
    for i in range(warmup_count):
        ts = warmup_start_ms + i * FOUR_HOURS_MS
        if pre_trend == "bull":
            px = base_px * (0.88 + 0.12 * (i / max(1, warmup_count - 1)))
        elif pre_trend == "flat":
            px = base_px * (1.0 + (0.004 if i % 4 < 2 else -0.004))
        else:
            px = base_px * (1.08 - 0.08 * (i / max(1, warmup_count - 1)))
        bars_4h.append([ts, round(px * 0.997, 4), round(px * 1.005, 4), round(px * 0.995, 4), round(px, 4), 2500.0])

    # Aggregate actual 15m replay window into exact 4h candles for consistency
    for i in range(0, len(fast_bars), 16):
        chunk = fast_bars[i:i + 16]
        if not chunk:
            continue
        bars_4h.append([
            chunk[0][0],
            chunk[0][1],
            max(r[2] for r in chunk),
            min(r[3] for r in chunk),
            chunk[-1][4],
            round(sum(r[5] for r in chunk), 2),
        ])

    marks = [[r[0], r[1], r[2], r[3], r[4], 0.0] for r in fast_bars]
    return bars_4h, marks


def list_golden_scenarios() -> List[Dict[str, Any]]:
    """Return metadata for the 3 built-in deterministic golden scenarios."""
    return [dict(_SCENARIO_CATALOG[sid]) for sid in GOLDEN_SCENARIO_IDS]


def build_golden_scenario(scenario_id: str) -> Dict[str, Any]:
    """Construct complete deterministic 15m/4H/mark/funding/spec series for a golden scenario."""
    if scenario_id not in _SCENARIO_CATALOG:
        raise ValueError(f"Unknown golden scenario {scenario_id!r}; expected one of {GOLDEN_SCENARIO_IDS}")

    start_ms = _day_ms(_SCENARIO_START_DATE)
    end_ms = _day_ms(_SCENARIO_END_DATE)
    warmup_ms = start_ms - 100 * FOUR_HOURS_MS
    n_fast = (end_ms - start_ms) // BAR_MS  # 96 bars

    minutes: Dict[str, List[List[Any]]] = {}
    four_hours: Dict[str, Any] = {}
    raw_4h: Dict[str, List[List[Any]]] = {}
    marks: Dict[str, List[List[Any]]] = {}
    funding: Dict[str, List[Dict[str, Any]]] = {}

    if scenario_id == "trend_breakdown_reversal":
        base_map = {"BTC-USDT-SWAP": 60_000.0, "ETH-USDT-SWAP": 3_000.0}
        for sym, bpx in base_map.items():
            closes = []
            for i in range(n_fast):
                if i < 20:
                    mult = 1.0 + 0.02 * (i / 19.0)
                elif i < 28:
                    mult = 1.02 - 0.045 * ((i - 20) / 7.0)
                else:
                    mult = 0.975 - 0.085 * ((i - 28) / max(1, n_fast - 29))
                closes.append(bpx * mult)
            fast = _bars_from_closes(start_ms, BAR_MS, closes, wick_pct=0.0015)
            h4, mk = _make_aligned_4h_and_marks(warmup_ms, start_ms, end_ms, fast, pre_trend="bull", base_px=bpx)
            minutes[sym] = fast
            raw_4h[sym] = h4
            four_hours[sym] = ([r[0] + FOUR_HOURS_MS for r in h4], h4)
            marks[sym] = mk
            funding[sym] = [
                {"ts_ms": start_ms + 8 * 3600_000, "funding_rate": 0.0001, "realized_rate": 0.0001},
                {"ts_ms": start_ms + 16 * 3600_000, "funding_rate": -0.0001, "realized_rate": -0.0001},
            ]
    elif scenario_id == "chop_false_breakout_whipsaw":
        base_map = {"BTC-USDT-SWAP": 60_000.0, "ETH-USDT-SWAP": 3_000.0}
        # Cadence=60m checks i=3,7,11,15,19... Place passive bid at i=3 (near 60000),
        # dip low at i=5 fills maker bid (59650), rebound high at i=13 hits TP (61400);
        # later fakeout spikes at i=23,43 trigger stale limit CANCEL + whip legacy longs!
        for sym, bpx in base_map.items():
            closes = []
            hi_ovr = {}
            lo_ovr = {}
            for i in range(n_fast):
                cycle = i % 20
                if i < 20:
                    if cycle == 3:
                        mult = 1.001
                    elif cycle == 5:
                        mult = 0.996
                        lo_ovr[i] = bpx * 0.993
                    elif cycle == 13:
                        mult = 1.015
                        hi_ovr[i] = bpx * 1.026
                    elif cycle == 17:
                        mult = 1.002
                    else:
                        mult = 1.000 + (0.002 if cycle % 2 == 0 else -0.002)
                else:
                    if cycle == 3:
                        mult = 1.014
                        hi_ovr[i] = bpx * 1.016
                    elif cycle == 5:
                        mult = 0.986
                        lo_ovr[i] = bpx * 0.984
                    elif cycle == 11:
                        mult = 1.014
                        hi_ovr[i] = bpx * 1.015
                    elif cycle == 14:
                        mult = 0.987
                        lo_ovr[i] = bpx * 0.985
                    else:
                        mult = 1.001 if cycle % 2 == 0 else 0.999
                closes.append(bpx * mult)
            fast = _bars_from_closes(start_ms, BAR_MS, closes, wick_pct=0.0012, high_overrides=hi_ovr, low_overrides=lo_ovr)
            h4, mk = _make_aligned_4h_and_marks(warmup_ms, start_ms, end_ms, fast, pre_trend="flat", base_px=bpx)
            minutes[sym] = fast
            raw_4h[sym] = h4
            four_hours[sym] = ([r[0] + FOUR_HOURS_MS for r in h4], h4)
            marks[sym] = mk
            funding[sym] = [{"ts_ms": start_ms + 8 * 3600_000, "funding_rate": 0.0001, "realized_rate": 0.0001}]
    else:  # btc_crash_correlated_stress
        crash_specs = {
            "BTC-USDT-SWAP": (60_000.0, -0.085),
            "ETH-USDT-SWAP": (3_000.0, -0.115),
            "SOL-USDT-SWAP": (150.0, -0.145),
        }
        for sym, (bpx, drop_pct) in crash_specs.items():
            closes = []
            for i in range(n_fast):
                if i < 20:
                    mult = 1.0 + 0.012 * (i / 19.0)
                elif i < 36:
                    mult = 1.012 + drop_pct * ((i - 20) / 15.0)
                else:
                    mult = 1.012 + drop_pct - 0.015 * ((i - 36) / max(1, n_fast - 37))
                closes.append(bpx * mult)
            fast = _bars_from_closes(start_ms, BAR_MS, closes, wick_pct=0.002)
            h4, mk = _make_aligned_4h_and_marks(warmup_ms, start_ms, end_ms, fast, pre_trend="bull", base_px=bpx)
            minutes[sym] = fast
            raw_4h[sym] = h4
            four_hours[sym] = ([r[0] + FOUR_HOURS_MS for r in h4], h4)
            marks[sym] = mk
            funding[sym] = [
                {"ts_ms": start_ms + 8 * 3600_000, "funding_rate": 0.0002, "realized_rate": 0.0002},
                {"ts_ms": start_ms + 16 * 3600_000, "funding_rate": -0.0002, "realized_rate": -0.0002},
            ]

    instrument_specs = {
        sym.split("-")[0]: {"ctVal": 1.0, "lotSz": 0.001, "minSz": 0.001, "tickSz": 0.01}
        for sym in minutes
    }
    return {
        "meta": dict(_SCENARIO_CATALOG[scenario_id]),
        "start_date": _SCENARIO_START_DATE.isoformat(),
        "end_date": _SCENARIO_END_DATE.isoformat(),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "minutes": minutes,
        "raw_4h": raw_4h,
        "four_hours": four_hours,
        "marks": marks,
        "funding": funding,
        "instrument_specs": instrument_specs,
    }


def _extract_snapshot_from_messages(messages: List[Dict[str, str]]) -> Dict[str, Any]:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            try:
                return json.loads(msg["content"])
            except Exception:
                return {}
    return {}


def _default_legacy_policy(scenario_id: str) -> Callable[..., Dict[str, Any]]:
    def _call(*, messages: List[Dict[str, str]], **_kwargs: Any) -> Dict[str, Any]:
        payload = _extract_snapshot_from_messages(messages)
        market = {row["symbol"]: row for row in (payload.get("market") or []) if isinstance(row, dict)}
        positions = {row["instId"]: row for row in (payload.get("positions") or []) if isinstance(row, dict)}
        decisions: Dict[str, Any] = {}

        if scenario_id == "trend_breakdown_reversal":
            btc = market.get("BTC-USDT-SWAP")
            if btc and "BTC-USDT-SWAP" not in positions and btc["price"] > 60_000.0:
                px = float(btc["price"])
                decisions["BTC-USDT-SWAP"] = {
                    "action": "BUY_LONG", "confidence": 82,
                    "entry_price": px, "stop_loss_price": round(px * 0.968, 2),
                    "take_profit_price": round(px * 1.075, 2),
                }
        elif scenario_id == "chop_false_breakout_whipsaw":
            for sym, item in market.items():
                px = float(item["price"])
                if sym == "BTC-USDT-SWAP" and sym not in positions and px >= 60_150.0:
                    decisions[sym] = {
                        "action": "BUY_LONG", "confidence": 83,
                        "entry_price": px, "stop_loss_price": round(px * 0.985, 2),
                        "take_profit_price": round(px * 1.036, 2),
                    }
        else:  # btc_crash_correlated_stress
            for sym, item in market.items():
                px = float(item["price"])
                if sym not in positions and px >= {"BTC-USDT-SWAP": 59_500.0, "ETH-USDT-SWAP": 2_980.0, "SOL-USDT-SWAP": 149.0}[sym]:
                    decisions[sym] = {
                        "action": "BUY_LONG", "confidence": 85,
                        "entry_price": px, "stop_loss_price": round(px * 0.94, 4),
                        "take_profit_price": round(px * 1.14, 4),
                    }

        for sym in market:
            decisions.setdefault(sym, {"action": "WAIT", "confidence": 40})
        return {"decisions": decisions}

    return _call


def _default_v2_policy(scenario_id: str) -> Callable[..., Dict[str, Any]]:
    def _call(*, messages: List[Dict[str, str]], **_kwargs: Any) -> Dict[str, Any]:
        payload = _extract_snapshot_from_messages(messages)
        stage = payload.get("stage")
        snap = payload.get("canonical_snapshot") or {}
        insts = {row["instId"]: row for row in (snap.get("instruments") or []) if isinstance(row, dict)}
        pos_map = {row["instId"]: row for row in (snap.get("positions") or []) if isinstance(row, dict)}
        pend_list = [o for o in (snap.get("pending_orders") or []) if isinstance(o, dict)]

        pm: List[Dict[str, Any]] = []
        pend_mgmt: List[Dict[str, Any]] = []
        decisions: Dict[str, Any] = {}
        conflicts: List[Dict[str, Any]] = []

        if scenario_id == "trend_breakdown_reversal":
            btc = insts.get("BTC-USDT-SWAP")
            if stage == "stage5_post_close_reeval" and btc:
                px = float(btc["price"])
                decisions["BTC-USDT-SWAP"] = {
                    "action": "SELL_SHORT", "playbook": "shock_continuation",
                    "portfolio_rank": 1, "risk_weight_r": 0.9, "execution_style": "market_ioc",
                    "confidence": 88, "entry_price": px,
                    "stop_loss_price": round(px * 1.028, 2), "take_profit_price": round(px * 0.935, 2),
                }
            elif btc:
                px = float(btc["price"])
                if "BTC-USDT-SWAP" in pos_map and pos_map["BTC-USDT-SWAP"]["side"] == "long" and px < 59_800.0:
                    pm.append({
                        "instId": "BTC-USDT-SWAP", "action": "CLOSE_MARKET",
                        "reversal_watch": True, "invalidation_triggered": True,
                        "reason": "BTC broke 4H trend structure; trigger Stage 5 short reversal",
                    })
                    conflicts.append({
                        "instId": "BTC-USDT-SWAP",
                        "continuation_case": "Hold long",
                        "reversal_case": "Breakdown short",
                        "decisive_evidence": "Price < 59800",
                        "flip_trigger": "Close long and re-eval",
                    })
                elif "BTC-USDT-SWAP" not in pos_map and px > 60_000.0 and px <= 61_000.0:
                    decisions["BTC-USDT-SWAP"] = {
                        "action": "BUY_LONG", "playbook": "trend_continuation",
                        "portfolio_rank": 1, "risk_weight_r": 0.75, "execution_style": "market_ioc",
                        "confidence": 83, "entry_price": px,
                        "stop_loss_price": round(px * 0.968, 2), "take_profit_price": round(px * 1.075, 2),
                    }
        elif scenario_id == "chop_false_breakout_whipsaw":
            btc = insts.get("BTC-USDT-SWAP")
            eth = insts.get("ETH-USDT-SWAP")
            if btc:
                px = float(btc["price"])
                if "BTC-USDT-SWAP" not in pos_map and not any(o.get("symbol") == "BTC-USDT-SWAP" for o in pend_list) and 59_900.0 <= px <= 60_350.0:
                    lim = 59_580.0
                    decisions["BTC-USDT-SWAP"] = {
                        "action": "BUY_LONG", "playbook": "wide_range_repricing",
                        "portfolio_rank": 1, "risk_weight_r": 0.7, "execution_style": "post_only_maker",
                        "confidence": 85, "entry_price": lim,
                        "stop_loss_price": round(lim * 0.985, 2), "take_profit_price": round(lim * 1.031, 2),
                    }
            if eth:
                epx = float(eth["price"])
                for o in pend_list:
                    if o.get("symbol") == "ETH-USDT-SWAP" and epx >= 3_025.0:
                        pend_mgmt.append({
                            "ordId": str(o.get("order_id") or o.get("id")),
                            "instId": "ETH-USDT-SWAP", "action": "CANCEL",
                            "reason": "Cancel stale passive ETH bid on fakeout spike",
                        })
                if "ETH-USDT-SWAP" not in pos_map and not any(o.get("symbol") == "ETH-USDT-SWAP" for o in pend_list) and 2_990.0 <= epx <= 3_015.0:
                    lim_e = 2_940.0
                    decisions["ETH-USDT-SWAP"] = {
                        "action": "BUY_LONG", "playbook": "wide_range_repricing",
                        "portfolio_rank": 2, "risk_weight_r": 0.5, "execution_style": "post_only_maker",
                        "confidence": 84, "entry_price": lim_e,
                        "stop_loss_price": round(lim_e * 0.985, 2), "take_profit_price": round(lim_e * 1.032, 2),
                    }
        else:  # btc_crash_correlated_stress
            btc = insts.get("BTC-USDT-SWAP")
            btc_px = float((btc or {}).get("price") or 60_000.0)
            btc_stress = btc_px < 59_200.0
            for sym, item in insts.items():
                px = float(item["price"])
                if sym in pos_map and btc_stress:
                    pm.append({
                        "instId": sym,
                        "action": "CLOSE_MARKET" if sym == "BTC-USDT-SWAP" else "REDUCE_PARTIAL",
                        "reduce_pct": 0.75,
                        "invalidation_triggered": True,
                        "reason": "BTC flash-crash correlated de-risking",
                    })
                elif sym not in pos_map and btc_px >= 59_800.0 and len(pos_map) == 0:
                    rank_map = {"BTC-USDT-SWAP": (1, 0.55), "ETH-USDT-SWAP": (2, 0.50), "SOL-USDT-SWAP": (3, 0.90)}
                    rk, rw = rank_map[sym]
                    decisions[sym] = {
                        "action": "BUY_LONG", "playbook": "trend_continuation",
                        "portfolio_rank": rk, "risk_weight_r": rw, "execution_style": "market_ioc",
                        "confidence": 84, "entry_price": px,
                        "stop_loss_price": round(px * 0.935, 4), "take_profit_price": round(px * 1.14, 4),
                    }

        for sym in insts:
            decisions.setdefault(sym, {"action": "WAIT", "confidence": 40})
        return {
            "schema_version": "llm_portfolio_v2",
            "macro_assessment": f"Golden scenario {scenario_id}",
            "regime_conflicts": conflicts,
            "position_management": pm,
            "pending_orders_management": pend_mgmt,
            "decisions": decisions,
        }

    return _call


def run_golden_scenario_comparison(
    scenario_id: str,
    *,
    legacy_llm_fn: Optional[Callable[..., Any]] = None,
    v2_llm_fn: Optional[Callable[..., Any]] = None,
    initial_equity: float = 10_000.0,
    risk_ratio: float = 0.015,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute a 1-click A/B comparison of Legacy LLM vs PortfolioPlanV2 on a built-in golden scenario."""
    from astra_backend.strategy_replay import ReplayRequest, _run_version, compute_arm_comparison

    scenario = build_golden_scenario(scenario_id)
    req = ReplayRequest(
        version_ids=["golden-legacy", "golden-v2"],
        symbols=list(scenario["minutes"].keys()),
        start=_SCENARIO_START_DATE,
        end=_SCENARIO_END_DATE,
        initial_equity=initial_equity,
        risk_ratio=risk_ratio,
    )
    risk = {
        "min_rr": 1.5,
        "max_rr": 10.0,
        "max_positions": 3,
        "max_direction": 3,
        "max_portfolio_open_r": 3.0,
        "max_initial_entry_r": 1.0,
        "max_correlated_r": 1.8,
        "margin_ratio": 0.25,
        "leverage": 3.0,
        "risk_usdt": 0.0,
    }
    ver_legacy = {
        "id": "golden-legacy",
        "name": f"Legacy ({scenario_id})",
        "mode": "llm",
        "cadence_minutes": 60,
        "exit_policy": "managed",
        "entry_policy": "original",
    }
    ver_v2 = {
        "id": "golden-v2",
        "name": f"PortfolioPlanV2 ({scenario_id})",
        "mode": "llm_portfolio_v2",
        "schema_version": "llm_portfolio_v2",
        "cadence_minutes": 60,
        "exit_policy": "managed",
        "entry_policy": "original",
    }
    data = (scenario["minutes"], scenario["four_hours"], scenario["marks"], scenario["funding"])
    specs = scenario["instrument_specs"]

    tmp_dir: Optional[tempfile.TemporaryDirectory[str]] = None
    try:
        if db_path is None:
            tmp_dir = tempfile.TemporaryDirectory(prefix="astra_golden_")
            wh = MarketReplayWarehouse(Path(tmp_dir.name) / "golden.db")
        else:
            wh = MarketReplayWarehouse(db_path)

        arm_legacy = _run_version(
            ver_legacy,
            req,
            data=data,
            warehouse=wh,
            runtime={"model": "golden-legacy-model"},
            risk=risk,
            progress=lambda _: None,
            llm_call_fn=legacy_llm_fn or _default_legacy_policy(scenario_id),
            instrument_specs=specs,
        )
        arm_v2 = _run_version(
            ver_v2,
            req,
            data=data,
            warehouse=wh,
            runtime={"model": "golden-v2-model"},
            risk=risk,
            progress=lambda _: None,
            llm_call_fn=v2_llm_fn or _default_v2_policy(scenario_id),
            instrument_specs=specs,
        )
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()

    return {
        "scenario": scenario["meta"],
        "legacy": arm_legacy,
        "v2": arm_v2,
        "comparison": compute_arm_comparison(arm_legacy, arm_v2),
    }
