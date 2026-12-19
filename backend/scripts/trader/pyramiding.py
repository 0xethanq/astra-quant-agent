"""主脑开仓的顺势浮盈加仓闸门判定。

统一长空双方向的五条加仓门禁（底仓盈利/保本、加仓次数上限、合并保证金上限、
AI 置信度及 T4 MACD 加速度与 T0 OI 四象限动能校验），返回 `(allow_entry, is_scale_in)`，
全部配置常量由调用方按调用期入参注入。
"""


from astra_backend.logging_setup import get_stdout_logger

_out_log = get_stdout_logger(__name__)


def pyramiding_gate(*, is_long, f, pos_upl, pos_upl_ratio, pos_avg_px, curr_margin,
                    trailing_sl, scale_count, c_accel, oi_quadrant, ai_margin, actual_sz,
                    ct_val, ai_lever, ai_conf, min_scale_in_profit_ratio,
                    max_scale_in_count, min_scale_in_confidence, asset_margin_cap):
    """五条加仓门禁；返回 `(allow_entry, is_scale_in)`。

    依赖全部入参 —— 门面会被 `pin_baseline_risk_env()` 原地重载，
    子模块 import 期绑定风控常量会变成过期快照（`astra_backend/README.md` §5）。
    """
    # 调用方原本在分支入口置 `allow_entry = False` / `is_scale_in = False`；
    # 那段初始化随内联代码一起搬走，这里补回 —— 否则两条 else-if 链都没命中时
    # 会 `UnboundLocalError`（长/空两处 facade 仍各自保留同名初值，行为不变）。
    allow_entry = False
    is_scale_in = False
    cur_px = float((f or {}).get("price") or 0.0)
    if is_long:
        unlev_profit_ratio = (
            (cur_px - pos_avg_px) / pos_avg_px
            if (cur_px > 0 and pos_avg_px > 0)
            else 0.0
        )
        # Require BOTH unleveraged price move >= min_scale_in_profit_ratio AND trailing SL already at/above breakeven.
        is_profit_or_breakeven = (
            pos_upl > 0
            and unlev_profit_ratio >= min_scale_in_profit_ratio
            and trailing_sl > 0
            and pos_avg_px > 0
            and trailing_sl >= pos_avg_px
        )
        planned_margin = ai_margin if ai_margin > 0 else (actual_sz * ct_val * f["price"] / max(1.0, ai_lever))
        within_margin_cap = (curr_margin + planned_margin) <= asset_margin_cap

        # 5. 动能门禁：使用 T4 MACD 柱加速度与 T0 OI 四象限校验
        momentum_accel_ok = (c_accel >= -0.25 and oi_quadrant != "LONG_LIQUIDATION")

        if is_profit_or_breakeven and scale_count < max_scale_in_count and within_margin_cap and ai_conf >= min_scale_in_confidence and momentum_accel_ok:
            allow_entry = True
            is_scale_in = True
            _out_log.info(
                "[Pyramiding] %s 满足顺势浮盈加多条件: 底仓浮盈=%+.2fU (%+.1f%%), 已加仓%s次, MACD柱加速度=%+.2f, OI四象限=%s, 计划加仓保证金 %.2fU",
                f["name"], pos_upl, pos_upl_ratio * 100, scale_count, c_accel, oi_quadrant or "--", planned_margin,
            )
        else:
            if not is_profit_or_breakeven:
                _out_log.info("[Pyramiding 拦截] %s 底仓未达浮盈保本门禁 (浮盈=%+.2fU ROI=%+.1f%%), 严禁逆势加仓", f["name"], pos_upl, pos_upl_ratio * 100)
            elif scale_count >= max_scale_in_count:
                _out_log.info("[Pyramiding 拦截] %s 已达最大加仓次数 (%s/%s)", f["name"], scale_count, max_scale_in_count)
            elif not within_margin_cap:
                _out_log.info("[Pyramiding 拦截] %s 加仓后总保证金将超限 (%.1f > %sU)", f["name"], curr_margin + planned_margin, asset_margin_cap)
            elif ai_conf < min_scale_in_confidence:
                _out_log.info("[Pyramiding 拦截] %s AI加仓置信度不足 (%.0f%% < %s%%)", f["name"], ai_conf, min_scale_in_confidence)
            elif not momentum_accel_ok:
                _out_log.info("[Pyramiding 拦截] %s 动能衰竭或持仓量已在反向瓦解 (MACD加速度=%+.2f, OI四象限=%s)，禁止追多加仓", f["name"], c_accel, oi_quadrant or "--")

    else:
        unlev_profit_ratio = (
            (pos_avg_px - cur_px) / pos_avg_px
            if (cur_px > 0 and pos_avg_px > 0)
            else 0.0
        )
        is_profit_or_breakeven = (
            pos_upl > 0
            and unlev_profit_ratio >= min_scale_in_profit_ratio
            and trailing_sl > 0
            and pos_avg_px > 0
            and trailing_sl <= pos_avg_px
        )
        planned_margin = ai_margin if ai_margin > 0 else (actual_sz * ct_val * f["price"] / max(1.0, ai_lever))
        within_margin_cap = (curr_margin + planned_margin) <= asset_margin_cap

        # c_accel（MACD 柱加速度）与 oi_quadrant（OI 四象限）由调用方给出
        momentum_accel_ok = (c_accel <= 0.25 and oi_quadrant != "SHORT_COVERING")

        if is_profit_or_breakeven and scale_count < max_scale_in_count and within_margin_cap and ai_conf >= min_scale_in_confidence and momentum_accel_ok:
            allow_entry = True
            is_scale_in = True
            _out_log.info(
                "[Pyramiding] %s 满足顺势浮盈加空条件: 底仓浮盈=%+.2fU (%+.1f%%), 已加仓%s次, MACD柱加速度=%+.2f, OI四象限=%s, 计划加仓保证金 %.2fU",
                f["name"], pos_upl, pos_upl_ratio * 100, scale_count, c_accel, oi_quadrant or "--", planned_margin,
            )
        else:
            if not is_profit_or_breakeven:
                _out_log.info("[Pyramiding 拦截] %s 底仓未达浮盈保本门禁 (浮盈=%+.2fU ROI=%+.1f%%), 严禁逆势加仓", f["name"], pos_upl, pos_upl_ratio * 100)
            elif scale_count >= max_scale_in_count:
                _out_log.info("[Pyramiding 拦截] %s 已达最大加仓次数 (%s/%s)", f["name"], scale_count, max_scale_in_count)
            elif not within_margin_cap:
                _out_log.info("[Pyramiding 拦截] %s 加仓后总保证金将超限 (%.1f > %sU)", f["name"], curr_margin + planned_margin, asset_margin_cap)
            elif ai_conf < min_scale_in_confidence:
                _out_log.info("[Pyramiding 拦截] %s AI加仓置信度不足 (%.0f%% < %s%%)", f["name"], ai_conf, min_scale_in_confidence)
            elif not momentum_accel_ok:
                _out_log.info("[Pyramiding 拦截] %s 动能失速企稳或空头已在拥挤 (MACD加速度=%+.2f, OI四象限=%s)，禁止追空加仓", f["name"], c_accel, oi_quadrant or "--")
    return allow_entry, is_scale_in
