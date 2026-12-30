"""Curated built-in `.astra` AI strategy starter suites."""
from __future__ import annotations

from typing import Any, Callable


def _build_research_examples(
    *,
    finalize_package: Callable[[dict[str, Any]], dict[str, Any]],
    extract_rules_features: Callable[[dict[str, Any] | None], list[str]],
) -> list[dict[str, Any]]:
    _ = (finalize_package, extract_rules_features)
    return []


def _build_starter(
    raw: dict[str, Any],
    *,
    finalize_package: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Ship public defaults only, independent of the exporting machine's settings."""
    from astra_backend.risk_config import DEFAULTS, suite_values

    payload = raw["payload"]
    payload.setdefault("suite", {})
    risk = {
        **DEFAULTS,
        **suite_values(raw["metadata"]["risk_tier"]),
        **payload.get("advisory_risk", {}),
        "ASTRA_AI_DECISION_INTERVAL_MINUTES": payload["cadence_minutes"],
    }
    # Match JSON.stringify's representation of whole numbers before computing integrity.
    payload["advisory_risk"] = {
        key: int(value) if isinstance(value, float) and value.is_integer() else value
        for key, value in risk.items()
    }
    return finalize_package(raw)


def _build_starter_packages(
    *,
    finalize_package: Callable[[dict[str, Any]], dict[str, Any]],
    extract_rules_features: Callable[[dict[str, Any] | None], list[str]],
) -> list[dict[str, Any]]:
    """Curated built-in `.astra` AI strategy presets ready for inspection & inactive import."""
    _ = extract_rules_features
    name = "AI 波动率压缩突破 · 1 小时"
    spec = {
        "package_id": "astra-official/ai-volatility-squeeze",
        "kind": "strategy",
        "metadata": {
            "name": name,
            "summary": "1H 波动率压缩后沿 4H 均线方向放量突破 24H 区间，2.0×ATR 止损与 2.5×ATR 追踪止盈，同向限 1 仓。",
            "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
            "style": "breakout", "timeframe": "1h", "risk_tier": "conservative",
            "tags": ["ai", "short-term", "squeeze", "breakout", "1h"],
        },
        "compatibility": {
            "min_client_version": "2.0.0",
            "requires_llm": True,
        },
        "payload": {
            "name": name,
            "mode": "llm_portfolio_v2",
            "cadence_minutes": 60,
            "exit_policy": "managed",
            "counter_4h_policy": "llm_decides",
            "position_handoff": "isolate_legacy",
            "hypothesis": "检验波动率压缩末期沿 4H 均线方向做 1H 放量区间突破，配合宽幅 ATR 止损、移动追踪止盈与同向限 1 仓，能否在扣费与滑点后稳定获取正期望。",
            "prompt_instruction": (
                "只评估波动率压缩突破（squeeze_breakout）短线顺势机会。以下筛选仅用于新开仓，已有持仓独立管理。\n"
                "方向：以 4H EMA21 与 EMA55（features_4h.ema21_4h / ema55_4h）定大方向。"
                "EMA21 > EMA55 只考虑做多，EMA21 < EMA55 只考虑做空。禁止逆 4H 均线方向开仓；"
                "不要因为 4H ADX 偏低而否定机会，压缩阶段 ADX 本应偏低。关键行情缺失时 WAIT。\n"
                "确认：同时满足三个条件才可开仓：（1）前期波动率处于压缩状态（bb_squeeze=true、"
                "volatility_regime 为 LOW_SQUEEZE，或 1H/4H 布林带宽处于近期低位分位）；"
                "（2）最新已收盘 1H K 线有效突破近 24 小时高低点区间（参考 structural_anchors 的"
                " swing_high_24h / swing_low_24h 或 swing_high_1h / swing_low_1h 与 bar_summary_1h），且收盘扎实；"
                "（3）伴随放量扩张（vol_ratio_1h >= 1.3，无 1H 量比时参考 vol_ratio_15m / vol_ratio_4h >= 1.3）。"
                "仍在区间内或未放量时 WAIT。\n"
                "计划：用 squeeze_breakout 和 market_ioc（或贴近现价的轻量限价，禁止挂深折价限价单踏空真突破）。"
                "初始止损放在入场价外侧 2.0 × ATR_1h（禁止压窄到 1.5 × ATR_1h 以内）；"
                "初始止盈设在 5.0 × ATR_1h（≥2.5R）作远端保护，不设窄幅固定止盈过早封顶利润。"
                "在 summary_reason 中说明 4H 方向、压缩状态、24H 突破位、放量比与 2.0×ATR 止损位，观望时说明缺失条件。\n"
                "组合与持仓管理：每轮最多新开 1 个标的，优先放量比更高、结构更干净的机会。"
                "最多同时持仓 2 笔且同向最多 1 笔，禁止加仓与反手追单，止损后冷却 120 分钟。"
                "持仓浮盈达 +0.5R 后按 2.5 × ATR_1h 随极值单向收紧止损（UPDATE_SL，只紧不松）；"
                "持仓满 24 小时仍未推进至 +0.5R 时主动市价离场（CLOSE_MARKET）。"
            ),
            "advisory_risk": {
                "ASTRA_RISK_PER_TRADE_RATIO": 0.005,
                "ASTRA_MAX_CONCURRENT_POSITIONS": 2,
                "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 1,
                "ASTRA_MAX_CORRELATED_RISK_R": 1,
                "ASTRA_STOP_LOSS_ATR_MULT": 2,
                "ASTRA_MIN_STOP_LOSS_ATR_MULT": 1.6,
                "ASTRA_MAX_RISK_REWARD": 4,
                "ASTRA_MAX_TAKE_PROFIT_ATR": 6,
                "ASTRA_SCALE_OUT_ENABLED": 0,
                "ASTRA_TIME_STOP_HOURS": 24,
                "ASTRA_TIME_DECAY_STOP_R": 0.5,
                "ASTRA_STOP_COOLDOWN_MINUTES": 120,
                "ASTRA_MIN_ENTRY_CONFIDENCE": 78,
            },
        },
    }
    return [_build_starter(spec, finalize_package=finalize_package)]
