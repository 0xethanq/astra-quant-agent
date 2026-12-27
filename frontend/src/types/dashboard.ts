export interface AccountSummary {
  total_eq: number
  avail_eq: number
  /** 数据快照所属资金环境（demo / live），供 KpiRibbon 单所回落校验 */
  environment?: string
  cash_bal?: number
  upl?: number
  pos_upl_total?: number
  margin_usage_pct?: number
  risk_level?: string
  initial_capital?: number
  cum_net_pnl?: number
  cum_realized_pnl?: number
  cum_roi_pct?: number
  cum_total_fees?: number
}

export interface PositionItem {
  instId: string
  name: string
  side: 'long' | 'short'
  posSide?: string
  pos: string
  lever: string
  margin: string
  margin_usdt?: number
  notional_usdt?: number
  avgPx: string
  last: string
  markPx?: number | string
  upl: string
  uplRatio: string
  roi_pct?: number
  liqPx?: string | number
  bePx?: string | number
  trailingSl?: number
  exchangeSl?: number
  exchangeTp?: number
  displayStop?: number
  displayTakeProfit?: number
  cloud_oco_verified?: boolean
  protectionStatus?: string
  protectionCoveragePct?: number
  /** 保护腿触发价类型（mark / last / index；'unknown' 表示已挂单但未上报；null 表示无该腿） */
  protectionSlTriggerPxType?: string | null
  protectionTpTriggerPxType?: string | null
  slTriggerPx?: number | string
  tpTriggerPx?: number | string
  stageDesc?: string
  scaleOutPhase?: number
  scaleOutTp?: number | string
  strategyTag?: string
  venue?: string
  environment?: string
  account_mode?: string
  /** Playbook / thesis metadata surfaced by the trading engine (optional). */
  entry_playbook?: string
  playbook?: string
  thesis_card?: { setup_type?: string; invalidation_condition?: string; [key: string]: unknown }
  invalidation_rule?: string
}

export interface PendingOrderItem {
  ordId: string
  instId: string
  name: string
  inst?: string
  side: 'buy' | 'sell'
  side_raw?: string
  posSide: 'long' | 'short'
  px: string
  sz: string
  state: string
  cTime: string
  time?: string
  sl_px?: number
  tp_px?: number
  tpTriggerPx?: string
  slTriggerPx?: string
  lever?: string
  venue?: string
  environment?: string
  account_mode?: string
  margin_usdt?: number
  notional_usdt?: number
}

export interface InstrumentFactor {
  instId: string
  name: string
  type: string
  price: number
  chg24h: number
  high24h: number
  low24h: number
  vol24h: number
  rsi: number
  macd_hist: number
  action?: string
  confidence?: number
  leverage?: number
  margin_usdt?: number
  entry_price?: number
  take_profit_price?: number
  stop_loss_price?: number
  risk_reward_ratio?: string
  reason?: string
  /** 区分模型裁决('model')与未出现在响应里的默认观望('omitted')，展示层严禁混淆 */
  decision_source?: 'model' | 'omitted'
  gate_blocked?: boolean
  gate_reason?: string
  model_reason?: string
  fundingRate?: number
  oiUsd?: number
  lsRatio?: number
  market_regime?: string
  atr_pct?: number
  adx_1h?: number
  /** 数值缺失时为 null/undefined，枚举缺失为 "--"，展示层按未知渲染不得填 0 */
  momentum?: {
    macd_hist_1h?: number | null
    macd_accel_1h?: number | null
    /** 占现价百分比的归一化 MACD（避免低价币两位小数显示为 0.00） */
    macd_hist_pct_1h?: number | null
    macd_accel_pct_1h?: number | null
    macd_momentum_state?: string
    macd_divergence?: string
    rsi_1h?: number
    rsi_15m?: number
    rsi_zone?: string
  }
  orderflow?: {
    cvd_5m_usd?: number | null
    cvd_1h_usd?: number | null
    taker_buy_sell_ratio?: number | null
    cvd_divergence?: string
  }
  microstructure?: {
    obi_pct?: number | null
    /** 多笔档（numOrders≥3）口径的 OBI；抵消触价档被单笔可撤挂单支配的抖动 */
    obi_robust_pct?: number | null
    /** 两侧多笔档是否足够；false ⇒ 后端打分/信号均**不采信** OBI */
    depth_reliable?: boolean | null
    depth_bias?: string
    bid_ask_depth_ratio?: number | null
    spread_bps?: number | null
  }
  value_area?: {
    vwap_24h?: number | null
    vwap_bias_pct?: number | null
    vah?: number | null
    val?: number | null
    vpvr_poc?: number | null
    value_area_position?: string
    vwap_extreme_band?: string
  }
  derivatives?: {
    funding_rate_pct?: number | null
    next_funding_rate_pct?: number | null
    funding_crowding?: string
    oi_chg_1h_pct?: number | null
    oi_price_quadrant?: string
    elite_divergence?: string
    liquidation_bias?: string
    basis_annualized_pct?: number | null
  }
  smart_money?: {
    weighted_long_pct?: number
    net_flow_usdt?: string
    top_win_rate?: string
  }
  decision?: {
    action: 'BUY_LONG' | 'SELL_SHORT' | 'WAIT'
    confidence: number
    leverage: number
    margin_usdt: number
    entry_price: number
    take_profit_price: number
    stop_loss_price: number
    risk_reward_ratio: string
    summary_reason: string
    /** 裁决来源：model=模型给出，omitted=模型未覆盖该标的 */
    decision_source?: 'model' | 'omitted'
    /** 物理层是否拦下了模型的开仓意图（拦单时 `gate_reason` 有原文） */
    gate_blocked?: boolean
    gate_reason?: string
    /** 模型自己的原话（与展示用 `summary_reason` 区分开） */
    model_reason?: string
  }
  thought_process?: {
    market_structure?: string
    factor_evidence?: string
    volume_and_oi?: string
    risk_reward_evaluation?: string
  }
  position?: any
}

/**
 * 账户区组合风险行（/api/all 顶层 portfolio_risk）。
 * 任一字段 null/缺失 = 未知，前端显「--」，严禁填假 0。
 */
export interface PortfolioRiskRow {
  /** 该数据所属资金环境（如 demo-trading / live）；缺省不展示比对 */
  environment?: string
  /** configured = 引擎按该总预算硬封顶；uncapped = 未配置（0）→ 引擎不封顶，预算相关字段一律 null */
  budget_mode?: 'configured' | 'uncapped' | null
  total_budget_usdt?: number | null
  /** 仅 uncapped 时给出的**展示参考**（最高持仓数×单标的封顶），绝不当作预算/占用率分母 */
  reference_cap_usdt?: number | null
  reserved_usdt?: number | null
  available_usdt?: number | null
  updated_utc?: string
}

export interface LLMRuntime {
  model: string
  provider_name: string
  reasoning_effort: string
  api_format: string
}

export interface DashboardResponse {
  timestamp: string
  is_stale: boolean
  account: AccountSummary
  positions_summary: {
    total_count: number
    long_count: number
    short_count: number
    items: PositionItem[]
  }
  pending_orders: PendingOrderItem[]
  factors: InstrumentFactor[]
  macro_assessment?: string
  llm_runtime?: LLMRuntime
  logs: string[]
  trades: any[]
  ai_last_prompt?: string
  today_stats?: any
  performance?: any
  news_intelligence?: any[]
  review?: any
  ai_trading_memory_md?: string
  factor_library?: any
  ai_brain_history?: DashboardDecisionCycle[]
  data_health?: any
  state_snapshot?: any
  environment?: 'demo' | 'live'
  /** US-004 · 组合风险占用（预算/已预留/可用余量；未接入时为缺省） */
  portfolio_risk?: PortfolioRiskRow | null
  [key: string]: any
}

export type EntryExecutionStatus = 'unknown' | 'blocked' | 'model_blocked' | 'submitted' | 'submit_unverified'
  | 'pending' | 'partially_filled' | 'filled' | 'canceled' | 'order_unresolved' | 'rejected'

export interface EntryExecution {
  instId: string
  inst: string
  action: string
  confidence: number | null
  status: EntryExecutionStatus
  reason?: string | null
  reason_code?: string
  order_id?: string
  order_type?: string | null
  entry_price?: number | null
  stop_loss?: number | null
  take_profit?: number | null
  checked_at?: number
  filled_size?: string | null
  average_price?: string | null
}

export interface DashboardOpportunity {
  inst: string
  instId: string
  price?: number | null
  action: string
  confidence?: number | null
  leverage?: number | null
  suggested_leverage?: string | null
  council_adopted?: string | null
  margin_usdt?: number | null
  risk_reward_ratio?: string | null
  data_quality?: string | null
  policy_version?: string | null
  decision_source?: 'model' | 'omitted'
  gate_blocked?: boolean
  gate_reason?: string | null
  model_reason?: string | null
  reason?: string | null
  reasoning?: string | null
  entry_price?: number | null
  target_entry_price?: number | null
  stop_loss_price?: number | null
  take_profit_price?: number | null
  scale_out_tp?: number | null
  [key: string]: any
}

export interface DashboardDecisionCycle {
  time: string
  policy_hash?: string
  top_opportunities?: DashboardOpportunity[]
  entry_execution?: EntryExecution[]
  [key: string]: any
}
