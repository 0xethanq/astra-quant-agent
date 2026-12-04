/** K 线价格线 Overlay 描述符构造与范围扩展纯函数（canvas 不解析 CSS var()，textColor 由调用方解析传入） */

import type { TpLevel } from './chartLiveLevels'

/** 一条价格线的建线描述；字段名与图表库 `createOverlay` 的入参一致。 */
export interface PriceLineOverlay {
  name: 'priceLine'
  paneId: 'candle_pane'
  points: Array<{ value: number }>
  styles: {
    line: {
      style: 'solid' | 'dashed'
      dashedValue?: number[]
      size: number
      color: string
    }
    text: {
      size: number
      color: string
      backgroundColor: string
    }
  }
  extendData: string
}

const LONG_COLOR = '#10B981'
const SHORT_COLOR = '#F43F5E'
const LINE_SIZE = 1.5
const TEXT_SIZE = 11

export interface EntryOverlayInput {
  price: number
  isLong: boolean
  /** 解析后的文字色（组件传 `tok('--ink-1')`） */
  textColor: string
  /** 界面语言是否英文 */
  isEn: boolean
}

/** 入场价线：实线，颜色随多空。 */
export function buildEntryOverlay(input: EntryOverlayInput): PriceLineOverlay {
  const { price, isLong, textColor, isEn } = input
  const color = isLong ? LONG_COLOR : SHORT_COLOR
  return {
    name: 'priceLine',
    paneId: 'candle_pane',
    points: [{ value: price }],
    styles: {
      line: { style: 'solid', size: LINE_SIZE, color },
      text: { size: TEXT_SIZE, color: textColor, backgroundColor: color },
    },
    extendData: isLong
      ? (isEn ? 'Entry Long' : '多头入场')
      : (isEn ? 'Entry Short' : '空头入场'),
  }
}

export interface SlOverlayInput {
  price: number
  /** `computeRiskReward(...).riskPct` */
  riskPct: number
  textColor: string
  isEn: boolean
  /** 是否为移动保本/锁利状态（SL 已优于 Entry） */
  isLockProfit?: boolean
  /** 相对开仓成本的真实百分比变动（含正负） */
  slDiffPct?: number
}

/** 止损价线：虚线，锁利为绿色，风险为警戒红色。 */
export function buildSlOverlay(input: SlOverlayInput): PriceLineOverlay {
  const { price, riskPct, textColor, isEn, isLockProfit, slDiffPct } = input
  const isLock = !!isLockProfit

  let badgeText = ''
  if (isLock) {
    const diff = Math.abs(slDiffPct ?? riskPct)
    if (diff >= 0.1) {
      badgeText = isEn ? `Lock +${diff.toFixed(1)}%` : `锁利 +${diff.toFixed(1)}%`
    } else {
      badgeText = isEn ? 'Breakeven' : '保本'
    }
  } else {
    const diff = Math.abs(slDiffPct ?? riskPct)
    badgeText = `▼ ${isEn ? 'SL' : '止损SL'} -${diff.toFixed(1)}%`
  }

  return {
    name: 'priceLine',
    paneId: 'candle_pane',
    points: [{ value: price }],
    styles: {
      line: {
        style: 'dashed',
        dashedValue: [6, 4],
        size: LINE_SIZE,
        color: SHORT_COLOR,
      },
      text: { size: TEXT_SIZE, color: textColor, backgroundColor: SHORT_COLOR },
    },
    extendData: badgeText,
  }
}

export interface TpOverlayInput {
  price: number
  /** 相对开仓成本的百分比距离（`TpLevel.pct`） */
  pct: number
  /** 图签后缀：`TP`（未分批）/ `TP1` / `TP2`（分批挂单） */
  label: 'TP' | 'TP1' | 'TP2'
  textColor: string
  isEn: boolean
}

/** 止盈价线：虚线，固定 reward 色。分批止盈时同一形态复制多档，仅图签后缀不同。 */
export function buildTpOverlay(input: TpOverlayInput): PriceLineOverlay {
  const { price, pct, label, textColor, isEn } = input
  return {
    name: 'priceLine',
    paneId: 'candle_pane',
    points: [{ value: price }],
    styles: {
      line: {
        style: 'dashed',
        dashedValue: [6, 4],
        size: LINE_SIZE,
        color: LONG_COLOR,
      },
      text: { size: TEXT_SIZE, color: textColor, backgroundColor: LONG_COLOR },
    },
    extendData: `▲ ${isEn ? label : `止盈${label}`} +${pct.toFixed(1)}%`,
  }
}

/** 按当前持仓/挂单状态规划入场、止损及各档止盈价格线描述符。 */
export function planPriceLines(input: {
  entryPx: number
  slPx: number
  /** 全部止盈档位（`deriveLiveTakeProfits` 的结果；空数组 = 未设止盈） */
  tpLevels: TpLevel[]
  hasPosOrOrder: boolean
  isLong: boolean
  riskPct: number
  textColor: string
  isEn: boolean
  isLockProfit?: boolean
  slDiffPct?: number
}): { entry?: PriceLineOverlay; sl?: PriceLineOverlay; tps: PriceLineOverlay[] } {
  const { entryPx, slPx, tpLevels, hasPosOrOrder, isLong,
          riskPct, textColor, isEn, isLockProfit, slDiffPct } = input
  const plan: { entry?: PriceLineOverlay; sl?: PriceLineOverlay; tps: PriceLineOverlay[] } = { tps: [] }

  if (hasPosOrOrder && entryPx > 0) {
    plan.entry = buildEntryOverlay({ price: entryPx, isLong, textColor, isEn })
  }
  if (slPx > 0) {
    plan.sl = buildSlOverlay({ price: slPx, riskPct, textColor, isEn, isLockProfit, slDiffPct })
  }
  for (const lv of tpLevels) {
    if (lv.price > 0) {
      plan.tps.push(buildTpOverlay({ price: lv.price, pct: lv.pct, label: lv.label, textColor, isEn }))
    }
  }
  return plan
}

/**
 * 将仓位价格线纳入价格轴可视范围（仅扩展不收缩，避免远离现价的 TP/SL 被裁在画布外）。
 */
export function expandRangeToLevels<T extends { realFrom: number; realTo: number }>(
  defaultRange: T,
  levels: number[],
): T {
  const valid = levels.filter((p) => Number.isFinite(p) && p > 0)
  if (valid.length === 0) return defaultRange

  const lo = Math.min(defaultRange.realFrom, ...valid)
  const hi = Math.max(defaultRange.realTo, ...valid)
  if (lo === defaultRange.realFrom && hi === defaultRange.realTo) return defaultRange

  return { ...defaultRange, realFrom: lo, realTo: hi }
}

