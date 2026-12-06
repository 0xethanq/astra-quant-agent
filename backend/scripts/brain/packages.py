"""单标的数据包装配。

负责 `fetch_single_instrument_package` 的行情与指标装配：从行情接口与
`data/factor_library_snapshot.json` 组装 7 梯队量化因子，所有外部依赖与配置常量
由调用方按 kw-only 参数注入。
"""
import json
import os
import time
import urllib.request
from pathlib import Path

from typing import Any, Dict, Optional

# 行情取数失败可观测性：仅计数与每类首次告警，不改变取值行为
try:                      # 以脚本方式运行（SCRIPTS_DIR 在 sys.path 上）
    from market_data_health import note_failure
except ImportError:       # 以 scripts.brain.* 包被导入（PROJECT_ROOT 在 sys.path 上）
    from scripts.market_data_health import note_failure

#: 因子引擎快照（由 `scripts/factor_library.py` 每分钟原子替换）。
#: ⚠️ `ASTRA_DATA_DIR` 是测试沙箱变量（见 factor_library.py 的同名注释）：
#: 生产不设置它，故取值与"仓库根 data/"逐位相同。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 透传进 `pkg["quant_factors"]` 的梯队键（顺序即提示词里的展示顺序）
QUANT_FACTOR_TIERS = (
    "trend_momentum", "volatility_channel", "volume_money_flow",
    "microstructure", "smart_money_derivatives", "volume_profile",
    "options_structure",
)


def _factor_snapshot_path() -> str:
    data_dir = os.environ.get("ASTRA_DATA_DIR") or str(_PROJECT_ROOT / "data")
    return os.path.join(data_dir, "factor_library_snapshot.json")


def _load_quant_factor_entry(inst_id: str, *, path: str = None) -> Optional[Dict[str, Any]]:
    """从因子引擎快照里查找单标的条目；永不抛异常。"""
    target = path or _factor_snapshot_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return None
    instruments = snap.get("instruments") if isinstance(snap, dict) else None
    if not isinstance(instruments, list):
        return None
    for item in instruments:
        if not isinstance(item, dict):
            continue
        if str(item.get("instId")) == str(inst_id):
            return item
    return None


def load_quant_factor_tiers(inst_id: str, *, path: str = None) -> Dict[str, Any]:
    """按 `instId` 从因子引擎快照里取出各梯队因子块。

    **失败语义**：文件缺失/损坏/该标的缺席 ⇒ 返回空 dict（提示词侧据此
    显示"因子快照缺失"，**绝不编造中性因子**）。本函数**永不抛异常** ——
    它在每分钟一轮的主脑循环里，抛一次就毁掉整轮决策。
    """
    item = _load_quant_factor_entry(inst_id, path=path)
    if not item:
        return {}
    return {tier: item[tier] for tier in QUANT_FACTOR_TIERS
            if isinstance(item.get(tier), dict)}


_FOUR_STATE_REGIMES = {
    "TREND_EXPANSION",
    "SQUEEZE_BREAKOUT",
    "CHOP_MEAN_REVERSION",
    "VOL_SHOCK_CHAOS",
}


def load_quant_factor_meta(inst_id: str, *, path: str = None) -> Dict[str, Any]:
    """按 `instId` 取出因子快照顶层元信息（composite_alpha_score / signal_recommendation / relative_strength / structural_anchors / macro_overlay / market_regime）。"""
    item = _load_quant_factor_entry(inst_id, path=path)
    if not item:
        return {}
    out = {
        k: item[k]
        for k in ("composite_alpha_score", "signal_recommendation",
                  "relative_strength", "structural_anchors", "macro_overlay")
        if item.get(k) is not None
    }
    _mr = str(item.get("market_regime") or "").strip()
    if _mr in _FOUR_STATE_REGIMES:
        out["market_regime_4state"] = _mr
    return out


def _recompute_closed_fallback_metrics(
    pkg: Dict[str, Any],
    *,
    raw_15m=None,
    raw_1h=None,
    raw_4h=None,
) -> Optional[list]:
    """当原始 K 线包含 `confirm=='0'` 未收盘实时柱时，仅按已闭合 K 线重算兜底指标。"""
    try:
        try:
            from scripts.factors.closed_bars import strip_live_forming_bars
        except ImportError:
            from factors.closed_bars import strip_live_forming_bars
    except Exception:
        return raw_4h

    any_stripped = False
    if raw_15m:
        closed_15m, stripped_15m = strip_live_forming_bars(raw_15m, interval_ms=15 * 60_000)
        if stripped_15m:
            any_stripped = True
            pkg["recent_15m"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in reversed(closed_15m[-12:])]
            if len(closed_15m) >= 15:
                closes = [float(c[4]) for c in closed_15m]
                highs = [float(c[2]) for c in closed_15m]
                lows = [float(c[3]) for c in closed_15m]
                vols = [float(c[5]) for c in closed_15m]
                tr_list = [
                    max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                    for i in range(1, len(closes))
                ]
                if len(tr_list) >= 14:
                    pkg["atr_15m"] = round(sum(tr_list[-14:]) / 14, 4)
                    pkg["atr"] = pkg["atr_15m"]
                diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
                gains = [d if d > 0 else 0 for d in diffs]
                losses = [-d if d < 0 else 0 for d in diffs]
                if len(gains) >= 14:
                    avg_g = sum(gains[-14:]) / 14
                    avg_l = sum(losses[-14:]) / 14
                    rs = (avg_g / avg_l) if avg_l > 0 else 100.0
                    pkg["rsi"] = round(100.0 - (100.0 / (1.0 + rs)), 1)
                    pkg["rsi_15m"] = pkg["rsi"]
                pv_sum = sum(closes[i] * vols[i] for i in range(len(closes)))
                v_sum = sum(vols)
                if v_sum > 0 and pkg.get("price", 0) > 0:
                    vwap = pv_sum / v_sum
                    pkg["vwap_bias"] = round((pkg["price"] - vwap) / vwap * 100, 2)
                if len(vols) >= 6:
                    avg_v5 = sum(vols[-6:-1]) / 5
                    if avg_v5 > 0:
                        pkg["vol_ratio"] = round(vols[-1] / avg_v5, 2)
                obv = 0.0
                for i in range(1, len(closes)):
                    if closes[i] > closes[i - 1]:
                        obv += vols[i]
                    elif closes[i] < closes[i - 1]:
                        obv -= vols[i]
                pkg["obv_flow"] = "BULL_FLOW" if obv > 0 else ("BEAR_FLOW" if obv < 0 else "NEUTRAL")

    if raw_1h:
        closed_1h, stripped_1h = strip_live_forming_bars(raw_1h, interval_ms=60 * 60_000)
        if stripped_1h:
            any_stripped = True
            pkg["recent_1h"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in reversed(closed_1h[-12:])]
            if len(closed_1h) >= 15:
                closes_1h = [float(c[4]) for c in closed_1h]
                highs_1h = [float(c[2]) for c in closed_1h]
                lows_1h = [float(c[3]) for c in closed_1h]
                tr_list_1h = [
                    max(highs_1h[i] - lows_1h[i], abs(highs_1h[i] - closes_1h[i - 1]), abs(lows_1h[i] - closes_1h[i - 1]))
                    for i in range(1, len(closes_1h))
                ]
                if len(tr_list_1h) >= 14:
                    pkg["atr_1h"] = round(sum(tr_list_1h[-14:]) / 14, 4)
                    pkg["atr"] = pkg["atr_1h"]
                diffs_1h = [closes_1h[i] - closes_1h[i - 1] for i in range(1, len(closes_1h))]
                gains_1h = [d if d > 0 else 0 for d in diffs_1h]
                losses_1h = [-d if d < 0 else 0 for d in diffs_1h]
                if len(gains_1h) >= 14:
                    avg_g_1h = sum(gains_1h[-14:]) / 14
                    avg_l_1h = sum(losses_1h[-14:]) / 14
                    rs_1h = (avg_g_1h / avg_l_1h) if avg_l_1h > 0 else 100.0
                    pkg["rsi_1h"] = round(100.0 - (100.0 / (1.0 + rs_1h)), 1)
                if len(closes_1h) >= 10:
                    ma7_1h = sum(closes_1h[-7:]) / 7
                    ma20_1h = sum(closes_1h[-20:]) / min(len(closes_1h), 20)
                    if closes_1h[-1] > ma7_1h > ma20_1h:
                        pkg["structure_1h"] = "1H_SWING_BULL"
                    elif closes_1h[-1] < ma7_1h < ma20_1h:
                        pkg["structure_1h"] = "1H_SWING_BEAR"
                    else:
                        pkg["structure_1h"] = "1H_SWING_CHOP"

    closed_4h_out = raw_4h
    if raw_4h:
        closed_4h, stripped_4h = strip_live_forming_bars(raw_4h, interval_ms=4 * 60 * 60_000)
        if stripped_4h:
            any_stripped = True
            closed_4h_out = list(reversed(closed_4h))
            pkg["recent_4h"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in reversed(closed_4h[-8:])]
            if len(closed_4h) >= 8:
                closes_4h = [float(c[4]) for c in closed_4h]
                ma5_4h = sum(closes_4h[-5:]) / 5
                ma12_4h = sum(closes_4h[-12:]) / min(len(closes_4h), 12)
                if closes_4h[-1] > ma5_4h > ma12_4h:
                    pkg["macro_4h"] = "4H_MACRO_BULL (大级别多头通道)"
                elif closes_4h[-1] < ma5_4h < ma12_4h:
                    pkg["macro_4h"] = "4H_MACRO_BEAR (大级别空头承压)"
                else:
                    pkg["macro_4h"] = "4H_MACRO_RANGE (大级别区间震荡)"

    if any_stripped:
        pkg["data_quality"] = (
            "valid"
            if (
                pkg.get("price", 0) > 0
                and pkg.get("bidPx", 0) > 0
                and pkg.get("askPx", 0) >= pkg.get("bidPx", 0)
                and len(pkg.get("recent_15m") or []) >= 12
                and len(pkg.get("recent_1h") or []) >= 8
                and len(pkg.get("recent_4h") or []) >= 6
            )
            else "invalid"
        )
    return closed_4h_out


def _enrich_pkg_structural_anchors(pkg: Dict[str, Any]) -> None:
    """用本地 recent_* 或快照结构位补齐 `pkg['structural_anchors']`，供提示词直引真实价位。"""
    try:
        try:
            from scripts.factors.okx_quant_factors import compute_structural_anchors
        except ImportError:
            from factors.okx_quant_factors import compute_structural_anchors
    except Exception:
        return

    existing = pkg.get("structural_anchors")
    merged: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

    def _bars_series(rows):
        ordered = [r for r in reversed(rows or []) if isinstance(r, (list, tuple)) and len(r) >= 4]
        return (
            [float(r[3]) for r in ordered],
            [float(r[1]) for r in ordered],
            [float(r[2]) for r in ordered],
        )

    c1, h1, l1 = _bars_series(pkg.get("recent_1h"))
    c4, h4, l4 = _bars_series(pkg.get("recent_4h"))
    try:
        px = float(pkg.get("price") or 0.0)
        atr = float(pkg.get("atr_1h") or pkg.get("atr") or 0.0)
        if atr > 0 and px > 0:
            try:
                from scripts.risk_constants import apply_atr_floor as _apply_atr_floor
            except ImportError:
                from risk_constants import apply_atr_floor as _apply_atr_floor
            _atr_eff = round(_apply_atr_floor(atr, px, str(pkg.get("tier") or "")), 4)
            if _atr_eff > atr:
                if float(pkg.get("atr_1h") or 0.0) > 0:
                    pkg["atr_1h_raw"] = float(pkg.get("atr_1h") or 0.0)
                    pkg["atr_1h"] = _atr_eff
                if float(pkg.get("atr") or 0.0) > 0:
                    pkg["atr"] = _atr_eff
                atr = _atr_eff
        sl_mult = float(pkg.get("sl_atr_mult") or 2.0)
    except (TypeError, ValueError):
        px, atr, sl_mult = 0.0, 0.0, 2.0

    computed = compute_structural_anchors(
        closes_1h=c1,
        highs_1h=h1,
        lows_1h=l1,
        raw_1h=pkg.get("recent_1h"),
        raw_15m=pkg.get("recent_15m"),
        closes_4h=c4,
        highs_4h=h4,
        lows_4h=l4,
        price=px,
        atr_1h=atr,
        sl_atr_mult=sl_mult,
    )
    for k, v in (computed or {}).items():
        if k not in merged or merged[k] in (None, "", {}):
            merged[k] = v
    if merged:
        pkg["structural_anchors"] = merged


def fetch_single_instrument_package(item: Dict[str, Any], *,
                                   fetch_candles,
                                   fetch_single_indicator) -> Dict[str, Any]:
    """装配单标的数据包；两个行情函数由门面在**调用时**注入（理由见模块 docstring）。"""
    inst_id = item["instId"]
    name = item["name"]
    ccy = item.get("ccy", "")
    headers = {"User-Agent": "Mozilla/5.0"}

    pkg = {
        "instId": inst_id,
        "name": name,
        "type": item["type"],
        "precision": item["precision"],
        "price": 0.0,
        "chg24h": 0.0,
        "bidPx": 0.0,
        "askPx": 0.0,
        "fundingRate": 0.0,
        "oiUsd": "N/A",
        "vol24h": 0.0,
        "lsRatio": "N/A",
        "takerNetUsd": "N/A",
        "atr": 0.0,
        "rsi": 50.0,
        "vwap_bias": 0.0,
        "macd_hist": 0.0,
        "macd_accel": 0.0,
        # ★「不许假数据」：1.0 会被读成"量能正常"这个**结论**；不写就是缺失
        "vol_ratio": None,
        "obv_flow": "NEUTRAL",
        "adx_1h": 0.0,
        "smart_money": {
            "available": False,
            "reason": "Top100 加权多空比/净流无公开 V5 等价接口；持仓方向证据改用 OKX 官方 top-trader 的精英账户比/精英持仓比（见 T0 衍生品梯队）",
            "weighted_long_pct": "--",
            "net_flow_usdt": "--",
            "avg_long_entry": "--",
            "avg_short_entry": "--",
            "top_win_rate": "--"
        },
        "recent_15m": [],
        "recent_1h": [],
        "recent_4h": [],
        "data_quality": "invalid"
    }

    # 1. Ticker
    t_okx0 = time.time()
    try:
        req = urllib.request.Request(f"https://www.okx.com/api/v5/market/ticker?instId={inst_id}", headers=headers)
        with urllib.request.urlopen(req, timeout=3) as resp:
            d = json.loads(resp.read().decode("utf-8"))
            if d.get("code") == "0" and d.get("data"):
                t = d["data"][0]
                pkg["price"] = float(t.get("last", 0))
                pkg["bidPx"] = float(t.get("bidPx", pkg["price"]) or pkg["price"])
                pkg["askPx"] = float(t.get("askPx", pkg["price"]) or pkg["price"])
                op = float(t.get("open24h", 0) or 0)
                pkg["chg24h"] = round(((pkg["price"] - op) / op * 100) if op > 0 else 0, 2)
                pkg["vol24h"] = round(float(t.get("vol24h", 0) or 0), 2)
                pkg["okx_latency_ms"] = max(1, int(round((time.time() - t_okx0) * 1000)))
    except Exception as exc:
        note_failure("okx_ticker", exc)

    # 2. 15M Candles (recent 24, about 6 hours) & Technical Indicators Calculation
    try:
        d = {"data": fetch_candles(inst_id, bar="15m", limit=24)}
        if d["data"]:
            raw_candles = d["data"]
            pkg["recent_15m"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in raw_candles[:12]]

            # Calculate 15M indicators
            if len(raw_candles) >= 15:
                closes = [float(c[4]) for c in reversed(raw_candles)]
                highs = [float(c[2]) for c in reversed(raw_candles)]
                lows = [float(c[3]) for c in reversed(raw_candles)]
                vols = [float(c[5]) for c in reversed(raw_candles)]

                # ATR 15M
                tr_list = []
                for i in range(1, len(closes)):
                    tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
                    tr_list.append(tr)
                if len(tr_list) >= 14:
                    pkg["atr_15m"] = round(sum(tr_list[-14:]) / 14, 4)
                    pkg["atr"] = pkg["atr_15m"]

                # RSI 15M
                diffs = [closes[i] - closes[i-1] for i in range(1, len(closes))]
                gains = [d if d > 0 else 0 for d in diffs]
                losses = [-d if d < 0 else 0 for d in diffs]
                if len(gains) >= 14:
                    avg_g = sum(gains[-14:]) / 14
                    avg_l = sum(losses[-14:]) / 14
                    rs = (avg_g / avg_l) if avg_l > 0 else 100.0
                    pkg["rsi"] = round(100.0 - (100.0 / (1.0 + rs)), 1)
                    pkg["rsi_15m"] = pkg["rsi"]

                # VWAP Bias
                pv_sum = sum(closes[i] * vols[i] for i in range(len(closes)))
                v_sum = sum(vols)
                if v_sum > 0:
                    vwap = pv_sum / v_sum
                    pkg["vwap_bias"] = round((pkg["price"] - vwap) / vwap * 100, 2)

                # Volume Ratio：使用最近一根已收盘 K 线与前 5 根均量对齐比较
                if len(vols) >= 7:
                    avg_v5 = sum(vols[-7:-2]) / 5
                    if avg_v5 > 0:
                        pkg["vol_ratio"] = round(vols[-2] / avg_v5, 2)

                # OBV Flow
                obv = 0
                for i in range(1, len(closes)):
                    if closes[i] > closes[i-1]:
                        obv += vols[i]
                    elif closes[i] < closes[i-1]:
                        obv -= vols[i]
                pkg["obv_flow"] = "BULL_FLOW" if obv > 0 else ("BEAR_FLOW" if obv < 0 else "NEUTRAL")
        else:
            print(f"[AI Brain] ⚠️ {inst_id} 15m K线获取失败（www/aws/CLI 三级容灾均未取回），本包 15M 微观指标降级缺省")
    except Exception as exc:
        print(f"[AI Brain] ⚠️ {inst_id} 15m K线处理异常: {exc}")

    # 3. 1H Candles (recent 24, about 24 hours) & 1H ATR / 1H RSI
    try:
        d = {"data": fetch_candles(inst_id, bar="1H", limit=24)}
        if d["data"]:
            raw_1h = d["data"]
            pkg["recent_1h"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in raw_1h[:12]]
            if len(raw_1h) >= 15:
                closes_1h = [float(c[4]) for c in reversed(raw_1h)]
                highs_1h = [float(c[2]) for c in reversed(raw_1h)]
                lows_1h = [float(c[3]) for c in reversed(raw_1h)]

                tr_list_1h = []
                for i in range(1, len(closes_1h)):
                    tr = max(highs_1h[i] - lows_1h[i], abs(highs_1h[i] - closes_1h[i-1]), abs(lows_1h[i] - closes_1h[i-1]))
                    tr_list_1h.append(tr)
                if len(tr_list_1h) >= 14:
                    pkg["atr_1h"] = round(sum(tr_list_1h[-14:]) / 14, 4)
                    pkg["atr"] = pkg["atr_1h"]  # Elevate primary ATR to 1H

                diffs_1h = [closes_1h[i] - closes_1h[i-1] for i in range(1, len(closes_1h))]
                gains_1h = [d if d > 0 else 0 for d in diffs_1h]
                losses_1h = [-d if d < 0 else 0 for d in diffs_1h]
                if len(gains_1h) >= 14:
                    avg_g_1h = sum(gains_1h[-14:]) / 14
                    avg_l_1h = sum(losses_1h[-14:]) / 14
                    rs_1h = (avg_g_1h / avg_l_1h) if avg_l_1h > 0 else 100.0
                    pkg["rsi_1h"] = round(100.0 - (100.0 / (1.0 + rs_1h)), 1)

                # 1H Swing Structure
                if len(closes_1h) >= 10:
                    ma7_1h = sum(closes_1h[-7:]) / 7
                    ma20_1h = sum(closes_1h[-20:]) / min(len(closes_1h), 20)
                    if closes_1h[-1] > ma7_1h > ma20_1h:
                        pkg["structure_1h"] = "1H_SWING_BULL"
                    elif closes_1h[-1] < ma7_1h < ma20_1h:
                        pkg["structure_1h"] = "1H_SWING_BEAR"
                    else:
                        pkg["structure_1h"] = "1H_SWING_CHOP"
        else:
            print(f"[AI Brain] ⚠️ {inst_id} 1H K线获取失败（www/aws/CLI 三级容灾均未取回），1H ATR/RSI/结构字段降级缺省")
    except Exception as exc:
        print(f"[AI Brain] ⚠️ {inst_id} 1H K线处理异常: {exc}")

    # 4. 4H Candles (recent 100 bars ~= 16.5 days; structural features enriched post-cutoff)
    try:
        d = {"data": fetch_candles(inst_id, bar="4H", limit=100)}
        if d["data"]:
            raw_4h = d["data"]
            pkg["recent_4h"] = [[float(c[1]), float(c[2]), float(c[3]), float(c[4]), round(float(c[5]), 1)] for c in raw_4h[:8]]
            if len(raw_4h) >= 8:
                closes_4h = [float(c[4]) for c in reversed(raw_4h)]
                ma5_4h = sum(closes_4h[-5:]) / 5
                ma12_4h = sum(closes_4h[-12:]) / min(len(closes_4h), 12)
                if closes_4h[-1] > ma5_4h > ma12_4h:
                    pkg["macro_4h"] = "4H_MACRO_BULL (大级别多头通道)"
                elif closes_4h[-1] < ma5_4h < ma12_4h:
                    pkg["macro_4h"] = "4H_MACRO_BEAR (大级别空头承压)"
                else:
                    pkg["macro_4h"] = "4H_MACRO_RANGE (大级别区间震荡)"
        else:
            print(f"[AI Brain] ⚠️ {inst_id} 4H K线获取失败（www/aws/CLI 三级容灾均未取回），4H 宏观结构字段降级缺省")
    except Exception as exc:
        print(f"[AI Brain] ⚠️ {inst_id} 4H K线处理异常: {exc}")

    # 5. Funding Rate & OI
    if item["type"] == "crypto":
        try:
            req = urllib.request.Request(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}", headers=headers)
            with urllib.request.urlopen(req, timeout=3) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                if d.get("code") == "0" and d.get("data"):
                    pkg["fundingRate"] = round(float(d["data"][0].get("fundingRate", 0)) * 100, 4)
        except Exception as exc:
            note_failure("okx_funding_rate", exc)

        try:
            req = urllib.request.Request(f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst_id}", headers=headers)
            with urllib.request.urlopen(req, timeout=3) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                if d.get("code") == "0" and d.get("data"):
                    usd = float(d["data"][0].get("oiUsd", 0) or 0)
                    pkg["oiUsd"] = f"{round(usd / 1e8, 2)}亿 U" if usd > 1e8 else f"{round(usd / 1e4, 1)}万 U"
        except Exception as exc:
            note_failure("okx_open_interest", exc)

        if ccy:
            try:
                req = urllib.request.Request(f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={ccy}&period=5m", headers=headers)
                with urllib.request.urlopen(req, timeout=3) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    if d.get("code") == "0" and d.get("data") and len(d["data"]) > 0:
                        pkg["lsRatio"] = float(d["data"][0][1])
            except Exception as exc:
                note_failure("okx_ls_ratio", exc)

            try:
                req = urllib.request.Request(f"https://www.okx.com/api/v5/rubik/stat/taker-volume?ccy={ccy}&instType=CONTRACTS&period=5m", headers=headers)
                with urllib.request.urlopen(req, timeout=3) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    if d.get("code") == "0" and d.get("data") and len(d["data"]) > 0:
                        # OKX rubik/stat/taker-volume 返回列序: [ts, sellVol, buyVol]
                        s_vol = float(d["data"][0][1])
                        b_vol = float(d["data"][0][2])
                        net_diff = b_vol - s_vol
                        pkg["takerNetUsd"] = f"{round(net_diff / 1e4, 1)}万 U"
            except Exception as exc:
                note_failure("okx_taker_volume", exc)

        # 6. OKX ADX Trend Strength Indicator (1H) via direct REST (zero Node CLI fork)
        try:
            adx_data = fetch_single_indicator(inst_id, "ADX", bar="1H")
            if adx_data and "adx" in adx_data:
                pkg["adx_1h"] = float(adx_data.get("adx", 0.0) or 0.0)
        except Exception as exc:
            note_failure("okx_adx_1h", exc)

    required_market_data = (
        pkg["price"] > 0
        and pkg["bidPx"] > 0
        and pkg["askPx"] >= pkg["bidPx"]
        and len(pkg["recent_15m"]) >= 12
        and len(pkg["recent_1h"]) >= 8
        and len(pkg["recent_4h"]) >= 6
    )
    # 保留已退役的 pkg["calculus"] 兼容占位字段，不再计算内容
    pkg["quant_factors"] = load_quant_factor_tiers(inst_id)
    if item.get("tier"):
        pkg["tier"] = item.get("tier")
    if item.get("sl_atr_mult") is not None:
        pkg["sl_atr_mult"] = item.get("sl_atr_mult")
    _qf_meta = load_quant_factor_meta(inst_id)
    if _qf_meta:
        pkg.update(_qf_meta)
    pkg["data_quality"] = "valid" if required_market_data else "invalid"
    _closed_4h_full = _recompute_closed_fallback_metrics(
        pkg,
        raw_15m=locals().get("raw_candles"),
        raw_1h=locals().get("raw_1h"),
        raw_4h=locals().get("raw_4h"),
    )
    _enrich_pkg_structural_anchors(pkg)

    # 4H Dual-Engine 因子特征计算
    _raw_4h_full = _closed_4h_full or locals().get("raw_4h")
    if _raw_4h_full:
        try:
            try:
                from scripts.factors.dual_engine import compute_4h_features as _compute_4h_feats
            except ImportError:
                from factors.dual_engine import compute_4h_features as _compute_4h_feats
            _f4h = _compute_4h_feats(_raw_4h_full, exclude_live_bar=True)
            pkg["features_4h"] = _f4h
            for _k4, _v4 in _f4h.items():
                if _v4 is not None:
                    pkg[_k4] = _v4
        except Exception:
            pass

    # 降级补采路径下补全现价与核心因子
    if float(pkg.get("price") or 0.0) <= 0.0:
        try:
            from astra_backend.editions import active_venue as _pkg_active_venue
            if _pkg_active_venue("okx") != "okx":
                try:
                    from scripts.market_data_service import fetch_ticker as _fetch_ed_ticker
                except ImportError:
                    import market_data_service as _mds_mod
                    _fetch_ed_ticker = _mds_mod.fetch_ticker
                _ed_t = _fetch_ed_ticker(inst_id)
                if isinstance(_ed_t, dict) and float(_ed_t.get("last") or 0.0) > 0.0:
                    pkg["price"] = float(_ed_t.get("last", 0) or 0)
                    pkg["bidPx"] = float(_ed_t.get("bidPx", pkg["price"]) or pkg["price"])
                    pkg["askPx"] = float(_ed_t.get("askPx", pkg["price"]) or pkg["price"])
                    _ed_op = float(_ed_t.get("open24h", 0) or 0)
                    pkg["chg24h"] = round(((pkg["price"] - _ed_op) / _ed_op * 100) if _ed_op > 0 else 0, 2)
                    pkg["vol24h"] = round(float(_ed_t.get("vol24h", 0) or 0), 2)
                    if (
                        pkg["price"] > 0
                        and pkg["bidPx"] > 0
                        and pkg["askPx"] >= pkg["bidPx"]
                        and len(pkg["recent_15m"]) >= 12
                        and len(pkg["recent_1h"]) >= 8
                        and len(pkg["recent_4h"]) >= 6
                    ):
                        pkg["data_quality"] = "valid"
                        _enrich_pkg_structural_anchors(pkg)
        except Exception:
            pass
    # 1) 若因子库已给出慢速 4H EMA21/EMA55 宏观体制，统一对齐 `macro_4h`；
    _qf_tm = (pkg.get("quant_factors") or {}).get("trend_momentum") if isinstance(pkg.get("quant_factors"), dict) else None
    _m4_slow = str((_qf_tm or {}).get("macro_4h_regime") or "").upper()
    if _m4_slow == "BULL":
        pkg["macro_4h"] = "4H_MACRO_BULL (大级别多头通道)"
    elif _m4_slow == "BEAR":
        pkg["macro_4h"] = "4H_MACRO_BEAR (大级别空头承压)"
    elif _m4_slow == "RANGE":
        pkg["macro_4h"] = "4H_MACRO_RANGE (大级别区间震荡)"
    # 2) OKX 模拟盘下核对执行盘资金费率，畸形费率（如 ARB -1.01%/8h）直接透传给主脑，避免被主网费率掩盖。
    if item.get("type") == "crypto":
        try:
            from scripts.okx_runtime import current_environment as _pkg_cur_env
            _pkg_env = _pkg_cur_env()
            if getattr(_pkg_env, "simulated", False) and getattr(_pkg_env, "configured", False):
                from scripts import okx_rest as _pkg_okx_rest
                if callable(getattr(_pkg_okx_rest, "funding_rate", None)):
                    _demo_fr_row = _pkg_okx_rest.funding_rate(inst_id, env=_pkg_env)
                    if isinstance(_demo_fr_row, dict) and _demo_fr_row.get("fundingRate") not in (None, ""):
                        _demo_fr_pct = round(float(_demo_fr_row["fundingRate"]) * 100, 4)
                        if abs(_demo_fr_pct - float(pkg.get("fundingRate") or 0.0)) >= 0.03:
                            pkg["mainnetFundingRate"] = pkg.get("fundingRate")
                            pkg["fundingRate"] = _demo_fr_pct
                        pkg["funding_rate_available"] = True
        except Exception:
            pass

    if item.get("type") == "crypto":
        _qf_smd = (pkg.get("quant_factors") or {}).get("smart_money_derivatives") if isinstance(pkg.get("quant_factors"), dict) else None
        if isinstance(_qf_smd, dict) and _qf_smd.get("funding_rate_pct") is not None:
            if pkg.get("fundingRate") in (None, "", "--", "N/A", 0, 0.0):
                pkg["fundingRate"] = _qf_smd["funding_rate_pct"]
            pkg["funding_rate_available"] = True
        elif pkg.get("fundingRate") not in (None, "", "--", "N/A", 0, 0.0):
            pkg["funding_rate_available"] = True

    # 标的体制状态（综合 4H 宏观、1H 结构与 1H ADX 趋势强度）
    m4h = str(pkg.get("macro_4h") or "")
    s1h = str(pkg.get("structure_1h") or "")
    adx_v = float(pkg.get("adx_1h", 0.0) or 0.0)
    if "BULL" in m4h and "BULL" in s1h and adx_v >= 20.0:
        pkg["market_regime"] = "STRONG_TREND_BULL"
    elif "BEAR" in m4h and "BEAR" in s1h and adx_v >= 20.0:
        pkg["market_regime"] = "STRONG_TREND_BEAR"
    elif "RANGE" in m4h or "CHOP" in s1h or (0.0 < adx_v < 20.0):
        pkg["market_regime"] = "CHOP_RANGE"
    elif m4h and s1h:
        pkg["market_regime"] = "TRANSITION"
    else:
        pkg["market_regime"] = None
    if pkg.get("market_regime_4state") in _FOUR_STATE_REGIMES:
        pkg["market_regime"] = pkg["market_regime_4state"]
    return pkg


def load_factor_snapshot_index(
    *,
    path: Optional[str] = None,
    max_age_seconds: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """一次性读取因子库快照并按 `instId` 建索引；缺失/损坏/过期返回空字典。"""
    target = path or _factor_snapshot_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return {}
    if not isinstance(snap, dict):
        return {}
    if max_age_seconds is not None:
        now = time.time()
        ts_val: Optional[float] = None
        raw_ts = snap.get("timestamp")
        if raw_ts is not None:
            try:
                ts_val = float(raw_ts)
            except (TypeError, ValueError):
                ts_val = None
        if ts_val is None or ts_val <= 0:
            try:
                ts_val = os.path.getmtime(target)
            except OSError:
                return {}
        age = now - ts_val
        if age < -60.0 or age > float(max_age_seconds):
            return {}
    instruments = snap.get("instruments")
    if not isinstance(instruments, list):
        return {}
    index: Dict[str, Dict[str, Any]] = {}
    for entry in instruments:
        if isinstance(entry, dict) and entry.get("instId"):
            index[str(entry["instId"])] = entry
    return index


def build_package_from_cached_sources(
    item: Dict[str, Any],
    *,
    prefetched_factor: Optional[Dict[str, Any]] = None,
    snapshot_entry: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """复用本周期预取行情(`all_factors`)与新鲜因子库快照装配单标的数据包。

    零外网 HTTP 请求；任一关键输入缺失或无效时返回 `None` 触发单标回退补采。
    """
    if not isinstance(item, dict) or not item.get("instId"):
        return None
    if not isinstance(prefetched_factor, dict) or not prefetched_factor.get("market_data_valid"):
        return None
    if not isinstance(snapshot_entry, dict):
        return None

    tm = snapshot_entry.get("trend_momentum")
    ms = snapshot_entry.get("microstructure")
    smd = snapshot_entry.get("smart_money_derivatives")
    if not (isinstance(tm, dict) and isinstance(ms, dict) and isinstance(smd, dict)):
        return None

    vc = snapshot_entry.get("volatility_channel") if isinstance(snapshot_entry.get("volatility_channel"), dict) else {}
    mf = snapshot_entry.get("volume_money_flow") if isinstance(snapshot_entry.get("volume_money_flow"), dict) else {}

    try:
        price = float(prefetched_factor.get("price") or 0.0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    try:
        bid_px = float(prefetched_factor.get("bidPx") or ms.get("bid_px") or price)
        ask_px = float(prefetched_factor.get("askPx") or ms.get("ask_px") or price)
    except (TypeError, ValueError):
        return None
    if bid_px <= 0 or ask_px < bid_px:
        return None

    t1_bull = prefetched_factor.get("trend_1h_bullish")
    t1_bear = prefetched_factor.get("trend_1h_bearish")
    if t1_bull is None and t1_bear is None:
        return None
    if t1_bull and not t1_bear:
        structure_1h = "1H_SWING_BULL"
    elif t1_bear and not t1_bull:
        structure_1h = "1H_SWING_BEAR"
    else:
        structure_1h = "1H_SWING_CHOP"

    t4_bull = prefetched_factor.get("trend_4h_bullish")
    t4_bear = prefetched_factor.get("trend_4h_bearish")
    if t4_bull is None and t4_bear is None:
        return None
    if t4_bull and not t4_bear:
        macro_4h = "4H_MACRO_BULL (大级别多头通道)"
    elif t4_bear and not t4_bull:
        macro_4h = "4H_MACRO_BEAR (大级别空头承压)"
    else:
        macro_4h = "4H_MACRO_RANGE (大级别区间震荡)"

    adx_val = tm.get("adx_1h")
    try:
        adx_v = float(adx_val or 0.0)
    except (TypeError, ValueError):
        adx_v = 0.0

    if "BULL" in macro_4h and "BULL" in structure_1h and adx_v >= 20.0:
        market_regime: Optional[str] = "STRONG_TREND_BULL"
    elif "BEAR" in macro_4h and "BEAR" in structure_1h and adx_v >= 20.0:
        market_regime = "STRONG_TREND_BEAR"
    elif "RANGE" in macro_4h or "CHOP" in structure_1h or (0.0 < adx_v < 20.0):
        market_regime = "CHOP_RANGE"
    else:
        market_regime = "TRANSITION"

    atr_1h = round(float(prefetched_factor.get("atr_1h") or vc.get("atr_1h") or 0.0), 4)
    atr_15m = round(float(prefetched_factor.get("atr_15m") or 0.0), 4)
    atr = atr_1h if atr_1h > 0 else round(float(prefetched_factor.get("atr") or 0.0), 4)

    rsi_15m = tm.get("rsi_15m") if tm.get("rsi_15m") is not None else prefetched_factor.get("rsi")
    rsi_1h = tm.get("rsi_1h")
    vwap_bias = tm.get("vwap_bias_pct") if tm.get("vwap_bias_pct") is not None else prefetched_factor.get("vwap_bias")
    macd_hist = tm.get("macd_hist") if tm.get("macd_hist") is not None else prefetched_factor.get("macd_hist")
    macd_accel = tm.get("macd_accel") if tm.get("macd_accel") is not None else prefetched_factor.get("macd_accel")
    vol_ratio = prefetched_factor.get("vol_ratio") if prefetched_factor.get("vol_ratio") is not None else mf.get("vol_ratio")
    obv_flow = prefetched_factor.get("obv_flow") or mf.get("obv_flow") or "NEUTRAL"

    chg24h = snapshot_entry.get("chg24h")
    if chg24h is None:
        chg24h = prefetched_factor.get("change24h", 0.0)

    if smd.get("available"):
        smart_money = {
            "available": True,
            "weighted_long_pct": smd.get("weighted_long_pct", "--"),
            "net_flow_usdt": smd.get("smart_money_flow_usd", mf.get("taker_net_usd", "--")),
            "avg_long_entry": smd.get("avg_long_entry", "--"),
            "avg_short_entry": smd.get("avg_short_entry", "--"),
            "top_win_rate": smd.get("top_win_rate", "--"),
        }
    else:
        smart_money = {
            "available": False,
            "reason": "Top100 加权多空比/净流无公开 V5 等价接口；持仓方向证据改用 OKX 官方 top-trader 的精英账户比/精英持仓比（见 T0 衍生品梯队）",
            "weighted_long_pct": "--",
            "net_flow_usdt": "--",
            "avg_long_entry": "--",
            "avg_short_entry": "--",
            "top_win_rate": "--",
        }

    quant_factors = {
        tier: snapshot_entry[tier]
        for tier in QUANT_FACTOR_TIERS
        if isinstance(snapshot_entry.get(tier), dict)
    }

    pkg: Dict[str, Any] = {
        "instId": str(item["instId"]),
        "name": str(item.get("name") or prefetched_factor.get("name") or ""),
        "ccy": str(item.get("ccy") or ""),
        "type": item.get("type", prefetched_factor.get("type", "crypto")),
        "precision": item.get("precision", prefetched_factor.get("precision", 4)),
        "tier": prefetched_factor.get("tier") or item.get("tier", "tier_2_momentum"),
        "sl_atr_mult": prefetched_factor.get("sl_atr_mult") if prefetched_factor.get("sl_atr_mult") is not None else item.get("sl_atr_mult"),
        "price": price,
        "chg24h": chg24h,
        "bidPx": bid_px,
        "askPx": ask_px,
        "fundingRate": smd.get("funding_rate_pct") if smd.get("funding_rate_pct") is not None else "--",
        "funding_rate_available": smd.get("funding_rate_pct") is not None,
        "oiUsd": smd.get("oi_usd") or "--",
        "vol24h": prefetched_factor.get("vol24h", 0.0),
        "lsRatio": smd.get("long_short_ratio") if smd.get("long_short_ratio") is not None else "--",
        "takerNetUsd": mf.get("taker_net_usd") or "--",
        "spread_bps": ms.get("spread_bps") if ms.get("spread_bps") is not None else "--",
        "atr": atr,
        "atr_1h": atr_1h,
        "atr_15m": atr_15m,
        "rsi": rsi_15m if rsi_15m is not None else 50.0,
        "rsi_15m": rsi_15m,
        "rsi_1h": rsi_1h,
        "vwap_bias": vwap_bias if vwap_bias is not None else 0.0,
        "macd_hist": macd_hist if macd_hist is not None else 0.0,
        "macd_accel": macd_accel if macd_accel is not None else 0.0,
        "vol_ratio": vol_ratio,
        "obv_flow": obv_flow,
        "adx_1h": adx_val if adx_val is not None else 0.0,
        "structure_1h": structure_1h,
        "macro_4h": macro_4h,
        "market_regime": market_regime,
        "smart_money": smart_money,
        "quant_factors": quant_factors,
        "recent_15m": [],
        "recent_1h": [],
        "recent_4h": [],
        "data_quality": "valid",
        "source": "cached_prefetched_and_snapshot",
    }
    for meta_key in ("composite_alpha_score", "signal_recommendation",
                     "relative_strength", "structural_anchors", "macro_overlay"):
        if snapshot_entry.get(meta_key) is not None:
            pkg[meta_key] = snapshot_entry[meta_key]
    _snap_mr = str(snapshot_entry.get("market_regime") or "").strip()
    if _snap_mr in _FOUR_STATE_REGIMES:
        pkg["market_regime_4state"] = _snap_mr
        pkg["market_regime"] = _snap_mr
    _features_4h = {
        "bars_4h": int(tm.get("bars_4h") or 0),
        "close_4h": tm.get("close_4h"),
        "atr_4h": vc.get("atr_4h") if vc.get("atr_4h") is not None else prefetched_factor.get("atr_4h"),
        "atr_4h_pct": vc.get("atr_4h_pct") if vc.get("atr_4h_pct") is not None else prefetched_factor.get("atr_4h_pct"),
        "rsi_4h": tm.get("rsi_4h") if tm.get("rsi_4h") is not None else prefetched_factor.get("rsi_4h"),
        "ema21_4h": tm.get("ema21_4h") if tm.get("ema21_4h") is not None else prefetched_factor.get("ema21_4h"),
        "ema55_4h": tm.get("ema55_4h") if tm.get("ema55_4h") is not None else prefetched_factor.get("ema55_4h"),
        "ret_3d_pct": tm.get("ret_3d_pct") if tm.get("ret_3d_pct") is not None else prefetched_factor.get("ret_3d_pct"),
        "ret_14d_pct": tm.get("ret_14d_pct") if tm.get("ret_14d_pct") is not None else prefetched_factor.get("ret_14d_pct"),
        "donchian_high_60_4h": tm.get("donchian_high_60_4h") if tm.get("donchian_high_60_4h") is not None else prefetched_factor.get("donchian_high_60_4h"),
        "donchian_low_60_4h": tm.get("donchian_low_60_4h") if tm.get("donchian_low_60_4h") is not None else prefetched_factor.get("donchian_low_60_4h"),
    }
    for level_key in ("tp_resistance_4h", "tp_support_4h"):
        levels = prefetched_factor.get(level_key)
        _features_4h[level_key] = levels if levels is not None else tm.get(level_key)
    pkg["features_4h"] = _features_4h
    for _k4, _v4 in _features_4h.items():
        if _v4 is not None:
            pkg[_k4] = _v4
    _enrich_pkg_structural_anchors(pkg)
    return pkg
