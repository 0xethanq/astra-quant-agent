"""多因子提取与单标的因子数据包装配。

封装 `fetch_single_instrument_data`；`fetch_candles_direct`、`news_sentiment_file`、
`instrument_profile` 与 `load_adaptive_config` 采用调用期参数注入以兼容配置热重载与测试补丁。
"""
import json
import os
import sys
import time
import urllib
import warnings

from astra_backend.execution import (
    calc_atr,
    calc_bollinger_squeeze,
    calc_ema,
    calc_macd_histogram_acceleration,
    calc_obv_trend,
    calc_rsi,
    effective_risk_per_trade,
    quantize_size,
)
from astra_backend.config import env_str
from astra_backend.execution.entry_health import candle_expiry_ms
from astra_backend.editions import active_venue as _active_venue
from astra_backend.math_utils import safe_float
from scripts.factors.range_repricing import build_range_setup, closed_range_bars


def fetch_single_instrument_data(item, all_positions, usdt_available, *,
                                 news_sentiment_file,
                                 fetch_candles_direct,
                                 instrument_profile,
                                 load_adaptive_config):
    """装配单个标的的多因子特征字典。依赖由门面注入，理由见模块 docstring。"""
    inst_id = item["instId"]
    name = item["name"]
    asset_type = item["type"]
    base_sz = item["base_sz"]
    # 交易所最小下单量与步长（OKX 多数永续为 0.01 张），此前被代码的 int()+max(1,..) 完全忽略
    min_sz = float(item.get("minSz", 1) or 1)
    lot_sz = float(item.get("lotSz") or min_sz or 1)
    min_notional = float(item.get("minNotional") or 0.0)
    _eq_for_risk = float(usdt_available or 0.0)
    if all_positions:
        try:
            from scripts.trader.sizing import resolve_account_equity_usdt
            _pos_factors = [{"position": p} for p in all_positions if isinstance(p, dict)]
            _eq_for_risk = max(_eq_for_risk, resolve_account_equity_usdt(_eq_for_risk, all_factors=_pos_factors))
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to resolve account equity for risk sizing: %s", exc)

    f = {
        "instId": inst_id,
        "name": name,
        "type": asset_type,
        "base_sz": base_sz,
        "sz": base_sz,
        "precision": item["precision"],
        "tickSz": item.get("tickSz"),
        "ctVal": item["ctVal"],
        "risk_per_trade_usd": effective_risk_per_trade(item.get("risk_per_trade_usd", 0.0), _eq_for_risk),
        "minSz": min_sz,
        "lotSz": lot_sz,
        "minNotional": min_notional,
        # 标的分级信息随因子包下发，供拦截插件与提示词按「层级」而非写死币种名做通用判断
        "tier": item.get("tier", "tier_2_momentum"),
        "max_leverage": item.get("max_leverage", 3),
        "sl_atr_mult": item.get("sl_atr_mult", 2.2),
        "price": 0.0,
        "change24h": 0.0,
        "vol24h": 0.0,
        # 市场观测与技术指标初值显式置为 None，由下游 market_data_valid 门禁校验有效性
        "rsi": None,
        "rsi_7": None,
        "ema9": None,
        "ema21": None,
        "ema55": None,
        "ema21_slope_pct": None,
        "vwap": None,
        "vwap_bias": None,
        "macd_hist": None,
        "macd_accel": None,
        "obv_flow": None,
        "bb_bandwidth": None,
        "bb_squeeze": None,
        # `atr`/`price` 保留 0.0 **哨兵**：结尾 `market_data_valid` 硬闸 `price > 0 and atr > 0`，
        # 三条下游（signals/position_exit/scale_out）都先查该闸 ⇒ fail-closed，不会当成"零波动"。
        "atr": 0.0,
        "atr_1h": 0.0,
        "atr_15m": 0.0,
        "atr_4h": 0.0,
        "atr_4h_pct": None,
        "rsi_4h": None,
        "ret_3d_pct": None,
        "ret_14d_pct": None,
        "donchian_high_60_4h": None,
        "donchian_low_60_4h": None,
        "ema21_4h": None,
        "ema55_4h": None,
        "atr_pct": None,
        "vol_15m": None,
        "vol_ma20": None,
        "vol_ratio": None,
        "is_bull_candle_15m": None,
        "is_bear_candle_15m": None,
        "lower_wick_ratio": None,
        "upper_wick_ratio": None,
        "market_regime": None,
        "range_setup_15m": None,
        "structure_1h": None,
        "trend_1h_bullish": None,
        "trend_4h_bullish": None,
        "trend_1h_bearish": None,
        "trend_4h_bearish": None,
        "sentiment_score": 0.0,
        "position": None,
        "market_data_valid": False,
        "usdtAvailable": usdt_available
    }

    # Match existing position
    for p in all_positions:
        if p.get("instId") == inst_id:
            pos_val = float(p.get("pos", 0) or 0)
            if abs(pos_val) > 1e-12:
                _raw_side = str(p.get("posSide") or p.get("side") or "net").strip().lower()
                _norm_side = _raw_side if _raw_side in ("long", "short") else ("long" if pos_val > 0 else "short")
                _pos_ct = float(p["ctVal"]) if p.get("ctVal") else float(item["ctVal"] or 1.0)
                _pos_avg = float(p.get("avgPx", 0) or 0.0)
                _pos_lev = max(1.0, float(p.get("lever", 3) or 3.0))
                _pos_margin = safe_float(p.get("margin") or p.get("imr") or p.get("initialMargin"))
                if _pos_margin <= 0 and _pos_avg > 0 and _pos_ct > 0:
                    _pos_margin = round(abs(pos_val) * _pos_ct * _pos_avg / _pos_lev, 4)
                f["position"] = {
                    "instId": inst_id,
                    "name": name,
                    "side": _norm_side,
                    "posSide": _norm_side,
                    "pos": abs(pos_val),
                    "avgPx": float(p.get("avgPx", 0)),
                    "markPx": safe_float(p.get("markPx")),
                    "cTime": p.get("cTime"),
                    "uTime": p.get("uTime"),
                    "upl": float(p.get("upl", 0)),
                    "uplRatio": float(p.get("uplRatio", 0) or 0),
                    "lever": p.get("lever", "3"),
                    "margin": _pos_margin,
                    "venue": str(p.get("venue") or p.get("exchange") or _active_venue()).lower(),
                    "exchange": str(p.get("venue") or p.get("exchange") or _active_venue()).lower(),
                    # ⚠️ 单位覆盖（历史外所行容错）：若持仓记录自带该场所的原生单位
                    # （旧多所接管的遗留字段），`pos × ctVal × price` 必须用它自己的
                    # `ctVal`/`minSz`/`precision` —— 沿用 OKX 合约池的面值会把名义额
                    # 与手续费算错几个数量级。
                    # OKX 持仓记录不带这些键 ⇒ 值为 `None` ⇒ 下游回落到 `f[...]`，
                    # OKX 路径逐位不变。
                    "ctVal": (float(p["ctVal"]) if p.get("ctVal") else None),
                    "minSz": (float(p["minSz"]) if p.get("minSz") else None),
                    "precision": p.get("precision"),
                    "raw": p.get("raw", {}),
                }
                break

    try:
        from scripts.factors.closed_bars import strip_live_forming_bars as _strip_live_bars
    except ImportError:
        from factors.closed_bars import strip_live_forming_bars as _strip_live_bars

    # 1. Fetch 15M Candles
    # 拉取 60 根 15M K 线以确保 EMA55 具备完整计算窗口
    raw_15m = fetch_candles_direct(inst_id, "15m", 60)
    if raw_15m:
        as_of_ms = int(time.time() * 1000)
        f["range_bars_15m"] = closed_range_bars(raw_15m, as_of_ms=as_of_ms)
        f["range_setup_15m"] = build_range_setup(f["range_bars_15m"], as_of_ms=as_of_ms)
        # 现价允许取最新一根 bar 收盘价，技术指标与结构仅消费已收盘 K 线
        f["price"] = float(raw_15m[0][4]) if raw_15m[0] and len(raw_15m[0]) >= 5 else 0.0
        _closed_15m, _stripped_15m = _strip_live_bars(raw_15m, interval_ms=15 * 60_000)
        candles_15m = _closed_15m if _closed_15m else list(reversed(raw_15m))
        closes = [float(c[4]) for c in candles_15m]
        vols = [float(c[5]) if len(c) > 5 else 1.0 for c in candles_15m]

        if f["price"] <= 0 and closes:
            f["price"] = closes[-1]
        f["rsi"] = calc_rsi(closes, 14)
        f["rsi_7"] = calc_rsi(closes, 7)
        f["ema9"] = calc_ema(closes, 9)
        f["ema21"] = calc_ema(closes, 21)
        f["ema55"] = calc_ema(closes, 55)
        
        # Calculate EMA21 Slope over last 3 bars
        if len(closes) >= 5 and f["ema21"] is not None:
            prev_e21 = calc_ema(closes[:-3], 21)
            if prev_e21:            # None/0 ⇒ 保持缺失，不写 0.0（那是"斜率走平"这个结论）
                f["ema21_slope_pct"] = (f["ema21"] - prev_e21) / prev_e21 * 100.0

        f["atr"] = calc_atr(candles_15m, 14)
        if f["price"] > 0:
            f["atr_pct"] = (f["atr"] / f["price"]) * 100.0

        # MACD Acceleration
        m_line, m_sig, m_hist, m_accel = calc_macd_histogram_acceleration(closes)
        f["macd_hist"] = round(m_hist, 4)
        f["macd_accel"] = round(m_accel, 4)
        f["macd_accel_pct"] = (round(m_accel / f["price"] * 100.0, 4) if f["price"] > 0 else None)

        # OBV Flow
        _, obv_flow = calc_obv_trend(closes, vols)
        f["obv_flow"] = obv_flow

        # Bollinger Bands & Squeeze
        bw, std_d, is_sq = calc_bollinger_squeeze(closes)
        f["bb_bandwidth"] = round(bw, 2)
        f["bb_squeeze"] = is_sq

        # Multi-scale VWAP & Bias
        cum_pv = sum([closes[i] * vols[i] for i in range(-15, 0)])
        cum_v = sum(vols[-15:])
        f["vwap"] = (cum_pv / cum_v) if cum_v > 0 else None
        if f["vwap"] is not None and f["vwap"] > 0:
            f["vwap_bias"] = ((f["price"] - f["vwap"]) / f["vwap"]) * 100.0
        
        # 取最近一根已收盘的 15M K 线计算影线形态（若未剥离 confirm=="0" 头，则避开末尾形成根）
        last_c = candles_15m[-1] if _stripped_15m else (candles_15m[-2] if len(candles_15m) >= 2 else candles_15m[-1])
        c_open, c_high, c_low, c_close = float(last_c[1]), float(last_c[2]), float(last_c[3]), float(last_c[4])
        f["bidPx"] = f["price"]
        f["askPx"] = f["price"]
        # Fetch Real-time Orderbook Ticker BBO (Best Bid & Ask) for Precision Limit Placement
        try:
            if _active_venue() == "okx":
                req_t = urllib.request.Request(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}", headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req_t, timeout=3) as response_t:
                    d_t = json.loads(response_t.read().decode("utf-8"))
                    if d_t.get("code") == "0" and "data" in d_t and len(d_t["data"]) > 0:
                        t_item = d_t["data"][0]
                        f["bidPx"] = float(t_item.get("bidPx", f["price"]) or f["price"])
                        f["askPx"] = float(t_item.get("askPx", f["price"]) or f["price"])
            else:
                try:
                    from scripts.market_data_service import fetch_ticker as _fetch_venue_ticker
                except ImportError:
                    from market_data_service import fetch_ticker as _fetch_venue_ticker
                t_item = _fetch_venue_ticker(inst_id)
                if isinstance(t_item, dict):
                    f["bidPx"] = float(t_item.get("bidPx", f["price"]) or f["price"])
                    f["askPx"] = float(t_item.get("askPx", f["price"]) or f["price"])
        except Exception as _bbo_err:
            # BBO 获取失败时退回最新价并保留显式告警日志
            warnings.warn(
                f"[factors] {inst_id} BBO 盘口取价失败，bid/ask 退回最新价（限价精度降级）: {_bbo_err!r}",
                RuntimeWarning)

        f["is_bull_candle_15m"] = (c_close > c_open)
        f["is_bear_candle_15m"] = (c_close < c_open)
        
        total_len = max(c_high - c_low, f["price"] * 0.0001)
        lower_wick = min(c_open, c_close) - c_low
        upper_wick = c_high - max(c_open, c_close)
        # total_len > 0 守卫：防止价格或高低差退化为 0 时出现除零错误
        if total_len > 0:
            f["lower_wick_ratio"] = lower_wick / total_len
            f["upper_wick_ratio"] = upper_wick / total_len
        
        # 量比使用最近一根已收盘 15M 成交量对比前 20 根已收盘均量（避免重复剥离已收盘根）
        _closed_vols = vols if _stripped_15m else vols[:-1]
        f["vol_15m"] = _closed_vols[-1] if _closed_vols else None
        _baseline = _closed_vols[:-1]             # ② 基线再排除"被比较的那根"本身
        if _baseline:
            _tail = _baseline[-20:]
            f["vol_ma20"] = sum(_tail) / len(_tail)
        if f["vol_ma20"] is not None and f["vol_ma20"] > 0 and f["vol_15m"] is not None:
            f["vol_ratio"] = round(f["vol_15m"] / f["vol_ma20"], 2)

    # 2. Fetch 1H & 4H Trend Confluence
    raw_1h = fetch_candles_direct(inst_id, "1H", 35)
    if raw_1h:
        _closed_1h, _ = _strip_live_bars(raw_1h, interval_ms=60 * 60_000)
        c_1h = _closed_1h if _closed_1h else list(reversed(raw_1h))
        f["bars_1h"] = list(c_1h[-32:])
        closes_1h = [float(c[4]) for c in c_1h]
        highs_1h = [float(c[2]) for c in c_1h]
        lows_1h = [float(c[3]) for c in c_1h]
        
        # 1H ATR 14 for Macro Swing Protection
        f["atr_1h"] = calc_atr(c_1h, 14)
        f["atr_15m"] = f["atr"]
        # 这条 `max(..., price * 0.012)` 是"ATR 下限"，
        #   平静行情里它会**主导** —— 实测 6/6 标的（BTC 83k / ETH 2.6k / SOL 118 …）
        #   下限均大于 1H ATR 与 1.5×15M ATR。后果：仓位标定（`raw_dyn_sz` 用 `atr_val`）
        #   与止损宽度实际上按 **价格的固定 1.2%** 而非市场真实波动走。
        #   这是**风险参数**不是假数据（它明示是下限），但对"按波动自适应"的预期有偏差；
        #   高波动时段（真实 ATR > 1.2% 价）才会回到按波动标定。
        try:
            from scripts.risk_constants import effective_atr_floor_ratio as _atr_floor_fn
        except ImportError:
            from risk_constants import effective_atr_floor_ratio as _atr_floor_fn
        _atr_floor_ratio = _atr_floor_fn(str(item.get("tier") or ""))
        f["atr"] = max(f["atr_1h"], f["atr_15m"] * 1.5, f["price"] * _atr_floor_ratio)
        # 仅在现价 > 0 时计算 atr_pct，否则交由结尾 market_data_valid 门禁拦截
        if f["price"] > 0:
            f["atr_pct"] = (f["atr"] / f["price"]) * 100.0
        
        e9_1h = calc_ema(closes_1h, 9)
        e21_1h = calc_ema(closes_1h, 21)
        
        if e9_1h is not None and e21_1h is not None:
            f["trend_1h_bullish"] = (e9_1h >= e21_1h and closes_1h[-1] >= e21_1h * 0.996)
            f["trend_1h_bearish"] = (e9_1h <= e21_1h and closes_1h[-1] <= e21_1h * 1.004)

        recent_low = min(lows_1h[-5:])
        prev_low = min(lows_1h[-15:-5])
        recent_high = max(highs_1h[-5:])
        prev_high = max(highs_1h[-15:-5])

        # 结构判定需要 15 根（[-15:-5] 与 [-5:]）⇒ 不够就保持缺失
        if len(lows_1h) >= 15 and len(highs_1h) >= 15:
            if recent_low < prev_low and recent_high < prev_high:
                f["structure_1h"] = "LH_LL"
            elif recent_high > prev_high and recent_low > prev_low:
                f["structure_1h"] = "HH_HL"
            else:
                f["structure_1h"] = "CHOP"
    
    raw_4h = fetch_candles_direct(inst_id, "4H", 100)
    if raw_4h:
        try:
            from scripts.factors.dual_engine import compute_4h_features as _compute_4h_feats
        except ImportError:
            from factors.dual_engine import compute_4h_features as _compute_4h_feats
        _f4h = _compute_4h_feats(raw_4h, exclude_live_bar=True)
        f["features_4h"] = _f4h
        if _f4h.get("atr_4h") is not None:
            f["atr_4h"] = _f4h["atr_4h"]
        for _fk in (
            "atr_4h_pct",
            "rsi_4h",
            "ret_3d_pct",
            "ret_14d_pct",
            "donchian_high_60_4h",
            "donchian_low_60_4h",
            "tp_resistance_4h",
            "tp_support_4h",
            "ema21_4h",
            "ema55_4h",
        ):
            if _f4h.get(_fk) is not None:
                f[_fk] = _f4h[_fk]
        _closed_4h, _ = _strip_live_bars(raw_4h, interval_ms=4 * 3600_000)
        if _closed_4h:
            trend_bar_open_ms = _closed_4h[-1][0]
            f["trend_4h_bar_open_ms"] = trend_bar_open_ms
        c_4h = _closed_4h if _closed_4h else list(reversed(raw_4h))
        closes_4h = [float(c[4]) for c in c_4h]
        _close_4h = closes_4h[-1]
        # 慢速 4H 宏观趋势判定（优先 EMA21/EMA55 ±0.4% 并行收盘确认；样本不足时回退 EMA9/EMA21 ±0.25%）
        e21_4h = calc_ema(closes_4h, 21)
        e55_4h = calc_ema(closes_4h, 55) if len(closes_4h) >= 55 else None
        if e21_4h is not None and e55_4h is not None and e55_4h > 0:
            _gap_4h = (e21_4h - e55_4h) / e55_4h
            f["trend_4h_bullish"] = (_gap_4h >= 0.004 and _close_4h >= e55_4h)
            f["trend_4h_bearish"] = (_gap_4h <= -0.004 and _close_4h <= e55_4h)
        else:
            e9_4h = calc_ema(closes_4h, 9)
            if e9_4h is not None and e21_4h is not None and e21_4h > 0:
                _gap_4h = (e9_4h - e21_4h) / e21_4h
                f["trend_4h_bullish"] = (_gap_4h >= 0.0025 and _close_4h >= e21_4h)
                f["trend_4h_bearish"] = (_gap_4h <= -0.0025 and _close_4h <= e21_4h)

    # 3. Dynamic Multi-Wave Regime Classification (Strict 15M + 1H + 4H Real-Time Alignment)
    # Anti-Inertia Fix: Never classify as BEAR_TREND if short-term 15M is actively reversing upwards (EMA9 > EMA21) or price > 15M EMA21/55
    # 任一核心趋势输入缺失时保持 market_regime 为 None（未知），不以 CHOP 兜底
    _ema_ready = (f["ema9"] is not None and f["ema21"] is not None and f["price"] > 0)
    _trend_ready = (f["trend_1h_bullish"] is not None or f["trend_1h_bearish"] is not None)
    if _ema_ready and _trend_ready:
        is_15m_bullish = (f["ema9"] >= f["ema21"] and f["price"] >= f["ema21"] * 0.998)
        is_15m_bearish = (f["ema9"] <= f["ema21"] and f["price"] <= f["ema21"] * 1.002)
        if f["trend_1h_bullish"] and is_15m_bullish and (f["structure_1h"] == "HH_HL" or f["price"] >= f["ema21"]):
            f["market_regime"] = "BULL_TREND"
        elif f["trend_1h_bearish"] and is_15m_bearish and (f["structure_1h"] == "LH_LL" or f["price"] <= f["ema21"]):
            f["market_regime"] = "BEAR_TREND"
        else:
            # If 1H says bearish but 15M is rebounding upwards (e.g. V-reversal), strictly lock into CHOP / TRANSITION
            f["market_regime"] = "CHOP"

    # 4. Load Real-time News Sentiment
    if os.path.exists(news_sentiment_file):
        try:
            with open(news_sentiment_file, "r", encoding="utf-8") as f_news:
                n_data = json.load(f_news)
                coins_s = n_data.get("coins_sentiment", {})
                if name in coins_s and isinstance(coins_s[name], dict):
                    coin_s = coins_s[name]
                    ratio_status = str(coin_s.get("ratio_status") or "").strip().lower()
                    if ratio_status == "missing":
                        f["sentiment_available"] = False
                    else:
                        f["sentiment_score"] = float(coin_s.get("sentiment_factor_score", 0.0) or 0.0)
                        f["sentiment_available"] = True
                else:
                    # 仅在标的命中有效舆情数据且非 missing 时置 sentiment_available=True（区分 0 分中性与缺失）
                    f["sentiment_available"] = False
        except Exception as _sent_err:
            f["sentiment_available"] = False
            warnings.warn(
                f"[factors] {name} 舆情文件读取失败，sentiment_score 保持默认"
                f"（标记 sentiment_available=False，不得当成中性）: {_sent_err!r}",
                RuntimeWarning)

    # 6. Dynamic Equal-Risk Position Sizing with AI Self-Evolution Kelly Multipliers
    adaptive_cfg = load_adaptive_config()
    pos_multipliers = adaptive_cfg.get("position_size_multipliers", {})
    pos_mult = float(pos_multipliers.get(f["name"], 1.0))

    sl_mult = float(instrument_profile(f, asset_type).get("sl_atr_mult", 1.3))
    atr_val = max(f["atr"], f["price"] * 0.005)
    if f["ctVal"] > 0 and atr_val > 0:
        raw_dyn_sz = (f["risk_per_trade_usd"] * pos_mult) / (f["ctVal"] * atr_val * sl_mult)
        f["sz"] = quantize_size(raw_dyn_sz, lot_sz) if pos_mult > 0 else 0.0
    else:
        f["sz"] = quantize_size(base_sz * pos_mult, lot_sz) if pos_mult > 0 else 0.0
    if 0 < f["sz"] < min_sz:
        f["sz"] = 0.0
    # 基准风险额推导出的数量不足交易所最小下单量 -> 标记供日志诊断，不直接阻断 AI/V3 结构止损重算
    f["size_below_exchange_min"] = bool(f["sz"] <= 0 and pos_mult > 0)

    market_data_valid = (
        len(raw_15m) >= 30
        and len(raw_1h) >= 20
        and len(raw_4h) >= 20
        and f["price"] > 0
        and f["atr"] > 0
        and f.get("bidPx", 0) > 0
        and f.get("askPx", 0) >= f.get("bidPx", 0)
        # 校验核心指标（RSI / EMA）均已有效产出，避免缺失值流入信号层
        and f["rsi"] is not None
        and f["ema9"] is not None
        and f["ema21"] is not None
        and f["ema55"] is not None
    )
    f.update(market_expiry_ms=candle_expiry_ms(raw_15m, raw_1h, raw_4h))
    f["market_data_valid"] = market_data_valid
    if not market_data_valid:
        f["sz"] = 0

    # 仅在生产或显式沙箱 `ASTRA_DATA_DIR` 下安全透传最新因子库快照中的正交/衍生品字段
    try:
        _fl_mod = sys.modules.get("scripts.factor_library")
        _fl_path = getattr(_fl_mod, "FACTOR_LIB_CACHE_FILE", None) if _fl_mod is not None else None
        if not _fl_path and (env_str("ASTRA_DATA_DIR") or ("pytest" not in sys.modules and "unittest" not in sys.modules)):
            _fl_path = os.path.join(
                env_str("ASTRA_DATA_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"),
                "factor_library_snapshot.json",
            )
        if _fl_path and os.path.exists(_fl_path):
            with open(_fl_path, "r", encoding="utf-8") as _fp:
                _snap = json.load(_fp)
            if abs(time.time() - float(_snap.get("timestamp") or 0)) <= 300.0:
                for _item in (_snap.get("instruments") or []):
                    if isinstance(_item, dict) and _item.get("instId") == inst_id:
                        _tm = _item.get("trend_momentum") or {}
                        _vc = _item.get("volatility_channel") or {}
                        _sm = _item.get("smart_money_derivatives") or {}
                        _rs = _item.get("relative_strength") or {}
                        if not float(f.get("atr_4h") or 0.0) and _vc.get("atr_4h"):
                            f["atr_4h"] = _vc.get("atr_4h")
                        for _fk in ("atr_4h_pct",):
                            if f.get(_fk) is None and _vc.get(_fk) is not None:
                                f[_fk] = _vc.get(_fk)
                        for _fk in (
                            "rsi_4h",
                            "ret_3d_pct",
                            "ret_14d_pct",
                            "donchian_high_60_4h",
                            "donchian_low_60_4h",
                            "ema21_4h",
                            "ema55_4h",
                        ):
                            if f.get(_fk) is None and _tm.get(_fk) is not None:
                                f[_fk] = _tm.get(_fk)
                        if _tm.get("macd_accel_pct") is not None:
                            f["macd_accel_pct"] = _tm.get("macd_accel_pct")
                        if _sm.get("oi_price_quadrant"):
                            f["oi_price_quadrant"] = _sm.get("oi_price_quadrant")
                        if _rs:
                            f["relative_strength"] = dict(_rs)
                        break
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Failed to enrich relative strength / macro factor context: %s", exc)

    return f
