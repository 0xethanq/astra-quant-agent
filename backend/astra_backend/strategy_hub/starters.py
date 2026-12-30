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
    payload["advisory_risk"] = {
        **DEFAULTS,
        **suite_values(raw["metadata"]["risk_tier"]),
        **payload.get("advisory_risk", {}),
        "ASTRA_AI_DECISION_INTERVAL_MINUTES": payload["cadence_minutes"],
    }
    return finalize_package(raw)


def _build_starter_packages(
    *,
    finalize_package: Callable[[dict[str, Any]], dict[str, Any]],
    extract_rules_features: Callable[[dict[str, Any] | None], list[str]],
) -> list[dict[str, Any]]:
    """Curated built-in `.astra` AI strategy presets ready for inspection & inactive import."""
    _ = extract_rules_features
    specs: list[dict[str, Any]] = [
        {
            "package_id": "astra-official/ai-portfolio-core",
            "kind": "strategy",
            "metadata": {
                "name": "AI 自主组合核心 · 30 分钟",
                "summary": "纯 AI 自主决策策略：AI 全权决定方向、入场、止盈止损与退出时机，执行层仅守资金与云端保护底线。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "discretionary", "timeframe": "30m", "risk_tier": "balanced",
                "tags": ["ai", "balanced", "30m"],
            },
            "compatibility": {
                "min_client_version": "2.0.0",
                "requires_llm": True,
            },
            "payload": {
                "name": "AI 自主组合核心 · 30 分钟",
                "mode": "llm_portfolio_v2",
                "cadence_minutes": 30,
                "exit_policy": "managed",
                "counter_4h_policy": "llm_decides",
                "position_handoff": "isolate_legacy",
                "hypothesis": "由 AI 结合多周期结构、量价与资金费自主决策开平仓，程序仅守本金风险上限、杠杆区间与云端保护单。",
                "prompt_instruction": (
                    "你拥有方向、入场价、止损、止盈、杠杆区间内取值与主动离场的完整裁决权。"
                    "每笔交易必须基于真实结构失效位给出清晰且合法的止损与目标价；"
                    "若市场缺乏结构优势或拥挤费率不利则主动 WAIT，不因空仓焦虑勉强交易。"
                    "持仓期间按结构是否延续决定 HOLD、收紧止损（只允许收紧）、部分减仓或立即平仓。"
                ),
                "advisory_risk": {
                    "ASTRA_MIN_LEVERAGE": 2.0,
                    "ASTRA_MAX_LEVERAGE": 5.0,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.015,
                    "ASTRA_MAX_MARGIN_EQUITY_RATIO": 0.25,
                    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": 2.5,
                    "ASTRA_MAX_CORRELATED_RISK_R": 1.5,
                    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 2,
                    "ASTRA_STOP_COOLDOWN_MINUTES": 60,
                },
            },
        },
        {
            "package_id": "astra-official/ai-portfolio-swing-4h",
            "kind": "strategy",
            "metadata": {
                "name": "AI 趋势波段 · 1 小时",
                "summary": "低换手 AI 波段策略：每小时复盘 4H/1H 结构与大盘联动，耐心持仓，降低频繁交易磨损。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "trend", "timeframe": "1h", "risk_tier": "conservative",
                "tags": ["ai", "swing", "1h"],
            },
            "compatibility": {
                "min_client_version": "2.0.0",
                "requires_llm": True,
            },
            "payload": {
                "name": "AI 趋势波段 · 1 小时",
                "mode": "llm_portfolio_v2",
                "cadence_minutes": 60,
                "exit_policy": "managed",
                "counter_4h_policy": "llm_decides",
                "position_handoff": "isolate_legacy",
                "hypothesis": "以小时级节奏过滤盘中噪音，重点捕捉 4H 级主趋势波段，止损按关键结构设置并交由 AI 动态跟踪退出。",
                "prompt_instruction": (
                    "聚焦 4H 主趋势与 1H 回踩/突破结构，避免 15m 噪音触发高频换手。"
                    "开仓必须锚定明确的结构失效位作为止损，宁缺毋滥；"
                    "持仓后只要 4H/1H 主结构未破坏就保持耐心，仅在趋势破坏、极端拥挤或达到目标结构位时主动止盈或减仓。"
                ),
                "advisory_risk": {
                    "ASTRA_MIN_LEVERAGE": 2.0,
                    "ASTRA_MAX_LEVERAGE": 4.0,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.012,
                    "ASTRA_MAX_MARGIN_EQUITY_RATIO": 0.20,
                    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": 2.0,
                    "ASTRA_MAX_CORRELATED_RISK_R": 1.4,
                    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 2,
                    "ASTRA_STOP_COOLDOWN_MINUTES": 60,
                },
            },
        },
        {
            "package_id": "astra-official/ai-portfolio-momentum",
            "kind": "strategy",
            "metadata": {
                "name": "AI 高弹性动量 · 15 分钟",
                "summary": "高频突破与动量延续 AI 策略：15 分钟扫描放量结构，配更高本金风控上限与保本滚仓额度。",
                "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
                "style": "breakout", "timeframe": "15m", "risk_tier": "aggressive",
                "tags": ["ai", "momentum", "15m"],
            },
            "compatibility": {
                "min_client_version": "2.0.0",
                "requires_llm": True,
            },
            "payload": {
                "name": "AI 高弹性动量 · 15 分钟",
                "mode": "llm_portfolio_v2",
                "cadence_minutes": 15,
                "exit_policy": "managed",
                "counter_4h_policy": "llm_decides",
                "position_handoff": "isolate_legacy",
                "hypothesis": "由 AI 捕捉放量突破与短线动量共振，在严格本金与日亏熔断边界内放大趋势弹性并快速止损切换。",
                "prompt_instruction": (
                    "围绕强势放量突破与动量延续积极寻找高赔率机会；"
                    "对失去动能的突破果断平仓或收紧止损，对主升浪在底仓保本后择机顺势加仓。"
                    "严格尊重组合敞口与日亏熔断边界，严禁逆势摊平亏损仓。"
                ),
                "advisory_risk": {
                    "ASTRA_MIN_LEVERAGE": 3.0,
                    "ASTRA_MAX_LEVERAGE": 8.0,
                    "ASTRA_RISK_PER_TRADE_RATIO": 0.025,
                    "ASTRA_MAX_MARGIN_EQUITY_RATIO": 0.35,
                    "ASTRA_MAX_PORTFOLIO_OPEN_RISK_R": 4.0,
                    "ASTRA_MAX_CORRELATED_RISK_R": 2.5,
                    "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 3,
                    "ASTRA_MAX_SCALE_IN_COUNT": 2,
                    "ASTRA_STOP_COOLDOWN_MINUTES": 30,
                },
            },
        },
    ]
    return [_build_starter(spec, finalize_package=finalize_package) for spec in specs]
