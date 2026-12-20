"""Readonly JSON output contracts and schemas for ``scripts/ai_brain_trader.py``."""
from __future__ import annotations

# 只读输出 JSON Schema（由代码维护并与 dispatch.py 解析器对齐，提示词工坊只读不可改）
# READONLY_OUTPUT_SCHEMA_TITLE 与 data/prompt_library.json 的 source="base" 模块按标题对齐。
READONLY_OUTPUT_SCHEMA_TITLE = "严格 JSON 规范契约与完整输出骨架 (JSON Schema)"
READONLY_OUTPUT_SCHEMA = """==== 【严格 JSON 规范契约与完整输出骨架 (JSON Schema)】 ====
你必须直接输出一个严格合法的 JSON 对象，禁止输出任何 Markdown 代码围栏、前缀或额外文字。结构必须严格完全符合以下 JSON Schema 骨架：

{
  "schema_version": "llm_portfolio_v2",
  "macro_assessment": "30字内全市场宏观流动性与大盘走势总结",
  "regime_conflicts": [],
  "position_management": [
    {
      "instId": "BTC-USDT-SWAP",
      "action": "HOLD",
      "reduce_pct": 0.0,
      "suggested_sl_price": 0.0,
      "suggested_tp1_price": 0.0,
      "suggested_tp2_price": 0.0,
      "confidence": 0.0,
      "reason": "30字内持仓调整原因与动能简述"
    }
  ],
  "pending_orders_management": [
    {
      "ordId": "在途挂单ID",
      "instId": "BTC-USDT-SWAP",
      "action": "KEEP",
      "reason": "30字内维持或撤单原因"
    }
  ],
  "decisions": {
    "BTC-USDT-SWAP": {
      "action": "BUY_LONG",
      "playbook": "trend_continuation",
      "portfolio_rank": 1,
      "risk_weight_r": 0.75,
      "execution_style": "pullback_limit",
      "confidence": 73.5,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 79500.0,
      "take_profit_price": 83000.0,
      "stop_loss_price": 77800.0,
      "summary_reason": "顺势回踩支撑企稳限价做多",
      "market_structure": "4H大势多头，1H均线回踩企稳",
      "factor_evidence": "1H MACD柱=45.2加速度+12.8，RSI=61.5，CVD=+680万U，OBI=+28.5%，VWAP上方0.44%，费率0.0036%，R:R=2.5",
      "volume_and_oi": "量能缩量企稳，主力净流入",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "PULLBACK_CONTINUATION",
        "thesis": "4H多头延续下1H回踩VWAP价值区企稳吸筹",
        "invalidation_condition": "1H收盘跌破EMA55且CVD持续净流出或4H转BEAR",
        "expected_horizon_hours": 12
      }
    },
    "ETH-USDT-SWAP": {
      "action": "SELL_SHORT",
      "playbook": "shock_reclaim_reversal",
      "portfolio_rank": 2,
      "risk_weight_r": 0.65,
      "execution_style": "pullback_limit",
      "confidence": 76.0,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 2720.0,
      "take_profit_price": 2600.0,
      "stop_loss_price": 2780.0,
      "summary_reason": "顶背离遇阻承压放量做空",
      "market_structure": "4H震荡偏弱，1H反弹遇阻承压",
      "factor_evidence": "1H MACD柱=-8.5加速度-1.2，RSI=68.2，CVD=-420万U，OBI=-35.0%，VWAP下方0.52%，费率0.0082%，R:R=2.0",
      "volume_and_oi": "反弹缩量受阻，主力净流出",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "MEAN_REVERSION_SHORT",
        "thesis": "顶背离叠加主动卖盘流出触发阻力区做空",
        "invalidation_condition": "放量突破前高VAH且4H转BULL",
        "expected_horizon_hours": 8
      }
    }
  }
}

▍字段审计说明：
- schema_version 固定填 "llm_portfolio_v2"；regime_conflicts 在 4H 与 1H 矛盾或冲击行情时填写冲突分析数组，无冲突填 []；
- confidence 请按独立胜率概率诚实打分（50~95），严禁套用固定示例数字；
- playbook ∈ {"trend_continuation", "squeeze_breakout", "shock_continuation", "shock_reclaim_reversal", "wide_range_repricing"}；execution_style ∈ {"market_ioc", "pullback_limit", "post_only_maker"}；portfolio_rank 为正整数优先级，risk_weight_r ∈ [0.25, 1.0]；
- wide_range_repricing 仅限行情中宿主明确给出同方向 range_setup_15m 价位时选用；当 range_setup_15m 显示「无有效收回信号」或方向不匹配时，严禁选择 wide_range_repricing（无 range_setup_15m 的 4H/1H VAL/VAH/VWAP 区间边缘均值回归请改填 shock_reclaim_reversal 或 trend_continuation，否则 WAIT）；
- thesis_card 为可选结构化建仓卡片，用于后续持仓监控识别入场核心假设与失效触发条件；
- position_management.action 只允许: "HOLD" | "CLOSE_MARKET" | "REDUCE_PARTIAL" | "UPDATE_SL" | "UPDATE_TP" | "UPDATE_SL_TP"；严禁微利或持仓未成熟时频繁 CLOSE_MARKET，持仓无推进、结构有效破位，或显著回吐且 1H 动能反转失效时评估 CLOSE_MARKET（confidence ≥ 85.0）；action 为 REDUCE_PARTIAL 时 reduce_pct 填 0.25~0.75、否则填 0.0；action 为 UPDATE_SL 或 UPDATE_SL_TP 时 suggested_sl_price 填目标价格、否则必须填 0.0；action 为 UPDATE_TP 或 UPDATE_SL_TP 时 suggested_tp1_price/suggested_tp2_price 填目标止盈价（分批已发生时只填 tp2）、否则两者必须填 0.0；
- pending_orders_management.action 只允许: "KEEP" | "CANCEL"；挂单已大幅偏离盘口或入场逻辑失效时必须 CANCEL；
- decisions[标的].action 只允许: "BUY_LONG" | "SELL_SHORT" | "WAIT"；action 为 WAIT 时 entry_price/take_profit_price/stop_loss_price 填 0.0；
- decisions **必须覆盖标的池全部标的**；无结论也要显式输出 WAIT 并写明缺什么
  （漏答会被宿主按 fail-closed 兜底为 WAIT，并在看板上标为「未作答」，会污染你的复盘归因）；
- 每个决策的 factor_evidence 必须明确引用具体因子数值（MACD 柱/加速度、RSI、CVD、Taker 买卖比、OBI、VWAP/POC、资金费率与 ΔOI），严禁只写空泛定性词句！"""

# 兼容别名（既有引用/测试面按旧名解析；内容与上面**同一份**，不是第二份副本）。
_SYSTEM_JSON_CONTRACT = READONLY_OUTPUT_SCHEMA
# 代码基座 = 只此一段。其余正文全部来自 JSON（见 _BASE_TEMPLATE_SOURCES）。
SYSTEM_PROMPT = READONLY_OUTPUT_SCHEMA

READONLY_OUTPUT_SCHEMA_EN_TITLE = "Strict JSON Output Contract & Schema Skeleton (JSON Schema)"
READONLY_OUTPUT_SCHEMA_EN = """==== [Strict JSON Output Contract & Schema Skeleton (JSON Schema)] ====
Output a single strictly valid JSON object ONLY. No markdown code fences, prose prefix, or trailing commentary. Follow this exact JSON Schema:

{
  "schema_version": "llm_portfolio_v2",
  "macro_assessment": "Concise <=30-word market macro & liquidity summary",
  "regime_conflicts": [],
  "position_management": [
    {
      "instId": "BTC-USDT-SWAP",
      "action": "HOLD",
      "reduce_pct": 0.0,
      "suggested_sl_price": 0.0,
      "suggested_tp1_price": 0.0,
      "suggested_tp2_price": 0.0,
      "confidence": 0.0,
      "reason": "Concise position management rationale"
    }
  ],
  "pending_orders_management": [
    {
      "ordId": "pending-order-id",
      "instId": "BTC-USDT-SWAP",
      "action": "KEEP",
      "reason": "Concise rationale to keep or cancel"
    }
  ],
  "decisions": {
    "BTC-USDT-SWAP": {
      "action": "BUY_LONG",
      "playbook": "trend_continuation",
      "portfolio_rank": 1,
      "risk_weight_r": 0.75,
      "execution_style": "pullback_limit",
      "confidence": 74.0,
      "leverage": 3,
      "margin_usdt": 100.0,
      "entry_price": 79500.0,
      "take_profit_price": 83000.0,
      "stop_loss_price": 77800.0,
      "summary_reason": "4H uptrend pullback limit long at VWAP support",
      "market_structure": "4H bullish impulse, 1H EMA pullback holding support",
      "factor_evidence": "1H MACD_hist=45.2 accel=+12.8, RSI=61.5, CVD=+6.8M, OBI=+28.5%, VWAP +0.44%, funding=0.0036%, R:R=2.5",
      "volume_and_oi": "Pullback contraction with net spot/taker absorption",
      "evidence_refs": [],
      "thesis_card": {
        "setup_type": "PULLBACK_CONTINUATION",
        "thesis": "4H bullish continuation pullback absorbing above VWAP value area",
        "invalidation_condition": "1H close below EMA55 with net CVD outflow or 4H flip BEAR",
        "expected_horizon_hours": 12
      }
    }
  }
}

Field Audit Rules:
- schema_version must be "llm_portfolio_v2". Cover EVERY instrument in the pool inside decisions (output explicit WAIT with missing/blocking reason when not trading).
- position_management.action: "HOLD" | "CLOSE_MARKET" | "REDUCE_PARTIAL" | "UPDATE_SL" | "UPDATE_TP" | "UPDATE_SL_TP".
- pending_orders_management.action: "KEEP" | "CANCEL".
- decisions[symbol].action: "BUY_LONG" | "SELL_SHORT" | "WAIT" (0.0 for prices when WAIT).
- playbook in {"trend_continuation", "squeeze_breakout", "shock_continuation", "shock_reclaim_reversal", "wide_range_repricing"}; execution_style in {"market_ioc", "pullback_limit", "post_only_maker"}.
- Only use wide_range_repricing when the host explicitly supplies a same-direction closed range_setup_15m reclaim signal; when range_setup_15m has no valid reclaim or points the opposite direction, NEVER output wide_range_repricing (for 4H/1H VAL/VAH/VWAP range-edge mean reversion without range_setup_15m, use shock_reclaim_reversal or trend_continuation, or WAIT)."""


