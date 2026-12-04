"""将交易所原始持仓规范化为仪表盘持仓行并原地追加至 positions（按调用方注入 load_instruments）。"""
from __future__ import annotations

__all__ = ["collect_position_rows"]


def _active_edition():
    try:
        from astra_backend.editions import get_edition

        return get_edition()
    except Exception:
        return None


def _base_symbol_name(inst_id: str, edition) -> str:
    raw = str(inst_id or "")
    if edition is None or edition.venue == "okx":
        return raw.replace("-USDT-SWAP", "")
    if edition.symbol_suffix and raw.endswith(edition.symbol_suffix):
        return raw[: -len(edition.symbol_suffix)]
    return raw.replace("-USDT-SWAP", "").replace("_USDT", "")


def collect_position_rows(pos_data, positions, trackers, *, load_instruments):
    """把交易所持仓原始行规范化后 append 进 `positions`。

    返回 `(long_count, short_count, total_pos_upl)` 三行累加量的**本段增量**，
    由调用方加到自己的计数器上。

    `pos_data` 不是 list 时返回 `(0, 0, 0.0)`，与原文的
    `if isinstance(pos_data, list):` 守卫等价。
    """
    long_count = 0
    short_count = 0
    total_pos_upl = 0.0
    edition = _active_edition()
    venue_key = edition.venue if edition is not None else "okx"

    if isinstance(pos_data, list):
        for p in pos_data:
            pos_val = float(p.get("pos", 0.0) or 0.0)
            if pos_val == 0.0:
                continue

            # **净持仓模式**（OKX `posSide="net"`、字段缺失）
            # 原样透传会连坏两处：
            #   ① 多空计数**两边都不涨**（`"long" in "net"` 为假）⇒ 面板多空数偏小；
            #   ② 下游按"含 long 才算多"判断 ⇒ **净多头被当成空头** ——
            #      提示词的 `方向:` 与极值/回撤分支（`account_text`）、
            #      `factors.py` 的策略标签（净多头被贴"逢高做空"）。
            # 展示用 side 一律由**带符号持仓量**归一（此处 `pos_val` 已非 0）；
            # 交易所原值不必回传：腿匹配集合里本来就含 `"net"`。
            _raw_pos_side = str(p.get("posSide") or p.get("side") or "").lower()
            if "long" in _raw_pos_side:
                pos_side = "long"
            elif "short" in _raw_pos_side:
                pos_side = "short"
            else:
                pos_side = "long" if pos_val > 0 else "short"
            if "long" in pos_side:
                long_count += 1
            elif "short" in pos_side:
                short_count += 1

            upl = float(p.get("upl", 0.0) or 0.0)
            total_pos_upl += upl

            pos_key = f"{p.get('instId')}_{p.get('posSide', 'net')}"
            t_info = trackers.get(pos_key, {})
            trailing_sl = t_info.get("trailingStopPx", "--")
            stage_desc = t_info.get("stage_desc", "持有监控中")
            strategy_tag = t_info.get("strategy_tag") or ("🌊 低吸" if "long" in pos_side else "⚡ 高空")

            avg_px = float(p.get("avgPx", 0) or 0)
            mark_px = float(p.get("markPx", 0) or 0)
            pos_sz = float(p.get("pos", 0) or 0)

            ct_val = 1.0
            inst_id_val = p.get("instId", "")
            for target_item in load_instruments():
                if target_item["instId"] == inst_id_val:
                    ct_val = target_item.get("ctVal", 1.0)
                    break

            okx_notional = float(p.get("notionalUsd", 0) or 0)
            okx_imr = float(p.get("imr", 0) or 0)

            notional_usdt = round(okx_notional if okx_notional > 0 else (pos_sz * ct_val * (mark_px if mark_px > 0 else avg_px)), 2)
            raw_upl_ratio = float(p.get("uplRatio", 0.0) or 0.0)
            real_roi_pct = round(raw_upl_ratio * 100, 2)
            price_chg = round(((mark_px - avg_px) / avg_px * 100) if avg_px > 0 else 0, 2)

            # ⚠️ 重构中发现并修复的既有缺陷（原实现：`float(p.get("lever", "3") or 3.0)`）。
            #
            # `or 3.0` 挡的是 **falsy**，而 OKX 的 `lever` 是**字符串**：
            # `float("0" or 3.0)` == `float("0")` == `0.0` —— 字符串 "0" 是 truthy，
            # 兜底根本不生效。于是下面 `notional_usdt / lever_val` 抛
            # `ZeroDivisionError`，整个 `update_cache_cycle()` 崩掉、仪表盘整页变空。
            #
            # 空串 `""`、缺失键、`None` 都已被原兜底覆盖，**唯独 "0" / 0 漏网** ——
            # 这正是修复要补的那一种。修复后非正值一律回退 3.0（与 `or 3.0` 的
            # 原始意图一致：拿不到有效杠杆就用默认 3 倍）。
            _lever_raw = p.get("lever", "3")
            try:
                lever_val = float(_lever_raw)
            except (TypeError, ValueError):
                lever_val = 3.0
            if lever_val <= 0:
                lever_val = 3.0
            margin_usdt_val = round(okx_imr if okx_imr > 0 else (notional_usdt / lever_val), 2)

            try:
                from scripts.okx_runtime import current_environment
                _okx_env = current_environment()
                _acc_mode = "DEMO" if _okx_env.simulated else "LIVE"
                _env_mode = _okx_env.mode.lower()
            except Exception:
                _acc_mode = "DEMO"
                _env_mode = "demo"

            positions.append({
                "venue": venue_key,
                "exchange": venue_key,
                "instId": p.get("instId"),
                "name": _base_symbol_name(p.get("instId", ""), edition),
                "posSide": pos_side,
                "side": pos_side,
                "pos": p.get("pos"),
                "pos_sz": pos_sz,
                "notional_usdt": notional_usdt,
                "margin_usdt": margin_usdt_val,
                "marginSource": "exchange_imr" if okx_imr > 0 else "notional_div_leverage",
                "imr": okx_imr or None,
                "lever": p.get("lever", "3"),
                "account_mode": _acc_mode,
                "environment": _env_mode,
                "avgPx": avg_px,
                "markPx": mark_px,
                "upl": upl,
                "uplRatio": real_roi_pct,
                "roi_pct": real_roi_pct,
                "price_change_pct": price_chg,
                "liqPx": p.get("liqPx", "--"),
                "bePx": p.get("bePx", "--"),
                "trailingSl": trailing_sl,
                "stageDesc": stage_desc,
                "strategyTag": strategy_tag,
                "tp1Hit": t_info.get("tp1_hit", False),
                "tp2Hit": t_info.get("tp2_hit", False)
            })

    return long_count, short_count, total_pos_upl
