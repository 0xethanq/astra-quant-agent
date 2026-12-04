/** K 线指标目录配置表（主图叠加与独立副图，保持 defaultParams 缺省语义） */

/** 主图叠加指标 (Overlay on Main Candle Pane) */
export interface IndicatorOption {
  key: string
  name: string
  label: string
  color: string
  defaultParams?: any[]
  isSub: boolean
}

/** 主图叠加指标：全部挂在 candle_pane 上，可多指标叠加共存 */
export const mainIndicators: IndicatorOption[] = [
  { key: 'VWAP', name: 'VWAP', label: 'VWAP', color: 'var(--chart-vwap)', isSub: false },
  { key: 'MA', name: 'MA', label: 'MA', color: 'var(--chart-ma)', defaultParams: [5, 10, 20], isSub: false },
  { key: 'EMA', name: 'EMA', label: 'EMA', color: 'var(--chart-ema)', defaultParams: [12, 26, 50], isSub: false },
  { key: 'BOLL', name: 'BOLL', label: 'BOLL', color: 'var(--chart-boll)', defaultParams: [20, 2], isSub: false },
  { key: 'SAR', name: 'SAR', label: 'SAR', color: 'var(--chart-sar)', isSub: false },
]

/** 副图独立窗格指标 (Sub Panes) */
export const subIndicators: IndicatorOption[] = [
  { key: 'VOL', name: 'VOL', label: 'VOL', color: 'var(--chart-vol)', isSub: true },
  { key: 'MACD', name: 'MACD', label: 'MACD', color: 'var(--chart-macd)', defaultParams: [12, 26, 9], isSub: true },
  { key: 'RSI', name: 'RSI', label: 'RSI', color: 'var(--chart-rsi)', defaultParams: [6, 12, 24], isSub: true },
  { key: 'KDJ', name: 'KDJ', label: 'KDJ', color: 'var(--chart-kdj)', defaultParams: [9, 3, 3], isSub: true },
  { key: 'OBV', name: 'OBV', label: 'OBV', color: 'var(--chart-obv)', isSub: true },
  { key: 'WR', name: 'WR', label: 'WR', color: 'var(--chart-wr)', defaultParams: [14], isSub: true },
]

/** 默认激活指标：默认开启 VOL 与 VWAP */
export const DEFAULT_ACTIVE_INDICATORS: Record<string, boolean> = {
  VWAP: true,
  VOL: true,
  MA: false,
  EMA: false,
  BOLL: false,
  SAR: false,
  MACD: false,
  RSI: false,
  KDJ: false,
  OBV: false,
  WR: false,
}

/** 目录里所有指标的 key（主图 + 副图），供一致性校验使用。 */
export function allIndicatorKeys(): string[] {
  return [...mainIndicators, ...subIndicators].map((ind) => ind.key)
}
