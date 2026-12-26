"""全市场提示词装配。

将各标的的行情、量化因子、账户上下文与策略快照渲染为发给模型的用户提示词；
所有风险常量、路径与门面辅助函数由调用方按参数注入以保持同源生效。
"""
import datetime
import json
import os
import sqlite3
from typing import Any, Dict, List



def construct_full_market_prompt(packages: List[Dict[str, Any]], pos_summary: str = "[MISSING_CONTEXT:account_positions]", active_positions_detail: List[Dict[str, Any]] = None, pending_orders_detail: List[Dict[str, Any]] = None, current_time_str: str = "", usdt_available: float = None, runtime_context_out: Dict[str, Any] = None, policy_snapshot: Dict[str, Any] = None, *,
                             safe_float=None, sl_atr_mult_for=None,
                             build_risk_budget_text=None, active_profile=None,
                             apply_module_layout=None, system_version=None,
                             ai_memory_md_file=None, ai_memory_file=None,
                             news_sentiment_file=None, max_leverage=None, min_leverage=None,
                             max_scale_in_count=None, min_scale_in_confidence=None,
                             max_margin_equity_ratio=None,
                             _build_position_lines=None, _build_pending_order_lines=None) -> str:
    # 支持门面显式传参及 AST 抽取独立执行时的 globals 同名解析（不用默认参数以免固化导入期快照）
    from astra_backend.config import env_str
    _g = globals()

    def _resolve(_name, _fallback=None):
        """按名解析注入项：`_g` 里没有时用 `_fallback`。

        ⚠️ 为什么不是 `_g["NAME"]`：本函数体会被 `tests/llm/test_prompt_rendering_isolated.py`
        **按 AST 抽取后隔离 exec**，那个命名空间只注入它**已知**的名字。用裸下标
        会让"新增一个注入项"直接 KeyError 打挂隔离测试 —— 而隔离测试本来就
        **不该**知道实现细节（它测的是渲染，不是依赖清单）。
        故：显式参数 → `_g` → 回退（懒 import 或 `_g` 取）。
        """
        if _name in _g:
            return _g[_name]
        if _fallback is not None:
            return _fallback()
        raise KeyError(_name)

    if safe_float is None:
        safe_float = _resolve("safe_float", lambda: safe_float)
    if sl_atr_mult_for is None:
        sl_atr_mult_for = _resolve("_sl_atr_mult_for", lambda: _sl_atr_mult_for)
    if build_risk_budget_text is None:
        build_risk_budget_text = _resolve("build_risk_budget_text", lambda: build_risk_budget_text)
    if active_profile is None:
        active_profile = _resolve("active_profile", lambda: active_profile)
    if apply_module_layout is None:
        apply_module_layout = _resolve("apply_module_layout", lambda: apply_module_layout)
    if system_version is None:
        system_version = _resolve("__version__", lambda: __version__)
    if ai_memory_md_file is None:
        ai_memory_md_file = _resolve("AI_MEMORY_MD_FILE", lambda: AI_MEMORY_MD_FILE)
    if ai_memory_file is None:
        ai_memory_file = _resolve("AI_MEMORY_FILE", lambda: AI_MEMORY_FILE)
    if news_sentiment_file is None:
        news_sentiment_file = _resolve("NEWS_SENTIMENT_FILE", lambda: NEWS_SENTIMENT_FILE)
    if max_leverage is None:
        max_leverage = _resolve("MAX_LEVERAGE", lambda: MAX_LEVERAGE)
    if min_leverage is None:
        min_leverage = _resolve("MIN_LEVERAGE", lambda: MIN_LEVERAGE)
    if max_scale_in_count is None:
        max_scale_in_count = _resolve("MAX_SCALE_IN_COUNT", lambda: MAX_SCALE_IN_COUNT)
    if min_scale_in_confidence is None:
        min_scale_in_confidence = _resolve("MIN_SCALE_IN_CONFIDENCE", lambda: MIN_SCALE_IN_CONFIDENCE)
    if max_margin_equity_ratio is None:
        max_margin_equity_ratio = _resolve("MAX_MARGIN_EQUITY_RATIO", lambda: MAX_MARGIN_EQUITY_RATIO)
    if _build_position_lines is None:
        _build_position_lines = _resolve(
            "_build_position_lines",
            lambda: __import__("scripts.brain.account_text", fromlist=["x"]).build_position_lines)
    if _build_pending_order_lines is None:
        _build_pending_order_lines = _resolve(
            "_build_pending_order_lines",
            lambda: __import__("scripts.brain.account_text", fromlist=["x"]).build_pending_order_lines)

    try:
        from scripts.prompt_library import active_ai_locale as _active_ai_locale
        _is_en_ai = (_active_ai_locale() == "en-US")
    except Exception:
        _ai_loc_raw = str(env_str("ASTRA_AI_LOCALE") or "").strip().lower()
        _is_en_ai = not _ai_loc_raw.startswith("zh")

    _tz_name = str(env_str("ASTRA_TIMEZONE") or "").strip() or "UTC"
    _tz_offset_label = None
    try:
        from astra_backend.time_utils import (
            get_business_timezone as _get_biz_tz,
            get_business_timezone_name as _get_biz_tz_name,
            timezone_offset_label as _tz_offset_label,
        )
        _tz_name = _get_biz_tz_name()
        tz_bj = _get_biz_tz()
    except Exception:
        try:
            from zoneinfo import ZoneInfo as _ZI
            tz_bj = _ZI(_tz_name)
        except Exception:
            tz_bj = datetime.timezone.utc
            _tz_name = "UTC"
    _dt_now = datetime.datetime.now(tz_bj)
    if _tz_offset_label is not None:
        _tz_lbl = _tz_offset_label(_dt_now)
    else:
        _off = _dt_now.utcoffset()
        _mins = int(_off.total_seconds() // 60) if _off is not None else 0
        if _mins == 0:
            _tz_lbl = "UTC"
        else:
            _sg = "+" if _mins >= 0 else "-"
            _am = abs(_mins)
            _tz_lbl = f"UTC{_sg}{_am // 60}" if _am % 60 == 0 else f"UTC{_sg}{_am // 60}:{_am % 60:02d}"
    _tz_tag = _tz_lbl if _is_en_ai else ("北京时间" if _tz_name == "Asia/Shanghai" else _tz_lbl)
    now_bj_str = current_time_str or _dt_now.strftime(f"%Y-%m-%d %H:%M:%S ({_tz_tag})")
    _recent_intents_by_inst: Dict[str, List[str]] = {}
    if news_sentiment_file:
        _intents_path = os.path.join(os.path.dirname(os.path.abspath(news_sentiment_file)), "open_order_intents.json")
        if os.path.exists(_intents_path):
            try:
                with open(_intents_path, "r", encoding="utf-8") as _if:
                    _raw_intents = json.load(_if)
                if isinstance(_raw_intents, list):
                    _now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
                    _four_h_ms = 4 * 3600 * 1000
                    for _it in _raw_intents:
                        if not isinstance(_it, dict):
                            continue
                        _iid = str(_it.get("instId") or "")
                        _its = int(_it.get("ts") or 0)
                        if not _iid or _its <= 0 or (_now_ms - _its) > _four_h_ms:
                            continue
                        _age_m = max(0, int((_now_ms - _its) / 60000))
                        _side_s = str(_it.get("side") or "")
                        _ep_obj = _it.get("entry_plan")
                        _ep_px = _ep_obj.get("entry_price") if isinstance(_ep_obj, dict) else None
                        _px_s = _it.get("px") or _it.get("limit_px") or (_ep_px if _ep_px not in (None, "") else "--")
                        _recent_intents_by_inst.setdefault(_iid, []).append(
                            f"{_side_s}@{_px_s}({_age_m}m ago)" if _is_en_ai else f"{_side_s}@{_px_s}({_age_m}m前)"
                        )
            except Exception as exc:
                import logging

                logging.getLogger(__name__).debug("Skipped open_order_intents summary in prompt: %s", exc)
    market_lines = []
    # 全市场大盘广度哨兵（纯内联遍历 packages，兼容隔离 AST exec 单测）
    _btc_state, _eth_state = "--", "--"
    _above_vwap, _below_vwap = 0, 0
    for _bp in packages:
        _bn = str(_bp.get("name") or _bp.get("instId") or "").upper()
        _bm4 = str(_bp.get("macro_4h") or "--").split(" ", 1)[0]
        _bs1 = str(_bp.get("structure_1h") or "--")
        if _bn.startswith("BTC"):
            _btc_state = f"{_bm4}/{_bs1}"
        elif _bn.startswith("ETH"):
            _eth_state = f"{_bm4}/{_bs1}"
        _bqf = _bp.get("quant_factors") if isinstance(_bp.get("quant_factors"), dict) else {}
        _bvp = _bqf.get("volume_profile") if isinstance(_bqf.get("volume_profile"), dict) else {}
        _bpos = str(_bvp.get("value_area_position") or "")
        if _bpos == "ABOVE_VWAP":
            _above_vwap += 1
        elif _bpos == "BELOW_VWAP":
            _below_vwap += 1
    if packages and (_btc_state != "--" or _eth_state != "--" or _above_vwap or _below_vwap):
        if _is_en_ai:
            market_lines.append(
                f"[Market Breadth Sentinel] BTC={_btc_state} | ETH={_eth_state} | VWAP breadth: {_above_vwap} above / {_below_vwap} below "
                "(Warning: when BTC/ETH are 4H bearish and most alts trade below VWAP, avoid low-conviction knife-catching longs)"
            )
        else:
            market_lines.append(
                f"【全市场大盘广度哨兵】BTC={_btc_state} | ETH={_eth_state} | VWAP位置分布: 上方 {_above_vwap} 币 / 下方 {_below_vwap} 币 "
                f"(⚠️ 当BTC/ETH处于4H空头且多数币位于VWAP下方时，严禁低置信度逆势接飞刀重仓做多)"
            )
    for p in packages:
        quality = p.get("data_quality", "invalid")

        sm = p.get("smart_money", {})
        # 0 / None / 空统一显示为 "--"，避免将缺省初值误读为有效数值
        adx_val = p.get("adx_1h") or "--"
        # 止损基准不再硬编码「1.5~2.0x」——它必须等于真正下单用的那一套
        # （池条目 per-instrument sl_atr_mult 优先，资产类别档兜底），否则提示词与执行面
        # 又是两份口径（模型以为 1.5~2.0x，实际按 1.4x 下单）。
        sl_atr_desc = (
            f"{sl_atr_mult_for(p):g}x 1H ATR (execution-aligned)"
            if _is_en_ai else f"{sl_atr_mult_for(p):g}x 1H ATR（与执行层同源）"
        )

        # 组装 7 梯队量化因子上下文（保持内联取值，不新增模块级 helper）
        qf_tiers = p.get("quant_factors") if isinstance(p.get("quant_factors"), dict) else {}
        tm = qf_tiers.get("trend_momentum") if isinstance(qf_tiers.get("trend_momentum"), dict) else {}
        mf = qf_tiers.get("volume_money_flow") if isinstance(qf_tiers.get("volume_money_flow"), dict) else {}
        ms = qf_tiers.get("microstructure") if isinstance(qf_tiers.get("microstructure"), dict) else {}
        smd = qf_tiers.get("smart_money_derivatives") if isinstance(qf_tiers.get("smart_money_derivatives"), dict) else {}
        vp = qf_tiers.get("volume_profile") if isinstance(qf_tiers.get("volume_profile"), dict) else {}
        op = qf_tiers.get("options_structure") if isinstance(qf_tiers.get("options_structure"), dict) else {}

        def _t(block, key, default="--"):
            """梯队取值：缺失/占位一律显式显示 `--`（绝不编造中性值）。"""
            v = block.get(key, default) if isinstance(block, dict) else default
            return default if v is None or v == "" else v

        # 费率与 OI 的"老字段"（`p['fundingRate']` 等）来自主脑自己那一次取数，
        # 梯队快照缺失时它们仍在 —— 两处同源时优先显示梯队值，避免一格两值。
        funding_show = _t(smd, "funding_rate_pct", p.get("fundingRate", "--"))
        oi_show = _t(smd, "oi_usd", p.get("oiUsd", "--"))
        ls_show = _t(smd, "long_short_ratio", p.get("lsRatio", "--"))
        taker_show = _t(mf, "taker_net_usd", p.get("takerNetUsd", "--"))
        spread_show = _t(ms, "spread_bps", p.get("spread_bps", "--"))

        if _is_en_ai:
            tier_line_t0 = (
                f"- T0 Derivatives: Funding={funding_show}% | Next={_t(smd, 'next_funding_rate_pct')}% "
                f"| Crowding={_t(smd, 'funding_crowding')} | OI={oi_show} | 1H dOI={_t(smd, 'oi_chg_1h_pct')}% "
                f"| OI-Quadrant={_t(smd, 'oi_price_quadrant')} | Retail L/S={ls_show} "
                f"| EliteAcct={_t(smd, 'elite_account_ratio')} | ElitePos={_t(smd, 'elite_position_ratio')} "
                f"| EliteDiv={_t(smd, 'elite_divergence')} | LiqLong={_t(smd, 'liquidation_long_usd')}U "
                f"| LiqShort={_t(smd, 'liquidation_short_usd')}U ({_t(smd, 'liquidation_bias')}) "
                f"| LiqCluster={_t(smd, 'liquidation_cluster_top')}"
            )
            tier_line_t05 = (
                f"- T0.5 Flow & CVD: 5M TakerNet={taker_show} | 5M CVD={_t(mf, 'cvd_5m_usd')}U "
                f"| 1H CVD={_t(mf, 'cvd_1h_usd')}U | TakerRatio={_t(mf, 'taker_buy_sell_ratio')} "
                f"| CVD-Div={_t(mf, 'cvd_divergence')}"
            )
            tier_line_t1 = (
                f"- T1 Orderbook & Depth: OBI={_t(ms, 'obi_pct')}%/{_t(ms, 'obi_robust_pct')}%(robust) ({_t(ms, 'depth_bias')}, reliable={_t(ms, 'depth_reliable')}) "
                f"| Top5Depth={_t(ms, 'bid_ask_depth_ratio')} | Top20Depth={_t(ms, 'depth_ratio_20')} "
                f"| Spread={spread_show}bps | 15M VolRatio={p.get('vol_ratio') or '--'}x "
                f"| OBV={p.get('obv_flow', '--')} | CMF={_t(mf, 'cmf_1h')}"
                f"{'' if str(_t(ms, 'depth_reliable')) == 'True' else ' (Warning: depth skewed by single cancelable wall -> do not treat OBI as directional)'}"
            )
            tier_line_t3 = (
                f"- T3 Value Area & POC: 24H VWAP={_t(vp, 'vwap_24h')} (bias {_t(tm, 'vwap_bias_pct')}%) "
                f"| Sigma={_t(vp, 'vwap_sigma_pct')}% | VA=[VAL={_t(vp, 'val')}, VAH={_t(vp, 'vah')}] "
                f"| VPVR POC={_t(vp, 'vpvr_poc')} | Pos={_t(vp, 'value_area_position')}/{_t(vp, 'vwap_extreme_band')}"
            )
            tier_line_t4 = (
                f"- T4 Momentum & Oscillators: 1H RSI(14)={_t(tm, 'rsi_1h', p.get('rsi_1h', '--'))} ({_t(tm, 'rsi_zone')}) "
                f"| 15M RSI(14)={_t(tm, 'rsi_15m', p.get('rsi_15m', '--'))} "
                f"| 1H MACD(12,26,9) hist={_t(tm, 'macd_hist')}[{_t(tm, 'macd_hist_pct')}%px] "
                f"(accel={_t(tm, 'macd_accel')}[{_t(tm, 'macd_accel_pct')}%px], "
                f"state={_t(tm, 'macd_momentum_state')}, div={_t(tm, 'macd_divergence')}) "
                f"| RSI-Div={_t(tm, 'rsi_divergence')} | 1H ADX={adx_val} | 1H ATR(14)={(p.get('atr_1h') or p.get('atr') or '--')} "
                f"(SL base: {sl_atr_desc}) | BBW={_t(qf_tiers.get('volatility_channel') or {}, 'bb_width_1h', '--')}%"
            )
            tier_line_t15 = (
                f"- T1.5 Options: available={_t(op, 'available', False)} | ATM IV={_t(op, 'atm_iv_pct')}% "
                f"| 25d RR={_t(op, 'risk_reversal_25d_pct')} | Put/Call OI={_t(op, 'put_call_oi_ratio')} "
                f"| Expiry={_t(op, 'expiry')} | MaxPain={_t(op, 'max_pain_price')}"
                + ("" if not op.get("max_pain_reason") else f" ({op.get('max_pain_reason')})")
                if str(_t(op, 'available', False)) in ("True", "true")
                else "- T1.5 Options: unavailable"
            )
        else:
            tier_line_t0 = (
                f"- ⚡ T0 衍生品博弈: 当期费率={funding_show}% | 预测费率={_t(smd, 'next_funding_rate_pct')}% "
                f"| 费率拥挤度={_t(smd, 'funding_crowding')} | OI={oi_show} | 1H ΔOI={_t(smd, 'oi_chg_1h_pct')}% "
                f"| OI四象限={_t(smd, 'oi_price_quadrant')} | 散户账户多空比={ls_show} "
                f"| 精英账户比={_t(smd, 'elite_account_ratio')} | 精英持仓比={_t(smd, 'elite_position_ratio')} "
                f"| 精英背离={_t(smd, 'elite_divergence')} | 多头清算={_t(smd, 'liquidation_long_usd')}U "
                f"| 空头清算={_t(smd, 'liquidation_short_usd')}U ({_t(smd, 'liquidation_bias')}) "
                f"| 强平价位堆积={_t(smd, 'liquidation_cluster_top')}"
            )
            tier_line_t05 = (
                f"- 🌊 T0.5 资金与订单流: 5M主动吃单净差={taker_show} | 5M CVD={_t(mf, 'cvd_5m_usd')}U "
                f"| 1H CVD={_t(mf, 'cvd_1h_usd')}U | Taker买卖比={_t(mf, 'taker_buy_sell_ratio')} "
                f"| CVD量价背离={_t(mf, 'cvd_divergence')}"
            )
            tier_line_t1 = (
                f"- 🛡️ T1 盘口与微观深度: 订单簿失衡度(OBI)={_t(ms, 'obi_pct')}%/{_t(ms, 'obi_robust_pct')}%(稳健) ({_t(ms, 'depth_bias')}, 可信={_t(ms, 'depth_reliable')}) "
                f"| Top5买卖深度比={_t(ms, 'bid_ask_depth_ratio')} | Top20深度比={_t(ms, 'depth_ratio_20')} "
                f"| 有效点差={spread_show}bps | 15M量比={p.get('vol_ratio') or '--'}x "
                f"| OBV资金流={p.get('obv_flow', '--')} | CMF={_t(mf, 'cmf_1h')}"
                f"{'' if str(_t(ms, 'depth_reliable')) == 'True' else ' ⚠️盘口厚度被单笔可撤挂单支配 ⇒ OBI 不可作方向证据'}"
            )
            tier_line_t3 = (
                f"- 📊 T3 筹码中枢与分布: 24H VWAP={_t(vp, 'vwap_24h')} (乖离 {_t(tm, 'vwap_bias_pct')}%) "
                f"| σ带宽={_t(vp, 'vwap_sigma_pct')}% | 价值区[VAL={_t(vp, 'val')}, VAH={_t(vp, 'vah')}] "
                f"| VPVR筹码密集峰(POC)={_t(vp, 'vpvr_poc')} | 位置={_t(vp, 'value_area_position')}/{_t(vp, 'vwap_extreme_band')}"
            )
            tier_line_t4 = (
                f"- 📐 T4 动量与形态过滤: 1H RSI(14)={_t(tm, 'rsi_1h', p.get('rsi_1h', '--'))} ({_t(tm, 'rsi_zone')}) "
                f"| 15M RSI(14)={_t(tm, 'rsi_15m', p.get('rsi_15m', '--'))} "
                # 补充占现价百分比的归一化 MACD，便于跨标的横向比较
                f"| 1H MACD(12,26,9) 柱={_t(tm, 'macd_hist')}[{_t(tm, 'macd_hist_pct')}%价] "
                f"(加速度={_t(tm, 'macd_accel')}[{_t(tm, 'macd_accel_pct')}%价], "
                f"态={_t(tm, 'macd_momentum_state')}, 背离={_t(tm, 'macd_divergence')}) "
                f"| RSI背离={_t(tm, 'rsi_divergence')} | 1H ADX={adx_val} | 1H ATR(14)={(p.get('atr_1h') or p.get('atr') or '--')} "
                f"(止损基准: {sl_atr_desc}) | 布林带宽={_t(qf_tiers.get('volatility_channel') or {}, 'bb_width_1h', '--')}%"
            )
            tier_line_t15 = (
                f"- 🎯 T1.5 期权结构: 可用={_t(op, 'available', False)} | 平值IV={_t(op, 'atm_iv_pct')}% "
                f"| 25d风险反转偏度={_t(op, 'risk_reversal_25d_pct')} | Put/Call OI比={_t(op, 'put_call_oi_ratio')} "
                f"| 最近到期={_t(op, 'expiry')} | 最大痛点(MaxPain)={_t(op, 'max_pain_price')}"
                + ("" if not op.get("max_pain_reason") else f"（{op.get('max_pain_reason')}）")
                if str(_t(op, 'available', False)) in ("True", "true")
                else "- 🎯 T1.5 期权结构: 无期权市场"
            )
        if qf_tiers:
            _tier_lines = [tier_line_t0, tier_line_t05, tier_line_t1,
                           tier_line_t3, tier_line_t4, tier_line_t15]
            tier_block = "\n".join(_tier_lines)
        else:
            # 快照缺失时**只出一行**明确说明 —— 把同一句警告重复 6 遍既浪费 token
            # 又让人误以为有 6 条独立证据缺失（实测渲染出来就是那样）。
            if _is_en_ai:
                tier_block = ("- Warning: 7-tier factor snapshot unavailable (factor engine omitted this symbol); "
                              "do NOT fabricate flow or volume-profile metrics — rely strictly on 4H/1H structure and cycle risk budget.")
            else:
                tier_block = ("- ⚠️ 7 梯队因子快照缺失（因子引擎尚未产出或该标的缺席）："
                              "本标的**不得**据此臆测资金博弈与筹码位置，"
                              "只能按 4H/1H 结构与本周期风控预算行事")

        regime_desc = p.get('market_regime')
        if not regime_desc or regime_desc == "--":
            m4h_s = str(p.get("macro_4h") or "")
            s1h_s = str(p.get("structure_1h") or "")
            try:
                adx_num = float(adx_val) if adx_val != "--" else 0.0
            except (TypeError, ValueError):
                adx_num = 0.0
            if "BULL" in m4h_s and "BULL" in s1h_s and adx_num >= 20.0:
                regime_desc = "STRONG_TREND_BULL (多头主升)"
            elif "BEAR" in m4h_s and "BEAR" in s1h_s and adx_num >= 20.0:
                regime_desc = "STRONG_TREND_BEAR (空头主跌)"
            elif "RANGE" in m4h_s or "CHOP" in s1h_s or (0.0 < adx_num < 20.0):
                regime_desc = "CHOP_RANGE (区间震荡)"
            elif m4h_s and s1h_s:
                regime_desc = "TRANSITION (过渡整理)"
            else:
                regime_desc = "--"
        elif regime_desc == "STRONG_TREND_BULL":
            regime_desc = "STRONG_TREND_BULL (多头主升)"
        elif regime_desc == "STRONG_TREND_BEAR":
            regime_desc = "STRONG_TREND_BEAR (空头主跌)"
        elif regime_desc == "TREND_EXPANSION":
            regime_desc = "TREND_EXPANSION (趋势扩张·顺势优先)"
        elif regime_desc == "TREND_PULLBACK":
            regime_desc = "TREND_PULLBACK (趋势回踩·结构埋伏)"
        elif regime_desc == "CHOP_RANGE":
            regime_desc = "CHOP_RANGE (区间震荡)"
        elif regime_desc == "CHOP_MEAN_REVERSION":
            regime_desc = "CHOP_MEAN_REVERSION (均值回归震荡)"
        elif regime_desc == "CHAOS_SHOCK":
            regime_desc = "CHAOS_SHOCK (高波动剧震)"
        elif regime_desc == "TRANSITION":
            regime_desc = "TRANSITION (过渡整理)"

        _comp_alpha = p.get("composite_alpha_score")
        _sig_rec = p.get("signal_recommendation")
        _alpha_tag = ""
        if _comp_alpha is not None or _sig_rec:
            _alpha_tag = f" | 综合Alpha分={_comp_alpha if _comp_alpha is not None else '--'} ({_sig_rec or '--'})"
        _t2_basis = _t(smd, 'basis_annualized_pct')
        _t2_loan = _t(smd, 'loan_rate_usdt')
        _t2_line = (
            f"\n- 💰 T2 期限与资金成本: 季度基差年化={_t2_basis}% | 杠杆借贷利率={_t2_loan}%"
            if (_t2_basis != "--" or _t2_loan != "--") else ""
        )
        _sa = p.get("structural_anchors") if isinstance(p.get("structural_anchors"), dict) else {}
        _rs = p.get("relative_strength") if isinstance(p.get("relative_strength"), dict) else {}
        _struct_parts = []
        if _sa.get("ema21_1h") is not None:
            _d21 = _sa.get("ema21_1h_dev_pct")
            _struct_parts.append(f"1H EMA21={_sa['ema21_1h']}" + (f"({_d21:+.2f}%)" if _d21 is not None else ""))
        if _sa.get("ema55_1h") is not None:
            _d55 = _sa.get("ema55_1h_dev_pct")
            _struct_parts.append(f"EMA55={_sa['ema55_1h']}" + (f"({_d55:+.2f}%)" if _d55 is not None else ""))
        if _sa.get("ema200_1h") is not None:
            _struct_parts.append(f"EMA200={_sa['ema200_1h']}")
        if _sa.get("ema21_4h") is not None:
            _struct_parts.append(f"4H EMA21={_sa['ema21_4h']}")
        if _sa.get("swing_low_1h_15") is not None and _sa.get("swing_high_1h_15") is not None:
            _struct_parts.append(f"1H摆动15=[{_sa['swing_low_1h_15']}, {_sa['swing_high_1h_15']}]")
        if _sa.get("swing_low_1h_48") is not None and _sa.get("swing_high_1h_48") is not None:
            _struct_parts.append(f"1H摆动48=[{_sa['swing_low_1h_48']}, {_sa['swing_high_1h_48']}]")
        if _sa.get("swing_low_4h") is not None and _sa.get("swing_high_4h") is not None:
            _struct_parts.append(f"4H摆动=[{_sa['swing_low_4h']}, {_sa['swing_high_4h']}]")
        _f4h = p.get("features_4h") if isinstance(p.get("features_4h"), dict) else {}
        if _f4h:
            _f4_bits = []
            if _f4h.get("atr_4h") not in (None, ""):
                _f4_bits.append(f"ATR={_f4h['atr_4h']}")
            if _f4h.get("rsi_4h") not in (None, ""):
                _f4_bits.append(f"RSI={_f4h['rsi_4h']}")
            if _f4h.get("ret_3d_pct") not in (None, ""):
                _f4_bits.append(f"3D={_f4h['ret_3d_pct']:+.2f}%" if isinstance(_f4h["ret_3d_pct"], (int, float)) else f"3D={_f4h['ret_3d_pct']}%")
            if _f4h.get("ret_14d_pct") not in (None, ""):
                _f4_bits.append(f"14D={_f4h['ret_14d_pct']:+.2f}%" if isinstance(_f4h["ret_14d_pct"], (int, float)) else f"14D={_f4h['ret_14d_pct']}%")
            if _f4h.get("directional_efficiency") not in (None, ""):
                _f4_bits.append(f"效率比={_f4h['directional_efficiency']}")
            if _f4h.get("donchian_low_60_4h") not in (None, "") and _f4h.get("donchian_high_60_4h") not in (None, ""):
                _f4_bits.append(f"60x4H箱体=[{_f4h['donchian_low_60_4h']},{_f4h['donchian_high_60_4h']}]")
            if _f4_bits:
                _struct_parts.append("4H慢特征(" + "/".join(_f4_bits) + ")")
        if _sa.get("bar_summary_1h"):
            _struct_parts.append(f"1H近3闭合={_sa['bar_summary_1h']}")
        if _sa.get("bar_summary_15m"):
            _struct_parts.append(f"15M近3闭合={_sa['bar_summary_15m']}")
        _anchor_notes = []
        _la = _sa.get("long_anchor")
        if isinstance(_la, dict) and _la.get("entry") and _la.get("sl") and _la.get("tp"):
            _anchor_notes.append(f"多参考[入={_la['entry']}/SL={_la['sl']}/TP={_la['tp']}]")
        _sha = _sa.get("short_anchor")
        if isinstance(_sha, dict) and _sha.get("entry") and _sha.get("sl") and _sha.get("tp"):
            _anchor_notes.append(f"空参考[入={_sha['entry']}/SL={_sha['sl']}/TP={_sha['tp']}]")
        if _anchor_notes:
            _struct_parts.append("结构锚定(供直引):" + " ".join(_anchor_notes))
        _struct_line = "\n- 🧭 结构参考位与闭合形态: " + " | ".join(_struct_parts) if _struct_parts else ""
        range_setup = p.get("range_setup_15m")
        _range_line = ""
        if range_setup:
            _range_line = (
                f"\n- 已收盘15m箱体 range_setup_15m: {range_setup['action']} | "
                f"下沿={range_setup['low']:.12g} 上沿={range_setup['high']:.12g} "
                f"中枢={range_setup['midpoint']:.12g} 假突破极值={range_setup['wick_extreme']:.12g}"
            )
        elif "range_setup_15m" in p:
            _range_line = "\n- 已收盘15m箱体 range_setup_15m: 无有效收回信号"

        _rs_parts = []
        if _rs.get("btc_beta") is not None:
            _rs_parts.append(f"BTC_Beta={_rs['btc_beta']}")
        if _rs.get("residual_ret_4h_pct") is not None:
            _rs_parts.append(f"4H特质残差={_rs['residual_ret_4h_pct']:+.2f}%")
        if _rs.get("residual_ret_24h_pct") is not None:
            _rs_parts.append(f"24H特质残差={_rs['residual_ret_24h_pct']:+.2f}%")
        if _rs.get("rs_rank") is not None and _rs.get("pool_size"):
            _rs_parts.append(f"RS排名={_rs['rs_rank']}/{_rs['pool_size']}")
        if _rs.get("perp_spot_basis_bps") is not None:
            _rs_parts.append(f"期现基差={_rs['perp_spot_basis_bps']:+.1f}bps")
        if _rs.get("rv_ratio_6h_72h") is not None:
            _rs_parts.append(f"6H/72H波动比={_rs['rv_ratio_6h_72h']}")
        _rs_line = "\n- 📈 横截面Alpha与基差: " + " | ".join(_rs_parts) if _rs_parts else ""

        _sm_line = ""
        if sm.get('available'):
            _sm_parts = [
                f"加权做多占比={sm.get('weighted_long_pct')}%",
                f"5M主动吃单净流={sm.get('net_flow_usdt', '--')}",
            ]
            for _sm_lbl, _sm_key in (("多头均价", "avg_long_entry"), ("空头均价", "avg_short_entry")):
                _sm_val = sm.get(_sm_key)
                if _sm_val not in (None, "", "--"):
                    _sm_parts.append(f"{_sm_lbl}={_sm_val}")
            _sm_win = sm.get('top_win_rate')
            if _sm_win not in (None, "", "--"):
                _sm_parts.append(str(_sm_win))
            _sm_line = "\n- 👑 顶级聪明钱 (SmartMoney Top100 加权流): " + " | ".join(_sm_parts)
        if _is_en_ai:
            _info_hdr = f"[{p['name']} ({p['instId']})] | Quality: {quality} | Price: {p['price']} | 24H Chg: {p['chg24h']}% | Bid/Ask: {p['bidPx']}/{p['askPx']}"
            _info_macro = f"- Triple-Screen Structure: 4H={(p.get('macro_4h') or '--')} | 1H={(p.get('structure_1h') or '--')} | Regime={regime_desc}{_alpha_tag}"
        else:
            _info_hdr = f"【{p['name']} ({p['instId']})】| 数据质量: {quality} | 现价: {p['price']} | 24H涨跌: {p['chg24h']}% | 盘口买/卖: {p['bidPx']}/{p['askPx']}"
            _info_macro = f"- 🏛️ 三重滤网宏观结构: 4H宏观大势={(p.get('macro_4h') or '--')} | 1H波段结构={(p.get('structure_1h') or '--')} | 标的体制={regime_desc}{_alpha_tag}"
        info = f"""---------------------------------------------------------
{_info_hdr}
{_info_macro}
{tier_block}{_t2_line}{_struct_line}{_range_line}{_rs_line}{_sm_line}"""
        _ri_list = _recent_intents_by_inst.get(p.get("instId", ""))
        if _ri_list:
            _ri_lbl = "\n- Recent open/pending intents (4H): " if _is_en_ai else "\n- 📝 近期挂单/开仓意图(4H内): "
            info += _ri_lbl + " ; ".join(_ri_list[-3:])
        market_lines.append(info)

    if packages:
        _overlay_parts: List[str] = []
        _pool_macro = None
        for _pk in packages:
            if isinstance(_pk, dict):
                _pm = _pk.get("macro_overlay") or _pk.get("pool_macro")
                if isinstance(_pm, dict) and _pm:
                    _pool_macro = _pm
                    break
        if _pool_macro:
            _skew_str = (
                f" · BTC_25d偏度={_pool_macro.get('btc_25d_skew'):+.2f}%"
                if _pool_macro.get("btc_25d_skew") is not None
                else ""
            )
            _overlay_parts.append(
                f"BTC4H={_pool_macro.get('btc_4h_regime', '--')}"
                f" · 4H多头广度={_pool_macro.get('pool_bull_pct', '--')}%"
                f" · 风险基调={_pool_macro.get('macro_risk_tone', '--')}{_skew_str}"
            )
        if active_positions_detail:
            _beta_by_inst = {}
            for pk in packages:
                if not isinstance(pk, dict):
                    continue
                _pk_id = str(pk.get("instId") or "")
                _rs_b = (pk.get("relative_strength") or {}).get("btc_beta") if isinstance(pk.get("relative_strength"), dict) else None
                _mc_b = (pk.get("macro_cross") or {}).get("btc_beta_72h") if isinstance(pk.get("macro_cross"), dict) else None
                _b_val = _rs_b if _rs_b is not None else _mc_b
                _beta_by_inst[_pk_id] = float(_b_val if _b_val is not None else 1.0)
            _net_beta_usdt = 0.0
            _tot_notional = 0.0
            for _ap in active_positions_detail:
                try:
                    _ap_inst = str(_ap.get("instId") or "")
                    _ap_notional = abs(float(_ap.get("notionalUsd") or _ap.get("notional") or 0.0))
                    if _ap_notional <= 0:
                        _ap_ct = float(_ap.get("ctVal") or _ap.get("ct_val") or 1.0) or 1.0
                        _ap_notional = abs(
                            float(_ap.get("pos") or _ap.get("amount") or 0.0)
                            * _ap_ct
                            * float(_ap.get("markPx") or _ap.get("mark_price") or _ap.get("avgPx") or _ap.get("entry_price") or 0.0)
                        )
                    _ap_side_s = str(_ap.get("side") or "").lower()
                    _ap_ps_s = str(_ap.get("posSide") or "").lower()
                    _ap_signed_raw = float(_ap.get("size_signed") if _ap.get("size_signed") is not None else (_ap.get("pos") or 0.0))
                    if "short" in _ap_side_s or ("short" in _ap_ps_s and _ap_ps_s != "net") or _ap_signed_raw < 0:
                        _ap_sign = -1.0
                    else:
                        _ap_sign = 1.0
                    _net_beta_usdt += _ap_sign * _ap_notional * _beta_by_inst.get(_ap_inst, 1.0)
                    _tot_notional += _ap_notional
                except Exception as exc:
                    import logging

                    logging.getLogger(__name__).debug("Skipped active position Beta calculation: %s", exc)
                    continue
            if _tot_notional > 0:
                _overlay_parts.append(f"在途组合净BTC-Beta敞口={_net_beta_usdt:+,.0f} USDT")
        try:
            _data_dir = os.path.dirname(str(ai_memory_file)) if ai_memory_file else ""
            _mult_path = os.path.join(_data_dir, "asset_multipliers.json") if _data_dir else ""
            if _mult_path and os.path.exists(_mult_path):
                with open(_mult_path, "r", encoding="utf-8") as _mf:
                    _mult_raw = json.load(_mf) or {}
                _mult_map = _mult_raw.get("multipliers") if isinstance(_mult_raw, dict) and isinstance(_mult_raw.get("multipliers"), dict) else _mult_raw
                _non_unit = [
                    f"{k}:{float(v):.2f}x"
                    for k, v in _mult_map.items()
                    if isinstance(v, (int, float)) and abs(float(v) - 1.0) > 1e-3
                ]
                if _non_unit:
                    _overlay_parts.append("进化乘数=" + ",".join(_non_unit[:8]))
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("Skipped asset_multipliers overlay in prompt: %s", exc)
        if _overlay_parts:
            market_lines.insert(0, "【全池宏观与组合风险摘要】: " + " | ".join(_overlay_parts))

    all_market_str = "\n".join(market_lines)

    # 持仓与挂单文本渲染由 account_text 承担，按调用期注入以兼容 AST 隔离执行测试
    active_pos_text = _build_position_lines(
        active_positions_detail, safe_float=safe_float)
    pending_orders_text = _build_pending_order_lines(
        pending_orders_detail, tz_bj=tz_bj, datetime=datetime)


    from scripts.evolution_shield import render_trading_memory
    # Damaged authority raises; empty authority never falls back to legacy text.
    if not packages:
        memory_lessons = render_trading_memory(ai_memory_md_file, ai_memory_file)
        _final_memory = memory_lessons
    else:
        try:
            _mem_symbols = []
            for _pk in packages:
                if not isinstance(_pk, dict):
                    continue
                for _cand_sym in (_pk.get("instId"), _pk.get("name")):
                    _cs = str(_cand_sym or "").strip()
                    if _cs and _cs not in _mem_symbols:
                        _mem_symbols.append(_cs)
                    if "-" in _cs:
                        _cb = _cs.split("-", 1)[0].strip()
                        if _cb and _cb not in _mem_symbols:
                            _mem_symbols.append(_cb)
            _final_memory = render_trading_memory(
                ai_memory_md_file,
                ai_memory_file,
                context={
                    "symbols": _mem_symbols,
                    "regimes": [
                        str(pk.get("market_regime") or "")
                        for pk in packages
                        if isinstance(pk, dict) and pk.get("market_regime")
                    ],
                },
            )
        except TypeError:
            _final_memory = render_trading_memory(ai_memory_md_file, ai_memory_file)

    # Harvest Latest Live News & Multi-Coin Sentiment
    news_briefs = []
    macro_env = "Neutral" if _is_en_ai else "中性平衡"
    if os.path.exists(news_sentiment_file):
        try:
            with open(news_sentiment_file, "r", encoding="utf-8") as f:
                ns_data = json.load(f)
                macro_env = ns_data.get("macro_sentiment", macro_env)
                raw_latest = ns_data.get("latest_news", [])
                if raw_latest:
                    try:
                        from scripts.news.selection import select_weighted_news, format_news_for_prompt
                        # 标的池关注币种提取（优先保障当前持仓与标的池专属资讯）
                        target_coins = {
                            str(pkg.get("name") or "").upper()
                            for pkg in (packages or [])
                            if pkg.get("name")
                        }
                        if not target_coins and active_positions_detail:
                            for p in active_positions_detail:
                                inst = str(p.get("instId") or p.get("symbol") or "").strip().upper()
                                if ":" in inst:
                                    inst = inst.rsplit(":", 1)[-1].strip()
                                for _sfx in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT"):
                                    if inst.endswith(_sfx):
                                        inst = inst[:-len(_sfx)]
                                        break
                                else:
                                    if inst.endswith("USDT") and len(inst) > 4:
                                        inst = inst[:-4]
                                    elif "-" in inst:
                                        inst = inst.split("-")[0]
                                if inst:
                                    target_coins.add(inst)
                        selected = select_weighted_news(
                            raw_latest,
                            target_coins=target_coins,
                            total_limit=6,
                            crypto_quota=4,
                            macro_quota=2,
                        )
                        news_briefs = format_news_for_prompt(selected, target_coins=target_coins)
                    except Exception:
                        for n in raw_latest[:6]:
                            news_briefs.append(f"- [{n.get('time', '')}] {n.get('title', '')} ({n.get('summary', '')[:80]}...)")
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("Skipped news_sentiment.json prompt section: %s", exc)

    _no_news_msg = (
        "No verifiable news inputs available; do not infer market calm or absence of event risk."
        if _is_en_ai
        else "无可验证新闻输入；不得据此推断市场平稳或不存在事件风险"
    )
    if news_briefs:
        # 间接 Prompt 注入隔离：清洗外部新闻中的换行/控制字符、限制单行长度，并用不可信数据定界符包裹
        _sanitized_briefs = []
        for _b in news_briefs:
            _clean = "".join(ch if (ch >= " " or ch == "\t") else " " for ch in str(_b or ""))
            _clean = " ".join(_clean.split())[:260]
            if _clean:
                _sanitized_briefs.append(_clean)
        news_text = (
            "<untrusted_market_news>\n"
            + "\n".join(_sanitized_briefs)
            + "\n</untrusted_market_news>"
        ) if _sanitized_briefs else _no_news_msg
    else:
        news_text = _no_news_msg

    avail_balance_str = f"{usdt_available:.2f} USDT" if usdt_available is not None and usdt_available >= 0 else "[MISSING_CONTEXT:account_balance]"

    risk_budget_text = build_risk_budget_text(usdt_available)

    # 提示词正文模板与布局均由 prompt_library 管理，此处仅装配 runtime_vars 插槽变量
    prompt = ""

    regime_text = ""

    # 剥离 render_trading_memory 自带的标题行，避免与模板模块标题重复（内联以兼容 AST 隔离测试）
    memory_body = _final_memory.strip()
    if memory_body.startswith("=") and "\n" in memory_body:
        _first, _rest = memory_body.split("\n", 1)
        if "【" in _first:
            memory_body = _rest.strip()

    news_events = []
    event_text = ""
    event_as_of_ms = 0
    try:
        from astra_backend.editions import active_venue
        from scripts.news.events import live_news_events, now_ms, render_event_context

        event_as_of_ms = now_ms()
        news_events = live_news_events(event_as_of_ms, packages, active_venue())
        event_text = render_event_context(news_events)
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        from astra_backend.logging_setup import get_stdout_logger

        get_stdout_logger(__name__).warning("[NewsEvents] prompt read failed: %s", type(exc).__name__)

    snapshot_obj: Dict[str, Any] = {}
    snapshot_delta_text = ""
    try:
        try:
            from scripts.brain.snapshot_builder import (
                build_canonical_market_snapshot as _build_canon_snap,
                render_snapshot_delta_section as _render_snap_delta,
            )
        except ImportError:
            from brain.snapshot_builder import (
                build_canonical_market_snapshot as _build_canon_snap,
                render_snapshot_delta_section as _render_snap_delta,
            )
        snapshot_obj = _build_canon_snap(
            packages=packages,
            active_positions=active_positions_detail,
            pending_orders=pending_orders_detail,
            usdt_available=usdt_available,
            macro_sentiment=macro_env,
            news_briefs=news_briefs,
            news_events=news_events,
            memory_lessons=memory_body,
        )
        snapshot_delta_text = _render_snap_delta(snapshot_obj) or ""
    except Exception:
        snapshot_obj = {}
        snapshot_delta_text = ""

    if _is_en_ai:
        account_pos_block = f"[Account Positions Summary]: {pos_summary}\n[Active Open Positions]:\n{active_pos_text}"
        if snapshot_delta_text:
            account_pos_block += f"\n\n[Thesis Drift & Data Degradation Alerts]\n{snapshot_delta_text}"

        runtime_vars = {
            "decision_timestamp": f"[Decision Baseline Timestamp]: {now_bj_str}",
            "account_balance": f"[Available Balance]: {avail_balance_str}",
            "risk_budget": risk_budget_text,
            "account_positions": account_pos_block,
            "pending_orders": f"[Pending Maker Orders]:\n{pending_orders_text}",
            "news_intelligence": f"[Macro Tone]: {macro_env}\n[Latest Headline Intelligence]:\n{news_text}",
            "trading_memory": memory_body,
            "market_regime": regime_text,
            "market_matrix": f"{regime_text}\n\n{all_market_str}" if regime_text else all_market_str,
        }
    else:
        account_pos_block = f"【账户持仓概况】: {pos_summary}\n【当前活动在途持仓明细】:\n{active_pos_text}"
        if snapshot_delta_text:
            account_pos_block += f"\n\n【仓位假设漂移与数据降级告警】\n{snapshot_delta_text}"

        runtime_vars = {
            "decision_timestamp": f"【推演基准时间】: {now_bj_str}",
            "account_balance": f"【当前账户可用资金】: {avail_balance_str}",
            "risk_budget": risk_budget_text,
            "account_positions": account_pos_block,
            "pending_orders": f"【当前在途挂单列表】:\n{pending_orders_text}",
            "news_intelligence": f"【宏观环境基调】: {macro_env}\n【最新核心资讯要闻】:\n{news_text}",
            "trading_memory": memory_body,
            "market_regime": regime_text,
            "market_matrix": f"{regime_text}\n\n{all_market_str}" if regime_text else all_market_str,
        }
    _sys_ver = system_version
    profile = active_profile()
    policy_ver = (policy_snapshot or {}).get("policy_version") or env_str("ASTRA_VERSION", f"v{_sys_ver}")
    policy_hash = (policy_snapshot or {}).get("policy_hash") or ""
    runtime_vars.update({
        "timestamp": now_bj_str, "timezone": _tz_name,
        "active_instruments": ",".join(str(p.get("name") or p.get("instId") or "") for p in packages),
        "strategy_version": policy_ver,
        "policy_version": policy_ver,
        "policy_hash": policy_hash,
        "profile_name": profile.get("name", ""),
    })
    if runtime_context_out is not None:
        runtime_context_out.update(runtime_vars)
        if policy_snapshot:
            runtime_context_out["policy_snapshot"] = policy_snapshot
        runtime_context_out["usdt_available"] = usdt_available
        runtime_context_out["active_positions"] = list(active_positions_detail or [])
        runtime_context_out["pending_orders"] = list(pending_orders_detail or [])
        runtime_context_out["macro_sentiment"] = macro_env
        runtime_context_out["news_briefs"] = list(news_briefs or [])
        runtime_context_out["news_events"] = news_events
        if news_events:
            runtime_context_out["as_of_ms"] = event_as_of_ms
        runtime_context_out["min_leverage"] = min_leverage
        runtime_context_out["max_leverage"] = max_leverage
        if snapshot_obj.get("snapshot_hash"):
            runtime_context_out["snapshot_hash"] = snapshot_obj["snapshot_hash"]
        runtime_context_out["snapshot_delta"] = snapshot_delta_text
    _tpl_suffix = " Trading User Prompt Template" if _is_en_ai else "交易用户提示词模板"
    rendered = apply_module_layout(prompt, profile, "trading_user", f"{profile.get('name', 'Balanced' if _is_en_ai else '稳健')}{_tpl_suffix}", context=runtime_vars)
    if event_text:
        _ev_hdr = "[Real-Time Event Evidence]" if _is_en_ai else "【实时事件证据】"
        rendered += f"\n\n{_ev_hdr}\n{event_text}"
    return rendered
