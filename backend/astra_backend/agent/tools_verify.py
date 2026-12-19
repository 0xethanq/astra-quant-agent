"""只读验证与演练工具（实景快照决策预演 + 历史 K 线风控回测对比），绝不写盘或下单。"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import asdict

_logger = logging.getLogger(__name__)
from typing import Any, Dict, List

from astra_backend.agent.tools_read import _read_data_json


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


def _apply_candidate_prompt_overrides(profile: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    from scripts.prompt_library import (
        TEMPLATE_KEYS,
        _clean_profile,
        demote_edited_base_modules,
        get_profile,
        pipeline_view,
        validate_profile,
    )
    from astra_backend.prompt_views import EVOLUTION_USER_TEMPLATE, TRADING_USER_TEMPLATE
    from scripts.ai_brain_trader import SYSTEM_PROMPT
    from scripts.self_improvement_engine import EVOLUTION_SYSTEM_PROMPT

    base_map = {
        "trading_system": SYSTEM_PROMPT,
        "trading_user": TRADING_USER_TEMPLATE,
        "evolution_system": EVOLUTION_SYSTEM_PROMPT,
        "evolution_user": EVOLUTION_USER_TEMPLATE,
    }
    target_pid = str(overrides.get("profile_id") or profile.get("id") or "")
    cand = get_profile(target_pid) if target_pid and target_pid != profile.get("id") else copy.deepcopy(profile)
    pipe = str(overrides.get("pipeline") or "trading_system")
    if pipe not in TEMPLATE_KEYS:
        raise ValueError(f"无效提示词管线：{pipe}")

    modules = copy.deepcopy(pipeline_view(base_map[pipe], cand, pipe))
    mod_id = str(overrides.get("module_id") or "").strip()
    mod_title = str(overrides.get("module_title") or "").strip()

    matched_idx = None
    for idx, m in enumerate(modules):
        if (mod_id and m.get("id") == mod_id) or (mod_title and m.get("title") == mod_title):
            matched_idx = idx
            break
    if matched_idx is None:
        if mod_title and overrides.get("content"):
            modules.append({
                "title": mod_title,
                "content": str(overrides["content"]),
                "enabled": bool(overrides.get("enabled", True)),
                "source": "custom",
            })
        else:
            raise ValueError(f"在 {pipe} 中未找到目标模块（module_id={mod_id!r}, module_title={mod_title!r}）")
    else:
        if "content" in overrides and overrides["content"] is not None:
            modules[matched_idx]["content"] = str(overrides["content"])
        if "enabled" in overrides and overrides["enabled"] is not None:
            modules[matched_idx]["enabled"] = bool(overrides["enabled"])

    pipelines = copy.deepcopy(cand.get("pipelines") or {})
    pipelines[pipe] = demote_edited_base_modules(modules, base_map[pipe], pipe)
    cand = _clean_profile({**cand, "pipelines": pipelines}, str(cand.get("id") or "preview"))
    check = validate_profile(cand)
    if not check["valid"]:
        raise ValueError("；".join(check["errors"]))
    return cand


def _tool_dry_run_decision_preview(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend.council.debate import execute_council_debate as core_council_debate
    from astra_backend.council_manager import (
        _call_single_trader,
        _call_single_trader_critique,
        load_council_config,
        resolve_seat_model,
    )
    from astra_backend.llm_manager import execute_llm_request
    from scripts.ai_brain_trader import SYSTEM_PROMPT, build_risk_budget_text
    from scripts.trader.confidence_sizing import apply_confidence_tier, confidence_tier_plan
    from scripts.prompt_library import active_profile, apply_module_layout, compile_modules

    mode = str(args.get("mode") or "single").strip().lower()
    custom_market = str(args.get("custom_market_prompt") or "").strip()
    if custom_market:
        test_market = custom_market
        context_meta: Dict[str, Any] = {"source": "manual_mock", "missing": []}
    else:
        test_market, context_meta = _build_live_snapshot_market_context()

    prof = active_profile()
    prompt_overrides = args.get("prompt_overrides")
    if isinstance(prompt_overrides, dict) and prompt_overrides:
        prof = _apply_candidate_prompt_overrides(prof, prompt_overrides)

    sys_mods = (prof.get("pipelines") or {}).get("trading_system") or []
    compiled_sys = compile_modules(sys_mods) if sys_mods else SYSTEM_PROMPT
    test_sys = apply_module_layout(
        compiled_sys,
        prof,
        "trading_system",
        "Agent演练",
        context={"market_matrix": test_market, "profile_name": prof.get("name", "")},
    )

    from astra_backend.math_utils import safe_float
    from astra_backend.risk_config import current_values

    tier_settings = current_values()
    available = safe_float(context_meta.get("available_usdt"), -1)
    test_sys += "\n" + build_risk_budget_text(available)
    if available < 0:
        from scripts.trader.confidence_sizing import describe_tier

        test_sys += "".join(f"\n- {describe_tier(row)}" for row in confidence_tier_plan(tier_settings))
    from scripts.instrument_pool import load_instruments

    caps = {row.get("instId"): safe_float(row.get("max_leverage")) for row in load_instruments()}

    def sizing_preview(output: Any) -> dict[str, Any]:
        decisions = output.get("decisions") if isinstance(output, dict) else {}
        return {
            inst_id: tier for inst_id, decision in (decisions or {}).items()
            if isinstance(decision, dict)
            and decision.get("action") in {"BUY_LONG", "SELL_SHORT"}
            and (tier := apply_confidence_tier(decision, instrument_cap=caps.get(inst_id, 0), values=tier_settings))
        } if isinstance(decisions, dict) else {}

    live_decisions = _read_data_json("ai_brain_decisions.json", {})
    live_summary = {
        k: {
            "action": ((v.get("decision") or {}).get("action") if isinstance(v, dict) else None),
            "confidence": ((v.get("decision") or {}).get("confidence") if isinstance(v, dict) else None),
        }
        for k, v in (live_decisions.items() if isinstance(live_decisions, dict) else [])
    }

    if mode == "council":
        c_cfg = copy.deepcopy(load_council_config())
        c_over = args.get("council_overrides")
        if isinstance(c_over, dict):
            if "consensus_mode" in c_over and c_over["consensus_mode"]:
                c_cfg["consensus_mode"] = str(c_over["consensus_mode"])
            if "timeout_seconds" in c_over and c_over["timeout_seconds"] is not None:
                c_cfg["timeout_seconds"] = float(c_over["timeout_seconds"])
            role_over = c_over.get("roles")
            if isinstance(role_over, dict):
                roles = c_cfg.setdefault("roles", {})
                for rid, patch_data in role_over.items():
                    if isinstance(patch_data, dict) and rid in roles and isinstance(roles[rid], dict):
                        roles[rid].update(patch_data)

        brain_output, transcript = core_council_debate(
            lambda: c_cfg,
            resolve_seat_model,
            _call_single_trader,
            _call_single_trader_critique,
            market_prompt=test_market,
            original_system_prompt=test_sys,
            timeout=float(c_cfg.get("timeout_seconds") or 120.0),
            runtime_context={"market_matrix": test_market, "profile_name": prof.get("name", ""), "trading_memory": ""},
        )
        return {
            "ok": True,
            "mode": "council",
            "market_context": context_meta,
            "candidate_output": brain_output,
            "candidate_sizing": sizing_preview(brain_output),
            "transcript": transcript,
            "current_live_decisions": live_summary,
        }

    content, reasoning, usage, latency = execute_llm_request(
        messages=[
            {"role": "system", "content": test_sys},
            {"role": "user", "content": f"【预演市场快照】\n{test_market}\n\n请按系统提示词契约输出 JSON 决策（仅演练，不实际下单）。"},
        ],
        response_format={"type": "json_object"},
        allow_fallback=True,
    )
    cleaned = content.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    if cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    try:
        parsed_out = json.loads(cleaned.strip())
    except json.JSONDecodeError:
        parsed_out = {"raw_text": content[:2000]}

    return {
        "ok": True,
        "mode": "single",
        "market_context": context_meta,
        "latency_ms": latency,
        "usage": usage,
        "reasoning_excerpt": (reasoning or "")[:800],
        "candidate_output": parsed_out,
        "candidate_sizing": sizing_preview(parsed_out),
        "current_live_decisions": live_summary,
    }


def _candle_to_ohlcv_list(r: Any) -> List[Any]:
    if isinstance(r, (list, tuple)) and len(r) >= 5:
        return [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5] if len(r) > 5 else 0.0)]
    if isinstance(r, dict):
        vol_raw = r.get("volume") if r.get("volume") is not None else r.get("vol")
        return [
            int(r.get("ts_ms") or r.get("ts") or 0),
            float(r.get("open") or r.get("o") or 0.0),
            float(r.get("high") or r.get("h") or 0.0),
            float(r.get("low") or r.get("l") or 0.0),
            float(r.get("close") or r.get("c") or 0.0),
            float(vol_raw or 0.0),
        ]
    return list(r)


def _run_portfolio_variant(
    candles_by_symbol: Dict[str, List[Dict[str, Any]]],
    risk_values: Dict[str, Any],
    capital_per_asset: float = 10000.0,
) -> Dict[str, Any]:
    """使用零前视 PointInTimeReplayEngine + Walk-Forward 执行真实策略与参数回测对照；短序列兜底 legacy。"""
    from scripts.backtest.llm_replay import run_deterministic_walk_forward

    risk_pct = float(risk_values.get("ASTRA_RISK_PER_TRADE_RATIO", 0.02))
    min_rr = float(risk_values.get("ASTRA_MIN_RISK_REWARD", 2.0))
    min_conf = float(risk_values.get("ASTRA_MIN_ENTRY_CONFIDENCE", 68.0))
    # 将置信度门槛平滑映射至确定性因子信号分数门限（约 24~55）
    alpha_thresh = max(20.0, min(55.0, (min_conf - 40.0)))

    # 将 dict 列表规整为 PointInTimeReplayEngine 标准 list[ts, o, h, l, c, vol]
    sym_rows: Dict[str, List[List[Any]]] = {}
    for sym, rows in candles_by_symbol.items():
        converted: List[List[Any]] = []
        for r in rows:
            if isinstance(r, (list, tuple)) and len(r) >= 5:
                converted.append(_candle_to_ohlcv_list(r))
            elif isinstance(r, dict):
                converted.append(_candle_to_ohlcv_list(r))
        if len(converted) >= 60:
            sym_rows[sym] = converted

    if sym_rows:
        wf = run_deterministic_walk_forward(
            sym_rows,
            initial_balance=capital_per_asset * len(sym_rows),
            risk_per_trade_pct=risk_pct,
            alpha_entry_threshold=alpha_thresh,
            tp_rr=min_rr,
            n_folds=3,
        )
        oos = wf.get("oos_summary") or {}
        if int(oos.get("total_trades") or 0) > 0 or wf.get("folds"):
            return {
                "engine": "PointInTimeReplayEngine+WalkForward",
                "portfolio": {
                    "total_return_pct": round(float(oos.get("total_return_pct", 0.0)), 3),
                    "win_rate_pct": round(float(oos.get("win_rate_pct", 0.0)), 2),
                    "profit_factor": round(float(oos.get("profit_factor", 0.0)), 3),
                    "max_drawdown_pct": round(float(oos.get("max_drawdown_pct", 0.0)), 3),
                    "sharpe_ratio": round(float(oos.get("sharpe_ratio", 0.0)), 3),
                    "avg_r_multiple": round(float(oos.get("expectancy_r", 0.0)), 3),
                    "rank_ic": float(oos.get("rank_ic", 0.0)),
                    "total_trades": int(oos.get("total_trades", 0)),
                    "gatekeeper_filtered_count": 0,
                },
                "folds": wf.get("folds") or [],
                "by_symbol": {},
            }

    # 短样本兜底回落
    from scripts.backtest.metrics import aggregate_portfolio
    from scripts.backtest_engine import BacktestEngine

    min_conf_ratio = float(risk_values.get("ASTRA_MIN_ENTRY_CONFIDENCE", 75.0)) / 100.0
    asset_results: Dict[str, Any] = {}
    combined_trades: List[Dict[str, Any]] = []
    total_final = 0.0
    total_filtered = 0
    symbols = list(candles_by_symbol.keys())

    for sym, candles in candles_by_symbol.items():
        engine = BacktestEngine(
            initial_capital=capital_per_asset,
            risk_per_trade_pct=risk_pct,
            min_confidence_gate=min_conf_ratio,
            min_rr_gate=min_rr,
        )
        summary = engine.run(candles)
        asset_results[sym] = asdict(summary)
        total_final += summary.final_equity
        total_filtered += summary.gatekeeper_filtered_count
        combined_trades.extend(summary.recent_trades)

    portfolio = aggregate_portfolio(
        asset_results=asset_results,
        symbols=symbols,
        total_initial=capital_per_asset * len(symbols),
        total_final=total_final,
        total_gatekeeper_filtered=total_filtered,
        combined_trades=combined_trades,
    )
    return {"engine": "legacy_fallback", "portfolio": portfolio, "by_symbol": asset_results}


def _tool_backtest_risk_comparison(args: Dict[str, Any]) -> Dict[str, Any]:
    from astra_backend import risk_config
    from scripts.backtest_engine import fetch_okx_candles
    from scripts.instrument_pool import load_instruments

    raw_symbols = args.get("symbols")
    if isinstance(raw_symbols, list) and raw_symbols:
        symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()][:4]
    else:
        symbols = [str(i.get("instId")) for i in load_instruments()[:3] if i.get("instId")]
    if not symbols:
        symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]

    bar = str(args.get("bar") or "1H").strip()
    try:
        limit = max(30, min(int(args.get("limit") or 120), 300))
    except (TypeError, ValueError):
        limit = 120

    candidate_raw = args.get("candidate_risk_values") or {}
    if not isinstance(candidate_raw, dict) or not candidate_raw:
        return {"ok": False, "error": "请提供 candidate_risk_values 用于回测对比"}
    supported = {"ASTRA_RISK_PER_TRADE_RATIO", "ASTRA_MIN_ENTRY_CONFIDENCE", "ASTRA_MIN_RISK_REWARD"}
    unsupported = sorted(candidate_raw.keys() - supported)
    if unsupported:
        return {
            "ok": False,
            "error": "当前回测引擎只模拟单笔 1R 风险、最低开仓置信度和最低盈亏比。",
            "unsupported_keys": unsupported,
            "supported_keys": sorted(supported),
        }
    # 通过同一校验口径先验证候选参数合法性
    normalized = risk_config.normalize(candidate_raw)
    cur_vals = risk_config.current_values()
    cand_vals = {**cur_vals}
    for k, v in normalized.items():
        cand_vals[k] = float(v)

    candles_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    failed_symbols: List[str] = []
    for sym in symbols:
        candles = fetch_okx_candles(sym, bar=bar, limit=limit)
        if candles and len(candles) >= 20:
            candles_by_symbol[sym] = candles
        else:
            failed_symbols.append(sym)

    if not candles_by_symbol:
        return {
            "ok": False,
            "error": "无法获取 OKX 实时历史 K 线数据（离线或上游限流），已按红线拒绝对合成 K 线跑假回测。",
            "failed_symbols": failed_symbols,
        }

    baseline_res = _run_portfolio_variant(candles_by_symbol, cur_vals)
    candidate_res = _run_portfolio_variant(candles_by_symbol, cand_vals)

    b_port = baseline_res["portfolio"]
    c_port = candidate_res["portfolio"]
    delta = {}
    for metric in (
        "total_return_pct",
        "win_rate_pct",
        "profit_factor",
        "max_drawdown_pct",
        "sharpe_ratio",
        "avg_r_multiple",
        "gatekeeper_filtered_count",
        "total_trades",
    ):
        if metric in b_port and metric in c_port:
            delta[metric] = round(float(c_port[metric]) - float(b_port[metric]), 3)

    return {
        "ok": True,
        "symbols_tested": list(candles_by_symbol.keys()),
        "failed_symbols": failed_symbols,
        "bar": bar,
        "candles_per_symbol": limit,
        "note": "基于当前回测引擎可用门禁（单笔1R风险/最小置信度/最小盈亏比）的历史 K 线对照实验，仅作决策参考。",
        "baseline": b_port,
        "candidate": c_port,
        "delta": delta,
    }


VERIFY_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "dry_run_decision_preview",
        "description": "只读预演：使用当前真实行情与持仓快照，试跑候选提示词修改或投委会调整，并与当前现网决策对比（绝不下单或落盘）。",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["single", "council"], "description": "single=主脑单模型预演；council=投委会辩论预演"},
                "prompt_overrides": {
                    "type": "object",
                    "description": "可选：内存级临时覆盖的提示词模块 {profile_id, pipeline, module_id, module_title, content, enabled}",
                },
                "council_overrides": {
                    "type": "object",
                    "description": "可选：内存级临时覆盖的投委会配置 {consensus_mode, timeout_seconds, roles}",
                },
                "custom_market_prompt": {"type": "string", "description": "可选：手动指定演练文本；留空则使用真实快照"},
            },
        },
    },
    {
        "name": "backtest_risk_comparison",
        "description": "只读回测对比：拉取真实 OKX 历史 K 线（或本地 Warehouse），基于零前视 PointInTimeReplayEngine+Walk-Forward 对比当前风控参数与候选风控参数差异。",
        "parameters": {
            "type": "object",
            "required": ["candidate_risk_values"],
            "properties": {
                "candidate_risk_values": {"type": "object", "description": "候选风控参数键值对，如 {\"ASTRA_MIN_ENTRY_CONFIDENCE\": 80}"},
                "symbols": {"type": "array", "items": {"type": "string"}, "description": "可选币种列表（最多4个，默认取标的池前3个）"},
                "bar": {"type": "string", "description": "K线周期，默认 1H"},
                "limit": {"type": "integer", "description": "K线数量（30~300，默认120）"},
            },
        },
    },
    {
        "name": "walk_forward_backtest",
        "description": "只读 Layer-1 Walk-Forward 回测验证：评估本地/拉取历史 K 线上各风控参数与因子阈值组合的样本外 Rank IC 与期望收益 R。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}},
                "alpha_entry_threshold": {"type": "number", "description": "因子入场阈值（默认 28.0）"},
                "tp_rr": {"type": "number", "description": "止盈目标盈亏比（默认 2.4）"},
                "limit": {"type": "integer", "description": "K线数量（60~300，默认180）"},
            },
        },
    },
]


def _tool_walk_forward_backtest(args: Dict[str, Any]) -> Dict[str, Any]:
    from scripts.backtest_engine import fetch_okx_candles
    from scripts.backtest.llm_replay import run_deterministic_walk_forward
    from scripts.instrument_pool import load_instruments

    raw_symbols = args.get("symbols")
    symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()][:4] if isinstance(raw_symbols, list) and raw_symbols else [str(i.get("instId")) for i in load_instruments()[:3] if i.get("instId")]
    if not symbols:
        symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    limit = max(60, min(int(args.get("limit") or 180), 300))
    sym_rows: Dict[str, List[List[Any]]] = {}
    try:
        from astra_backend.sandbox.data_warehouse import DEFAULT_DB_PATH, MarketReplayWarehouse
        from astra_backend.strategy_workbench import ROOT
        from astra_backend.trading_settings import config_path

        wh_path = config_path(ROOT).with_name(DEFAULT_DB_PATH.name)
        wh = MarketReplayWarehouse(wh_path) if wh_path.is_file() else None
    except Exception:
        wh = None

    for sym in symbols:
        c: Any = None
        if wh is not None:
            for bar_tag in ("1h", "1H"):
                local_rows = wh.query_candles("okx", sym, bar_tag, limit=limit)
                if local_rows and len(local_rows) >= 60:
                    c = local_rows[-limit:]
                    break
        if not c:
            c = fetch_okx_candles(sym, bar="1H", limit=limit)
        if c and len(c) >= 60:
            sym_rows[sym] = [_candle_to_ohlcv_list(r) for r in c]
    if not sym_rows:
        return {"ok": False, "error": "无法获取 >=60 根历史 1H K 线"}
    wf = run_deterministic_walk_forward(
        sym_rows,
        alpha_entry_threshold=float(args.get("alpha_entry_threshold") or 28.0),
        tp_rr=float(args.get("tp_rr") or 2.4),
    )
    return {"ok": True, "symbols": list(sym_rows.keys()), **wf}


_VERIFY_HANDLERS = {
    "dry_run_decision_preview": _tool_dry_run_decision_preview,
    "backtest_risk_comparison": _tool_backtest_risk_comparison,
    "walk_forward_backtest": _tool_walk_forward_backtest,
}


def _list_strategy_versions(_args):
    from astra_backend.strategy_replay_jobs import list_replay_jobs
    from astra_backend.strategy_workbench import account_key, list_versions

    return {**list_versions(account_key()), "replays": list_replay_jobs()}


def _get_strategy_replay(args):
    from astra_backend.strategy_replay_jobs import get_replay_job

    row = copy.deepcopy(get_replay_job(str(args.get("job_id") or "")))
    report = row.get("report")
    if isinstance(report, dict) and isinstance(report.get("arms"), list):
        report["arms"] = [
            {
                **arm,
                "metrics": {
                    key: value
                    for key, value in (arm.get("metrics") or {}).items()
                    if key not in {"trades", "equity_curve"}
                },
            }
            for arm in report["arms"]
            if isinstance(arm, dict)
        ]
    return row


def _start_strategy_replay(args):
    from astra_backend.strategy_replay import ReplayRequest
    from astra_backend.strategy_replay_jobs import start_replay_job

    return start_replay_job(ReplayRequest.model_validate(args))


REPLAY_START_SCHEMA = {
    "name": "start_strategy_replay",
    "description": "启动后台回测。两个不同版本可对照。传一个 V2 版本并设 news_events=compare 可对照同一策略有无事件证据。日期按 UTC，end 不含。",
    "parameters": {
        "type": "object", "required": ["version_ids", "start", "end"],
        "properties": {
            "version_ids": {"type": "array", "items": {"type": "string"}},
            "symbols": {"type": "array", "items": {"type": "string"}},
            "start": {"type": "string", "format": "date"}, "end": {"type": "string", "format": "date"},
            "initial_equity": {"type": "number"}, "risk_ratio": {"type": "number"},
            "news_events": {"type": "string", "enum": ["off", "context", "compare"]},
        },
    },
}
VERIFY_TOOL_SCHEMAS.extend([
    {"name": "list_strategy_versions", "description": "列出策略版本、当前运行版本和近期回测任务。",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "get_strategy_replay", "description": "读取策略回测状态和完整指标摘要。",
     "parameters": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}},
])
_VERIFY_HANDLERS.update(list_strategy_versions=_list_strategy_versions, get_strategy_replay=_get_strategy_replay,
                        start_strategy_replay=_start_strategy_replay)


def is_verify_tool(name: str) -> bool:
    return name in _VERIFY_HANDLERS


def execute_verify_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    handler = _VERIFY_HANDLERS.get(name)
    if not handler:
        raise ValueError(f"未知验证工具：{name}")
    return handler(args or {})
