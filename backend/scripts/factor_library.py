#!/usr/bin/env python3
"""
ASTRA High-Alpha Quantitative Factor Library Engine (factor_library.py)
Calculates and normalizes 5 core factor pillars for crypto perpetuals:
1. Momentum & Trend (ADX, RSI, EMA slope, KDJ)
2. Volatility & Channel (ATR%, Bollinger Bandwidth)
3. Volume & Money Flow (15M Volume Ratio, OBV, CMF Chaikin Flow, 5M Taker Net Flow)
4. Orderbook & Microstructure (Bid/Ask Imbalance Ratio, BBO Spread)
5. Smart Money & Derivatives (Top100 Weighted Long Ratio, 24H Net Flow, Funding Rate, OI)
"""

import os
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from astra_backend.logging_setup import get_stdout_logger
from astra_backend.math_utils import safe_float as _shared_safe_float

import json
import logging

_logger = logging.getLogger(__name__)
_out_log = get_stdout_logger(__name__)
import time
from datetime import datetime, timedelta, timezone
import urllib.request
from typing import Dict, Any, List, Optional

from scripts.factors.defaults import build_default_factors
from scripts.factors.scoring import score_composite_alpha
from scripts.factors.candles_15m import compute_15m_indicators, mark_15m_missing
from scripts.factors import okx_quant_factors as qf
from scripts.factors.regime import classify_market_regime, compute_pool_macro_overlay
from concurrent.futures import ThreadPoolExecutor

_BJ = timezone(timedelta(hours=8))

WORKSPACE_DIR = str(_PROJECT_ROOT)
#: ⚠️ `ASTRA_DATA_DIR` 是**测试沙箱专用环境变量**（由 tests/config_sandbox.isolate_config
#: 设置、由 `run_script` 拉起的子进程继承）：跑测试时把 data/ 写入重定向到沙箱，
#: **生产从不设置该变量 → 取值与原先逐位相同**。修复"测试经子进程写生产文件"
#: 的泄漏（§88/§91.6），不改任何业务行为。
from astra_backend.config import resolve_data_dir
DATA_DIR = str(resolve_data_dir(WORKSPACE_DIR))
FACTOR_LIB_CACHE_FILE = os.path.join(DATA_DIR, "factor_library_snapshot.json")

from scripts.instrument_pool import load_instruments
from scripts.market_data_service import fetch_orderbook_depth, fetch_indicators_batch, fetch_ticker, fetch_tickers_bulk, fetch_candles

_ORIG_FETCH_INDICATORS_BATCH = fetch_indicators_batch
TARGET_INSTRUMENTS = load_instruments()
_INITIAL_TARGET_INSTRUMENTS = TARGET_INSTRUMENTS

def safe_float(val: Any, default: float = 0.0) -> float:
    return _shared_safe_float(val, default)


def _active_venue() -> str:
    try:
        from astra_backend.editions import get_edition

        return get_edition().venue
    except Exception:
        return "okx"


def compute_instrument_factors(
    item: Dict[str, Any],
    smart_money_pool: Dict[str, Any],
    *,
    prefetched_ticker: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    inst_id = item["instId"]
    name = item["name"]
    ccy = item.get("ccy", "")
    headers = {"User-Agent": "Mozilla/5.0"}
    venue = _active_venue()

    factors = build_default_factors(inst_id, name)

    # 1. Ticker & Depth (Orderbook)
    _apply_ticker = None
    if isinstance(prefetched_ticker, dict) and safe_float(prefetched_ticker.get("last")) > 0:
        _apply_ticker = prefetched_ticker
    elif venue in ("gate", "binance") or getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
        try:
            _t = fetch_ticker(inst_id)
            if isinstance(_t, dict) and safe_float(_t.get("last")) > 0:
                _apply_ticker = _t
        except Exception:
            _apply_ticker = None
    else:
        try:
            req = urllib.request.Request(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}", headers=headers)
            with urllib.request.urlopen(req, timeout=3) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                if d.get("code") == "0" and d.get("data"):
                    _apply_ticker = d["data"][0]
        except Exception:
            _apply_ticker = None

    if isinstance(_apply_ticker, dict) and safe_float(_apply_ticker.get("last")) > 0:
        factors["price"] = safe_float(_apply_ticker.get("last"))
        factors["microstructure"]["bid_px"] = safe_float(_apply_ticker.get("bidPx", factors["price"]))
        factors["microstructure"]["ask_px"] = safe_float(_apply_ticker.get("askPx", factors["price"]))
        op = safe_float(_apply_ticker.get("open24h", 0))
        factors["chg24h"] = round(((factors["price"] - op) / op * 100) if op > 0 else 0.0, 2)
        if factors["microstructure"]["ask_px"] > 0 and factors["price"] > 0:
            spread = factors["microstructure"]["ask_px"] - factors["microstructure"]["bid_px"]
            factors["microstructure"]["spread_pct"] = round(spread / factors["price"] * 100, 4)

    # 2. Orderbook Depth（T1：Top20 一次取回，同时导出 Top5/Top20 深度比与 OBI）
    depth_data = None
    try:
        depth_data = fetch_orderbook_depth(inst_id, sz=20)
    except Exception:
        depth_data = None

    # 3. 15M Candles -> ATR, RSI, VWAP Bias, Vol Ratio, OBV（单次拉取 96 根复用至 T3 筹码分布）
    closes_15m: List[float] = []
    raw_candles_15m: List[Any] = []
    try:
        d = {"data": fetch_candles(inst_id, bar="15m", limit=qf.VWAP_WINDOW_15M)}
        if d["data"] and len(d["data"]) >= 15:
            raw_candles = d["data"]
            raw_candles_15m = list(raw_candles)
            closes_15m, _h15, _l15, _v15 = compute_15m_indicators(
                raw_candles[:24], factors, safe_float=safe_float)
        else:
            _out_log.warning(
                "[Factor] ⚠️ %s 15m K线获取不足15根（www/aws/CLI 三级容灾均未取回），15M 因子降级缺省",
                inst_id,
            )
            # ★「不许假数据」：降级缺省 ≠ 留着默认值（rsi_14=50.0 会被打分读成中性偏多加 15 分）
            mark_15m_missing(factors)
    except Exception as exc:
        _out_log.warning("[Factor] ⚠️ %s 15m K线处理异常: %s", inst_id, exc)
        mark_15m_missing(factors)

    # 4. 1H Candles -> 1H ATR（+ T4 动量源序列，自动剔除未收盘 confirm="0" 跳动 K 线）
    #    ⚠️ `limit=100` 而不是 24：MACD(12,26,9) 需要 **35 根**收盘价，
    #    只取 24 根会让 MACD 块静默退化成 0/中性（实盘已观测到）。
    closes_1h: List[float] = []
    highs_1h: List[float] = []
    lows_1h: List[float] = []
    raw_1h_closed: List[Any] = []
    try:
        d = {"data": fetch_candles(inst_id, bar="1H", limit=100)}
        if d["data"] and len(d["data"]) >= 15:
            raw_1h = list(d["data"])
            if (len(raw_1h) > 36 and len(raw_1h[0]) > 8 and str(raw_1h[0][8]) == "0"
                    and any(len(c) > 8 and str(c[8]) == "1" for c in raw_1h[1:])):
                raw_1h = raw_1h[1:]
            raw_1h_closed = raw_1h
            closes_1h = [safe_float(c[4]) for c in reversed(raw_1h)]
            highs_1h = [safe_float(c[2]) for c in reversed(raw_1h)]
            lows_1h = [safe_float(c[3]) for c in reversed(raw_1h)]

            tr_list_1h = []
            for i in range(1, len(closes_1h)):
                tr = max(highs_1h[i] - lows_1h[i], abs(highs_1h[i] - closes_1h[i-1]), abs(lows_1h[i] - closes_1h[i-1]))
                tr_list_1h.append(tr)
            if len(tr_list_1h) >= 14:
                atr_1h_raw = sum(tr_list_1h[-14:]) / 14
                try:
                    from scripts.risk_constants import apply_atr_floor as _apply_atr_floor
                except ImportError:
                    from risk_constants import apply_atr_floor as _apply_atr_floor
                atr_1h = _apply_atr_floor(atr_1h_raw, factors["price"], str(item.get("tier") or ""))
                factors["volatility_channel"]["atr_1h_raw"] = round(atr_1h_raw, 8)
                factors["volatility_channel"]["atr_1h"] = round(atr_1h, 8)
                if factors["price"] > 0:
                    factors["volatility_channel"]["atr_1h_pct"] = round(atr_1h / factors["price"] * 100, 2)
        else:
            _out_log.warning(
                "[Factor] ⚠️ %s 1H K线获取不足15根（www/aws/CLI 三级容灾均未取回），1H ATR 字段降级缺省",
                inst_id,
            )
    except Exception as exc:
        _out_log.warning("[Factor] ⚠️ %s 1H K线处理异常: %s", inst_id, exc)

    # 5. OKX Official Indicators (ADX, KDJ, BBWidth, CMF) via 1 single batch REST call (zero Node CLI fork)
    # 先置为缺失占位，仅在指标接口成功返回时写入有效数值
    factors["trend_momentum"]["adx_1h"] = None
    factors["trend_momentum"]["kdj_j"] = None
    factors["volatility_channel"]["bb_width_1h"] = None
    factors["volume_money_flow"]["cmf_1h"] = None
    try:
        if fetch_indicators_batch is _ORIG_FETCH_INDICATORS_BATCH and raw_1h_closed:
            inds = fetch_indicators_batch(inst_id, ["adx", "kdj", "bbwidth", "cmf"], bar="1H", candles_rows=raw_1h_closed)
        else:
            inds = fetch_indicators_batch(inst_id, ["adx", "kdj", "bbwidth", "cmf"], bar="1H")
        if "ADX" in inds:
            factors["trend_momentum"]["adx_1h"] = safe_float(inds["ADX"].get("adx"))
        if "KDJ" in inds:
            factors["trend_momentum"]["kdj_j"] = safe_float(inds["KDJ"].get("j"))
        if "BBWIDTH" in inds:
            factors["volatility_channel"]["bb_width_1h"] = safe_float(inds["BBWIDTH"].get("bbWidth"))
        if "CMF" in inds:
            factors["volume_money_flow"]["cmf_1h"] = safe_float(inds["CMF"].get("cmf"))
    except Exception as exc:
        _logger.debug("OKX official indicators batch unavailable for %s: %s", inst_id, exc)

    # =========================================================================
    # 6. OKX 7 梯队量化因子（公开 REST 采集 + T3/T4 本地计算，失败显式降级）
    # =========================================================================
    closes_4h: List[float] = []
    highs_4h: List[float] = []
    lows_4h: List[float] = []
    macro_4h: Optional[str] = None
    if closes_1h:
        try:
            raw_4h = fetch_candles(inst_id, bar="4H", limit=100) or []
            if len(raw_4h) >= 6:
                try:
                    from scripts.factors.dual_engine import compute_4h_features as _compute_4h_feats
                except ImportError:
                    from factors.dual_engine import compute_4h_features as _compute_4h_feats
                _f4h = _compute_4h_feats(raw_4h, exclude_live_bar=True)
                if _f4h.get("atr_4h") is not None:
                    factors["volatility_channel"]["atr_4h"] = _f4h["atr_4h"]
                if _f4h.get("atr_4h_pct") is not None:
                    factors["volatility_channel"]["atr_4h_pct"] = _f4h["atr_4h_pct"]
                for _tk in (
                    "bars_4h",
                    "close_4h",
                    "rsi_4h",
                    "ema21_4h",
                    "ema55_4h",
                    "ret_3d_pct",
                    "ret_14d_pct",
                    "donchian_high_60_4h",
                    "donchian_low_60_4h",
                    "tp_resistance_4h",
                    "tp_support_4h",
                    "trend_guard_4h",
                ):
                    if _f4h.get(_tk) is not None:
                        factors["trend_momentum"][_tk] = _f4h[_tk]

                if (len(raw_4h) > 12 and len(raw_4h[0]) > 8 and str(raw_4h[0][8]) == "0"
                        and any(len(c) > 8 and str(c[8]) == "1" for c in raw_4h[1:])):
                    raw_4h = raw_4h[1:]
                closes_4h = [safe_float(c[4]) for c in reversed(raw_4h)]
                highs_4h = [safe_float(c[2]) for c in reversed(raw_4h)]
                lows_4h = [safe_float(c[3]) for c in reversed(raw_4h)]
                macro_4h = qf.classify_4h_macro_regime(closes_4h)
                if macro_4h is not None:
                    factors["trend_momentum"]["macro_4h_regime"] = macro_4h
        except Exception as exc:
            _logger.debug("4H macro regime fallback for %s: %s", inst_id, exc)

    trend_hint = macro_4h or ("BULL" if factors["chg24h"] > 0 else ("BEAR" if factors["chg24h"] < 0 else "CHOP"))

    # --- T4 动量确认（1H MACD(12,26,9) + 1H/15M RSI(14) 情境区间 + 顶底背离）---
    if closes_1h:
        qf.apply_momentum_tier(factors, closes_1h=closes_1h,
                               closes_15m=closes_15m, trend=trend_hint,
                               price=safe_float(factors.get('price')))
    else:
        # 没有 K 线 ⇒ 显式标缺失（默认值 0.0/RSI 50 会被读成"真实的中性动量"）
        qf.mark_momentum_missing(factors)

    # --- T3 筹码分布（24H 滚动 VWAP ± σ 带 + VPVR POC；直接复用已拉取的 15M K 线并剔除未收盘根）---
    try:
        raw_vp = raw_candles_15m if raw_candles_15m else fetch_candles(inst_id, bar="15m", limit=qf.VWAP_WINDOW_15M)
        if raw_vp:
            try:
                from scripts.factors.closed_bars import select_closed_bars as _select_closed_vp
            except ImportError:
                from factors.closed_bars import select_closed_bars as _select_closed_vp
            _closed_vp = _select_closed_vp(raw_vp, interval_ms=15 * 60_000, ascending=False)
            raw_vp_closed = _closed_vp if _closed_vp else raw_vp
            qf.apply_volume_profile_tier(factors, raw_candles_15m=raw_vp_closed,
                                         price=factors["price"])
        else:
            qf.mark_volume_profile_missing(factors)
    except Exception as exc:
        _logger.debug("Volume profile tier skipped for %s: %s", inst_id, exc)

    # --- T1 盘口微观结构（OBI / Top5/Top20 深度比 / 有效点差 bps）---
    qf.apply_microstructure_tier(
        factors, depth=depth_data, price=factors["price"], ct_val=float(item.get("ctVal") or 1.0)
    )
    # ★ `spread_bps` 现在缺失即 `None`（不许 0.0 冒充"零点差"），比较前必须先取值
    if depth_data and safe_float(factors["microstructure"].get("spread_bps")) > 0:
        factors["microstructure"]["spread_pct"] = round(
            factors["microstructure"]["spread_bps"] / 100.0, 4)

    # --- T0.5 订单流（5M/1H CVD、Taker 买卖比、量价背离）---
    if ccy:
        if venue == "gate":
            try:
                from scripts.factors.venue_derivatives import fetch_gate_taker_volume
            except ImportError:
                from factors.venue_derivatives import fetch_gate_taker_volume
            taker_5m = fetch_gate_taker_volume(inst_id, "5m", 12)
            taker_1h = fetch_gate_taker_volume(inst_id, "1H", 12)
            qf.apply_orderflow_tier(
                factors, taker_5m=taker_5m, taker_1h=taker_1h, closes_1h=closes_1h
            )
            factors["volume_money_flow"]["taker_net_usd"] = "--"
            if taker_5m:
                buy = safe_float(taker_5m[0][2]) if len(taker_5m[0]) > 2 else 0.0
                sell = safe_float(taker_5m[0][1]) if len(taker_5m[0]) > 1 else 0.0
                net_diff = buy - sell
                factors["volume_money_flow"]["taker_net_usd"] = (
                    f"{round(net_diff / 1e4, 1)}万 U" if abs(net_diff) >= 1e4
                    else f"{net_diff:.0f} U"
                )
        elif venue == "binance":
            try:
                from scripts.factors.venue_derivatives import fetch_binance_taker_volume
            except ImportError:
                from factors.venue_derivatives import fetch_binance_taker_volume
            ref_px = safe_float(factors.get("price"))
            taker_5m = fetch_binance_taker_volume(inst_id, "5m", 12, price=ref_px)
            taker_1h = fetch_binance_taker_volume(inst_id, "1H", 12, price=ref_px)
            qf.apply_orderflow_tier(
                factors, taker_5m=taker_5m, taker_1h=taker_1h, closes_1h=closes_1h
            )
            factors["volume_money_flow"]["taker_net_usd"] = "--"
            if taker_5m:
                buy = safe_float(taker_5m[0][2]) if len(taker_5m[0]) > 2 else 0.0
                sell = safe_float(taker_5m[0][1]) if len(taker_5m[0]) > 1 else 0.0
                net_diff = buy - sell
                factors["volume_money_flow"]["taker_net_usd"] = (
                    f"{round(net_diff / 1e4, 1)}万 U" if abs(net_diff) >= 1e4
                    else f"{net_diff:.0f} U"
                )
        else:
            taker_5m = qf.fetch_taker_volume(ccy, "5m")
            taker_1h = qf.fetch_taker_volume(ccy, "1H")
            qf.apply_orderflow_tier(factors, taker_5m=taker_5m, taker_1h=taker_1h,
                                    closes_1h=closes_1h)
            # 兼容既有消费端（前端/提示词旧的 taker_net_usd 字符串）
            # ★ 先置缺失：`taker_5m` 取不到时原实现留着默认 "0 U"，
            #   提示词会显示"5M主动吃单净差=0 U"——那是"零净流"这个**结论**。
            factors["volume_money_flow"]["taker_net_usd"] = "--"
            if taker_5m:
                buy = safe_float(taker_5m[0][2]) if len(taker_5m[0]) > 2 else 0.0
                sell = safe_float(taker_5m[0][1]) if len(taker_5m[0]) > 1 else 0.0
                net_diff = buy - sell
                factors["volume_money_flow"]["taker_net_usd"] = (
                    f"{round(net_diff / 1e4, 1)}万 U" if abs(net_diff) >= 1e4
                    else f"{net_diff:.0f} U")

    # --- T0 衍生品（费率/预测费率/ΔOI/账户多空比/清算脉冲）+ T1.5/T2（BTC/ETH 限定）---
    venue_deriv_snap: Optional[Dict[str, Any]] = None
    if ccy:
        if venue == "gate":
            try:
                from scripts.factors.venue_derivatives import fetch_gate_derivatives_snapshot
            except ImportError:
                from factors.venue_derivatives import fetch_gate_derivatives_snapshot
            snapshot = fetch_gate_derivatives_snapshot(ccy, inst_id)
            venue_deriv_snap = snapshot
            options_block = basis_block = loan_block = None
        elif venue == "binance":
            try:
                from scripts.factors.venue_derivatives import fetch_binance_derivatives_snapshot
            except ImportError:
                from factors.venue_derivatives import fetch_binance_derivatives_snapshot
            snapshot = fetch_binance_derivatives_snapshot(ccy, inst_id)
            venue_deriv_snap = snapshot
            options_block = basis_block = loan_block = None
        else:
            ul_y = "-".join(inst_id.split("-")[:2]) if "-" in inst_id else inst_id
            snapshot = qf.fetch_derivatives_snapshot(ccy, inst_id, ul_y)
            options_block = basis_block = loan_block = None
            if ccy in ("BTC", "ETH"):
                options_block = qf.fetch_option_snapshot(f"{ccy}-USD", ccy) or None
                basis_block = qf.fetch_quarterly_basis_inputs(ccy) or None
                loan_block = qf.fetch_loan_rate_snapshot() or None
        price_chg_1h_pct = None
        if len(closes_1h) >= 2 and closes_1h[-2] > 0:
            price_chg_1h_pct = (closes_1h[-1] - closes_1h[-2]) / closes_1h[-2] * 100.0
        qf.apply_derivatives_tier(
            factors, snapshot=snapshot, ct_val=item.get("ctVal", 1.0),
            price_chg_1h_pct=price_chg_1h_pct, price=safe_float(factors.get("price")),
            options_block=options_block,
            basis_block=basis_block, loan_block=loan_block)

    # SmartMoney Overlay（仅当真有数据源时覆盖缺失占位；无源时保留 available=False）
    if ccy in smart_money_pool:
        factors["smart_money_derivatives"]["available"] = True
        factors["smart_money_derivatives"]["reason"] = ""
        sm = smart_money_pool[ccy]
        ls = sm.get("longShortRatio", {})
        notional = sm.get("notional", {})
        win = sm.get("winRate", {})
        w_long = round(safe_float(ls.get("weightedLongRatio", 0.5)) * 100, 1)
        net_usdt = safe_float(notional.get("netNotionalUsdt", 0))
        net_str = f"{round(net_usdt / 1e4, 1)}万 U" if abs(net_usdt) >= 1e4 else f"{round(net_usdt, 0)} U"
        
        factors["smart_money_derivatives"]["weighted_long_pct"] = w_long
        factors["smart_money_derivatives"]["smart_money_flow_usd"] = net_str
        if ls.get("longShortRatio") is not None:
            factors["smart_money_derivatives"]["long_short_ratio"] = str(round(safe_float(ls.get("longShortRatio")), 2))
        long_avg = safe_float(notional.get("smartMoneyLongAvgEntry", 0))
        short_avg = safe_float(notional.get("smartMoneyShortAvgEntry", 0))
        if long_avg > 0:
            factors["smart_money_derivatives"]["avg_long_entry"] = f"{long_avg:.6g}"
        if short_avg > 0:
            factors["smart_money_derivatives"]["avg_short_entry"] = f"{short_avg:.6g}"
        long_win = safe_float(win.get("avgLongWinRate", 0))
        short_win = safe_float(win.get("avgShortWinRate", 0))
        if long_win > 0 or short_win > 0:
            parts = []
            if long_win > 0:
                parts.append(f"多胜率{round(long_win * 100, 1)}%")
            if short_win > 0:
                parts.append(f"空胜率{round(short_win * 100, 1)}%")
            factors["smart_money_derivatives"]["top_win_rate"] = " / ".join(parts)
        if w_long >= 65.0 and net_usdt > 0:
            factors["smart_money_derivatives"]["signal"] = "BULL_ACCUMULATION"
        elif w_long <= 35.0 and net_usdt < 0:
            factors["smart_money_derivatives"]["signal"] = "BEAR_DISTRIBUTION"

    # 横截面相对强弱 & 期现基差暂存字段（在池聚合完毕后由 assign_cross_sectional_rs_rank 统一排名再重算打分）
    rs_blk = factors.setdefault("relative_strength", {})
    if closes_1h:
        rs_blk["_closes_1h"] = closes_1h[-80:]
        if raw_1h_closed:
            rs_blk["_closes_1h_ts"] = [safe_float(c[0]) for c in reversed(raw_1h_closed)][-80:]
    if ccy and safe_float(factors.get("price")) > 0:
        if venue in ("gate", "binance"):
            idx_px = safe_float((venue_deriv_snap or {}).get("index_price"))
            perp_px = safe_float((venue_deriv_snap or {}).get("mark_price")) or safe_float(factors["price"])
            if idx_px > 0 and perp_px > 0:
                sp_bps = qf.compute_spot_perp_basis_bps(perp_px, idx_px)
                if sp_bps is not None:
                    rs_blk["perp_spot_basis_bps"] = sp_bps
        else:
            try:
                idx_rows = qf._public_get("/api/v5/market/index-tickers", {"instId": f"{ccy}-USD"}, 3.0)
                idx_px = safe_float(idx_rows[0].get("idxPx")) if (idx_rows and isinstance(idx_rows[0], dict)) else 0.0
                sp_bps = qf.compute_spot_perp_basis_bps(factors["price"], idx_px)
                if sp_bps is not None:
                    rs_blk["perp_spot_basis_bps"] = sp_bps
            except Exception as exc:
                _logger.debug("Spot-perp basis lookup failed for %s: %s", ccy, exc)

    # 结构位锚定信息（EMA21/55/200、摆动高低、近3根闭合摘要、候选止损止盈参考区间）
    try:
        anchors = qf.compute_structural_anchors(
            closes_1h=closes_1h,
            highs_1h=highs_1h,
            lows_1h=lows_1h,
            raw_1h=raw_1h_closed,
            raw_15m=raw_candles_15m,
            closes_4h=closes_4h,
            highs_4h=highs_4h,
            lows_4h=lows_4h,
            price=safe_float(factors.get("price")),
            atr_1h=safe_float(factors.get("volatility_channel", {}).get("atr_1h")),
            sl_atr_mult=safe_float(item.get("sl_atr_mult"), 2.0),
        )
        if anchors:
            factors["structural_anchors"] = anchors
    except Exception as exc:
        _logger.debug("Structural anchors computation skipped for %s: %s", inst_id, exc)

    # 补齐 event_sentinel / trigger_scanner 所需的 15m/1H 涨跌、结构与历史 BB 宽度序列
    try:
        from astra_backend.market_data.snapshot_schema import enrich_trigger_fields

        enrich_trigger_fields(
            factors,
            bars_15m=list(reversed(raw_candles_15m)) if raw_candles_15m else None,
            bars_1h=list(reversed(raw_1h_closed)) if raw_1h_closed else None,
        )
    except Exception as exc:
        _logger.debug("Trigger field enrichment skipped for %s: %s", inst_id, exc)

    # 4 态体制分类与复合 alpha 打分（-100~+100）
    classify_market_regime(factors, bb_width_history=factors.get("bb_width_history"))
    score_composite_alpha(factors)


    return factors

def update_factor_library() -> Dict[str, Any]:
    """Fetch and calculate multi-pillar factor library snapshot."""
    _init_pool = globals().get("_INITIAL_TARGET_INSTRUMENTS")
    instruments = (
        load_instruments()
        if (_init_pool is not None and TARGET_INSTRUMENTS is _init_pool)
        else TARGET_INSTRUMENTS
    ) or TARGET_INSTRUMENTS
    # 1. Smart Money Pool：仅 OKX Rubik 公开统计提供该维度；其他版本保持 available=False
    try:
        from astra_backend.editions import get_edition as _get_edition

        _venue = _get_edition().venue
    except Exception:
        _venue = "okx"
    if _venue != "okx":
        smart_money_pool = {}
    else:
        try:
            try:
                from scripts.factors.smart_money import fetch_smart_money_pool
            except ImportError:
                from factors.smart_money import fetch_smart_money_pool
            smart_money_pool = fetch_smart_money_pool(instruments)
        except Exception as e:
            _out_log.warning("[Factor Library] SmartMoney pool fetch fallback: %s", e)
            smart_money_pool = {}

    bulk_tickers: Dict[str, Dict[str, Any]] = {}
    _urllib_mod = globals().get("urllib")
    if instruments and _urllib_mod is not None and getattr(_urllib_mod.request.urlopen, "__module__", "") == "urllib.request":
        try:
            bulk_tickers = fetch_tickers_bulk("SWAP") or {}
        except Exception as bulk_exc:
            _out_log.debug("[Factor Library] Bulk ticker fetch fallback: %s", bulk_exc)
            bulk_tickers = {}

    # 2. Parallel Factor Computations (batch TTL disk cache flush at end of cycle)
    _qf = globals().get("qf")
    if _qf is not None:
        _qf.begin_cache_batch()
    try:
        with ThreadPoolExecutor(max_workers=6) as executor:
            if bulk_tickers:
                results = list(executor.map(
                    lambda item: compute_instrument_factors(
                        item, smart_money_pool, prefetched_ticker=bulk_tickers.get(item.get("instId"))
                    ),
                    instruments,
                ))
            else:
                results = list(executor.map(lambda item: compute_instrument_factors(item, smart_money_pool), instruments))
    finally:
        if _qf is not None:
            try:
                _qf.flush_disk_cache()
            except Exception as exc:
                _logger.debug("Factor library disk cache flush skipped: %s", exc)

    # 3. 横截面 BTC Beta 残差动量 + RS 排名 + 宏观风险叠加，随后重新计算综合打分
    if results:
        try:
            if _qf is not None:
                _qf.assign_cross_sectional_rs_rank(results)
            compute_pool_macro_overlay(results)
            for _inst_f in results:
                classify_market_regime(_inst_f, bb_width_history=_inst_f.get("bb_width_history"))
                score_composite_alpha(_inst_f)
        except Exception as e:
            _out_log.warning("[Factor Library] Cross-sectional RS rank warning: %s", e)

    snapshot = {
        "timestamp": int(time.time()),
        "time_str": datetime.now(_BJ).isoformat(sep=" ", timespec="seconds"),
        "instruments": results
    }

    # Atomic Write via mkstemp (eliminates concurrent .tmp collision)
    try:
        from astra_backend.market_data.snapshot_schema import atomic_write_snapshot

        atomic_write_snapshot(FACTOR_LIB_CACHE_FILE, snapshot)
    except Exception as e:
        _out_log.warning("[Factor Library] Cache write error: %s", e)

    return snapshot

if __name__ == "__main__":
    snap = update_factor_library()
    try:
        from scripts import market_data_health as _mdh

        _mdh.write_snapshot(path=os.path.join(DATA_DIR, "market_data_health.json"))
    except Exception as health_exc:
        _out_log.debug("Factor library market_data_health snapshot skipped: %s", health_exc)
    _out_log.info("✅ Factor Library Engine Snapshot Complete at %s:", snap["time_str"])
    for inst in snap["instruments"]:
        _out_log.info(
            "[%s] Alpha Score: %+5.1f | Signal: %-10s | ADX: %s | SM Long: %s%% | CMF: %s | Depth: %s",
            inst["name"],
            inst["composite_alpha_score"],
            inst["signal_recommendation"],
            inst["trend_momentum"]["adx_1h"],
            inst["smart_money_derivatives"]["weighted_long_pct"],
            inst["volume_money_flow"]["cmf_1h"],
            inst["microstructure"]["bid_ask_depth_ratio"],
        )
