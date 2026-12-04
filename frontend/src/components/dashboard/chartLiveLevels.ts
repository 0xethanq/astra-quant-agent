/**
 * K 线展示用入场价、方向及止损/止盈档位推导。
 * 注：`deriveLiveStopLoss` / `deriveLiveTakeProfit` 中 `??` 会保留显式 `0` 以截断持仓层并回退到挂单层；
 * `deriveLiveEntry` 使用 `||` 对假值回退到现价。
 */

/** 展示用入场价：持仓成本 → 挂单价 → 当前价（`||` 语义，假值即回退）。 */
export function deriveLiveEntry(input: { position: any; order: any; price: number }): number {
  const { position, order, price } = input
  if (position) return Number(position.avgPx || price)
  if (order) return Number(order.px || price)
  return price
}

/** 展示用方向：持仓方向优先；挂单看 `sell`/`空` 关键字；都没有则按多头。 */
export function deriveLiveSide(input: { position: any; order: any }): 'long' | 'short' {
  const { position, order } = input
  if (position) return position.side === 'short' ? 'short' : 'long'
  if (order) {
    const s = String(order.side || order.side_raw || '').toLowerCase()
    return s.includes('sell') || s.includes('空') ? 'short' : 'long'
  }
  return 'long'
}

/** 展示用止损价：持仓四级回退 → 挂单价；`> 0` 才算数，否则 0（表示"未设"）。 */
export function deriveLiveStopLoss(input: { position: any; order: any }): number {
  const { position, order } = input
  if (position) {
    const s = Number(
      position.displayStop ??
      position.exchangeSl ??
      position.slTriggerPx ??
      position.trailingSl ??
      0
    )
    if (s > 0) return s
  }
  if (order) {
    const s = Number(order.sl_px ?? 0)
    if (s > 0) return s
  }
  return 0
}

/** 展示用止盈价：持仓三级回退 → 挂单价；`> 0` 才算数，否则 0（表示"未设"）。 */
export function deriveLiveTakeProfit(input: { position: any; order: any }): number {
  const { position, order } = input
  if (position) {
    const tp = Number(
      position.displayTakeProfit ??
      position.exchangeTp ??
      position.tpTriggerPx ??
      0
    )
    if (tp > 0) return tp
  }
  if (order) {
    const tp = Number(order.tp_px ?? 0)
    if (tp > 0) return tp
  }
  return 0
}

/** K 线上的一个止盈档位（含图签文案与相对开仓成本的百分比）。 */
export interface TpLevel {
  price: number
  /** 相对开仓成本的百分比距离（与 `computeRiskReward().rewardPct` 同口径）。 */
  pct: number
  /** 图签后缀：单档为 `TP`，分批为 `TP1` / `TP2`。 */
  label: 'TP' | 'TP1' | 'TP2'
}

/** 推导分批止盈全档位（TP1 scaleOutTp + TP2 finalPx，同价时合并为单档） */
export function deriveLiveTakeProfits(input: {
  position: any
  order: any
  /** 展示用开仓成本（`deriveLiveEntry` 的结果） */
  entry: number
  side: 'long' | 'short'
}): TpLevel[] {
  const { position, order, entry, side } = input
  const pctOf = (price: number): number => {
    if (!(entry > 0)) return 0
    const dist = side === 'long' ? price - entry : entry - price
    return (Math.max(0, dist) / entry) * 100
  }

  const finalPx = deriveLiveTakeProfit({ position, order })
  const firstPx = Number(position?.scaleOutTp ?? 0)
  const hasFirst = firstPx > 0 && firstPx !== finalPx

  const levels: TpLevel[] = []
  if (hasFirst) levels.push({ price: firstPx, pct: pctOf(firstPx), label: 'TP1' })
  if (finalPx > 0) levels.push({ price: finalPx, pct: pctOf(finalPx), label: hasFirst ? 'TP2' : 'TP' })
  return levels
}
