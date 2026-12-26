"""Live market context for decision previews."""
from __future__ import annotations

import logging
from typing import Any, Dict, List
from astra_backend.agent.tools_read import _read_data_json

_logger = logging.getLogger(__name__)


def _build_live_snapshot_market_context() -> tuple[str, Dict[str, Any]]:
    """从真实缓存构建市场上下文（与 routers/strategy/council.py 同口径，缺什么标什么，绝不臆造）。"""
    meta: Dict[str, Any] = {"source": "live", "missing": []}
    lines = ["======================= 【推演基准与资金持仓（真实快照）】 ======================="]

    factor_snap = _read_data_json("factor_library_snapshot.json", {})
    snap_ts = ""
    instruments: List[Dict[str, Any]] = []
    if isinstance(factor_snap, dict):
        snap_ts = str(factor_snap.get("time_str") or factor_snap.get("timestamp") or "")
        instruments = [i for i in (factor_snap.get("instruments") or []) if isinstance(i, dict)]
    lines.append(f"【推演基准时间】: {snap_ts or '—（因子快照不可用）'}")

    account = positions = pending = None
    try:
        import astra_backend.dashboard_cache as dash_cache
        cache = getattr(dash_cache, "CACHE_DATA", None)
        if isinstance(cache, dict):
            account = cache.get("account") if isinstance(cache.get("account"), dict) else None
            positions = cache.get("positions") if isinstance(cache.get("positions"), list) else None
            pending = cache.get("pending_orders") if isinstance(cache.get("pending_orders"), list) else None
        else:
            meta["missing"].append("dashboard 缓存不可用")
    except Exception as exc:
        meta["missing"].append(f"dashboard 缓存读取失败: {str(exc)[:80]}")

    if account:
        meta["available_usdt"] = account.get("avail_eq")
        lines.append(
            f"【当前账户可用资金】: {account.get('avail_eq', '—')} USDT"
            f"（总权益 {account.get('total_eq', '—')} USDT）"
        )
    else:
        meta["missing"].append("账户快照")
        lines.append("【当前账户可用资金】: —（账户快照不可用）")

    if positions is None:
        meta["missing"].append("持仓快照")
        lines.append("【当前活动在途持仓明细】: —（持仓快照不可用）")
    else:
        lines.append(f"【当前活动在途持仓明细】(共 {len(positions)} 笔):")
        for pos in positions[:8]:
            if isinstance(pos, dict):
                lines.append(
                    f"- 标的: {pos.get('instId', '—')} | 方向: {pos.get('posSide') or '—'}"
                    f" | 持仓量: {pos.get('pos', '—')} | 未结浮盈: {pos.get('upl', '—')}"
                )
        if not positions:
            lines.append("- （当前无持仓）")

    if pending is None:
        meta["missing"].append("挂单快照")
        lines.append("【当前在途挂单列表】: —（挂单快照不可用）")
    else:
        lines.append(f"【当前在途挂单列表】(共 {len(pending)} 笔):")
        for od in pending[:8]:
            if isinstance(od, dict):
                lines.append(
                    f"- [挂单ID: {od.get('ordId') or od.get('id') or '—'}] {od.get('instId', '—')}"
                    f" | 价格: {od.get('px', '—')} | 数量: {od.get('sz', '—')}"
                )
        if not pending:
            lines.append("- （当前无挂单）")

    lines.append("")
    lines.append(f"======================= 【市场全要素动力学与微结构实时快照 ({len(instruments)} 大主力标的)】 =======================")
    if not instruments:
        meta["missing"].append("因子快照")
        lines.append("- —（因子快照不可用，禁止臆造行情）")
    else:
        # 优先复用与实盘主脑同一套提示词构建器 `construct_full_market_prompt` 以消除两套提示词漂移
        try:
            from scripts import ai_brain_trader as _abt
            from scripts.brain.prompt import construct_full_market_prompt
            avail_usdt = None
            if isinstance(account, dict) and account.get("avail_eq") not in (None, ""):
                try:
                    avail_usdt = float(account["avail_eq"])
                except (TypeError, ValueError):
                    avail_usdt = None
            unified_prompt = construct_full_market_prompt(
                instruments,
                active_positions_detail=positions,
                pending_orders_detail=pending,
                current_time_str=snap_ts,
                usdt_available=avail_usdt,
                safe_float=_abt.safe_float,
                sl_atr_mult_for=_abt._sl_atr_mult_for,
                build_risk_budget_text=_abt.build_risk_budget_text,
                active_profile=_abt.active_profile,
                apply_module_layout=lambda p, prof, slot, desc, context=None: (context or {}).get("market_matrix", ""),
                system_version=_abt.__version__,
                ai_memory_md_file=_abt.AI_MEMORY_MD_FILE,
                ai_memory_file=_abt.AI_MEMORY_FILE,
                news_sentiment_file=_abt.NEWS_SENTIMENT_FILE,
                max_leverage=_abt.MAX_LEVERAGE,
                min_leverage=_abt.MIN_LEVERAGE,
                max_scale_in_count=_abt.MAX_SCALE_IN_COUNT,
                min_scale_in_confidence=_abt.MIN_SCALE_IN_CONFIDENCE,
                max_margin_equity_ratio=_abt.MAX_MARGIN_EQUITY_RATIO,
            )
            if unified_prompt and unified_prompt.strip():
                meta["factor_time"] = snap_ts or None
                meta["instruments"] = len(instruments)
                meta["prompt_source"] = "construct_full_market_prompt"
                return unified_prompt, meta
        except Exception as exc:
            _logger.debug("construct_full_market_prompt unavailable in verify tool: %s", exc)
        for item in instruments:
            momentum = item.get("trend_momentum") if isinstance(item.get("trend_momentum"), dict) else {}
            vol = item.get("volatility_channel") if isinstance(item.get("volatility_channel"), dict) else {}
            flow = item.get("volume_money_flow") if isinstance(item.get("volume_money_flow"), dict) else {}
            smart = item.get("smart_money_derivatives") if isinstance(item.get("smart_money_derivatives"), dict) else {}
            lines.append(
                f"- {item.get('instId', '—')}: 现价 ${item.get('price', '—')} ({item.get('chg24h', '—')}%), "
                f"ADX={momentum.get('adx_1h', '—')}, RSI={momentum.get('rsi_14', '—')}, 趋势={momentum.get('trend_regime', '—')}, "
                f"1H ATR={vol.get('atr_1h', '—')}, CMF={flow.get('cmf_1h', '—')}, "
                f"聪明钱多头={smart.get('weighted_long_pct', '—')}%"
            )

    meta["factor_time"] = snap_ts or None
    meta["instruments"] = len(instruments)
    return "\n".join(lines), meta
