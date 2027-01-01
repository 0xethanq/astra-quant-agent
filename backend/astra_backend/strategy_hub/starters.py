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

    raw.setdefault("version", "1.1.0")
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
                "确认：只读取 hourly_evidence 的已收盘证据。缺字段、有 gap 或 prior_squeeze 不为 true 时 WAIT。"
                "前一小时已处于压缩状态，最新 1H 收盘 close 必须严格突破此前 24 根小时线的 swing_high_24h 或 swing_low_24h，"
                "同时 vol_ratio_1h >= 1.3（此前 20 根均量）。禁止用其他周期量比或区间替代。\n"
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
    trend_name = "AI 顺势波段跟踪 · 1 小时"
    trend_spec = {
        "package_id": "astra-official/ai-trend-swing",
        "kind": "strategy",
        "metadata": {
            "name": trend_name,
            "summary": "沿 4H 均线与结构主趋势等待 1H 回踩均线二次启动，2.2×ATR 止损、4.5×ATR 目标，均衡风险最多 3 仓。",
            "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
            "style": "trend", "timeframe": "1h", "risk_tier": "balanced",
            "tags": ["ai", "trend", "swing", "pullback", "1h"],
        },
        "compatibility": {
            "min_client_version": "2.0.0",
            "requires_llm": True,
        },
        "payload": {
            "name": trend_name,
            "mode": "llm_portfolio_v2",
            "cadence_minutes": 60,
            "exit_policy": "managed",
            "counter_4h_policy": "llm_decides",
            "position_handoff": "isolate_legacy",
            "hypothesis": "验证沿 4H 顺势结构在 1H 回踩后择机入场的波段跟踪，在扣费后能否兼具较高胜率与大盈亏比。",
            "prompt_instruction": (
                "专注 4H 主趋势下的 1H 回踩续涨/续跌波段机会（playbook=trend_continuation，execution_style=pullback_limit）。以下筛选仅用于新开仓，已有持仓独立管理。\n"
                "方向：4H EMA21 > EMA55 且 4H 结构呈抬高高点/低点时只做多；EMA21 < EMA55 且结构呈降低高点/低点时只做空。"
                "震荡无序或 4H 均线缠绕时 WAIT。\n"
                "入场：先确认 1H 回踩 EMA21 或前期突破位，收盘重新站回支撑上方且高于前收才做多，做空反向。结构缺失、未收线或 RSI 极端均 WAIT。\n"
                "计划：只用被动回踩限价，禁止追价，初始止损设在结构失效位外侧约 2.2 × ATR_1h，"
                "初始目标设在 4.5 × ATR_1h（≥2.0R）。\n"
                "持仓管理：最多同时持仓 3 笔且同向最多 2 笔，止损后冷却 90 分钟。"
                "浮盈超过 +1.0R 后可单向移损至保本上方（UPDATE_SL，只紧不松），4H 主趋势反转时及时止盈或减仓。"
            ),
            "advisory_risk": {
                "ASTRA_RISK_PER_TRADE_RATIO": 0.01,
                "ASTRA_MAX_CONCURRENT_POSITIONS": 3,
                "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 2,
                "ASTRA_MAX_CORRELATED_RISK_R": 1.8,
                "ASTRA_STOP_LOSS_ATR_MULT": 2.2,
                "ASTRA_MIN_STOP_LOSS_ATR_MULT": 1.6,
                "ASTRA_MAX_RISK_REWARD": 4.5,
                "ASTRA_MAX_TAKE_PROFIT_ATR": 6,
                "ASTRA_SCALE_OUT_ENABLED": 1,
                "ASTRA_TIME_STOP_HOURS": 36,
                "ASTRA_STOP_COOLDOWN_MINUTES": 90,
                "ASTRA_MIN_ENTRY_CONFIDENCE": 72,
                "ASTRA_MID_CONF_THRESHOLD": 78,
                "ASTRA_HIGH_CONF_THRESHOLD": 85,
            },
        },
    }

    defensive_name = "AI 低频稳健防守 · 4 小时"
    defensive_spec = {
        "package_id": "astra-official/ai-defensive-4h",
        "kind": "strategy",
        "metadata": {
            "name": defensive_name,
            "summary": "4H 低频高置信度结构筛选，0.5% 单笔轻仓、2.5×ATR 宽止损、最多 2 仓，观察换手、回撤与费用。",
            "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
            "style": "discretionary", "timeframe": "4h", "risk_tier": "conservative",
            "tags": ["ai", "conservative", "4h", "low-frequency", "defensive"],
        },
        "compatibility": {
            "min_client_version": "2.0.0",
            "requires_llm": True,
        },
        "payload": {
            "name": defensive_name,
            "mode": "llm_portfolio_v2",
            "cadence_minutes": 240,
            "exit_policy": "managed",
            "counter_4h_policy": "llm_decides",
            "position_handoff": "isolate_legacy",
            "hypothesis": "比较 4H 与较高频率下的持仓暴露、换手、回撤、交易费用和模型开销。",
            "prompt_instruction": (
                "采用 4H 低频防守纪律：宁可空仓等待，绝不在模糊区间勉强出手。以下筛选仅用于新开仓，已有持仓独立管理。\n"
                "过滤：仅在 4H 趋势结构清晰、大盘 BTC 方向共振、资金费率未极度拥挤且盈亏比 ≥ 2.2R 时才考虑开仓；"
                "分别列出 4H 趋势结构、BTC 同方向证据与 funding_rate_fraction。三者任一缺失、冲突或宏观事件剧烈扰动时 WAIT。\n"
                "计划：初始止损留足噪音缓冲（约 2.5 × ATR_4h），远端止盈 ≥ 5.5 × ATR_4h，严格控制单笔风险 0.5%。\n"
                "持仓管理：最多同时持仓 2 笔且同向最多 1 笔，禁止追单与频繁反手，止损后冷却 240 分钟。"
                "浮盈达 +1.0R 后逐步抬高/压低保护性止损（UPDATE_SL），让大波段利润充分奔跑。"
            ),
            "advisory_risk": {
                "ASTRA_RISK_PER_TRADE_RATIO": 0.005,
                "ASTRA_MAX_CONCURRENT_POSITIONS": 2,
                "ASTRA_MAX_SAME_DIRECTION_POSITIONS": 1,
                "ASTRA_MAX_CORRELATED_RISK_R": 1,
                "ASTRA_STOP_LOSS_ATR_MULT": 2.5,
                "ASTRA_MIN_STOP_LOSS_ATR_MULT": 1.8,
                "ASTRA_MAX_RISK_REWARD": 5,
                "ASTRA_MAX_TAKE_PROFIT_ATR": 8,
                "ASTRA_SCALE_OUT_ENABLED": 0,
                "ASTRA_TIME_STOP_HOURS": 72,
                "ASTRA_STOP_COOLDOWN_MINUTES": 240,
                "ASTRA_MIN_ENTRY_CONFIDENCE": 82,
                "ASTRA_MID_CONF_THRESHOLD": 86,
                "ASTRA_HIGH_CONF_THRESHOLD": 90,
            },
        },
    }

    return [
        _build_starter(spec, finalize_package=finalize_package),
        _build_starter(trend_spec, finalize_package=finalize_package),
        _build_starter(defensive_spec, finalize_package=finalize_package),
    ]


def range_experiment(finalize_package):
    """Available only by explicit selection, outside the batch import."""
    name = "AI 区间假突破回归 · 15 分钟（实验）"
    return _build_starter({
        "package_id": "astra-official/ai-range-reclaim",
        "version": "1.0.0",
        "kind": "strategy",
        "metadata": {
            "name": name,
            "summary": "只在已收盘 15m 假突破收回六小时区间后评估向中线回归。",
            "author": {"handle": "astraquant", "display_name": "AstraQuant Team"},
            "style": "range", "timeframe": "15m", "risk_tier": "conservative",
            "tags": ["experimental", "ai", "range", "15m"],
        },
        "compatibility": {"min_client_version": "2.0.0", "requires_llm": True},
        "payload": {
            "name": name, "mode": "llm_portfolio_v2", "cadence_minutes": 15,
            "exit_policy": "managed", "counter_4h_policy": "llm_decides",
            "position_handoff": "isolate_legacy",
            "hypothesis": "验证区间边缘的假突破回归是否能覆盖成本，单独统计趋势日损失。",
            "prompt_instruction": (
                "只对新开仓使用 wide_range_repricing 和 pullback_limit，已有持仓独立管理。"
                "仅接受已收盘 range_setup_15m 给出的方向。缺失、确认已满一小时、已到中线、"
                "重新离开区间、单边趋势或同一确认已交易时 WAIT。"
                "在区间内靠近被突破的边界挂被动限价，止损在 wick_extreme 外，目标不超过 midpoint。"
                "列出 confirmed_ms、边界、失效点与扣费后空间。禁止追价和加仓。"
            ),
            "advisory_risk": {"ASTRA_MAX_SCALE_IN_COUNT": 0, "ASTRA_LIMIT_ORDER_TTL_MINUTES": 15},
        },
    }, finalize_package=finalize_package)
