/** 行情蜡烛数据拉取与归一化（klinecharts 复用单一 URL 与 KLineData 映射） */

import type { KLineData } from 'klinecharts'

export type { KLineData }

/** 拉取结果：`candles` 是服务端原始数组，`klineList` 是归一后的图表数据。 */
export interface CandleFetchResult {
  /** 服务端原始蜡烛（可能为空数组）。**原样**返回，不做二次加工。 */
  candles: any[]
  /** 归一后的图表数据，与 `candles` 等长同序。 */
  klineList: KLineData[]
  /** 最后一根收盘价的 Number() 值（无数据时为 null，可能为 NaN） */
  lastClose: number | null
}

/** 构造带 `_t` 缓存穿透参数的蜡烛拉取 URL */
export function candlesUrl(instId: string, period: string): string {
  return `/api/v1/market/${instId}/candles?bar=${period}&limit=150&_t=${Date.now()}`
}

/** 将服务端蜡烛列表转换为 KLineData（turnover 使用 vol * close） */
export function toKlineData(candles: any[]): KLineData[] {
  return candles.map((c: any) => ({
    timestamp: c.ts,
    open: c.open,
    high: c.high,
    low: c.low,
    close: c.close,
    volume: c.vol,
    turnover: c.vol * c.close,
  }))
}

/** 拉取并归一化蜡烛数据（不吞 HTTP 或网络异常，由调用方按场景处理） */
export async function fetchCandles(
  instId: string,
  period: string,
  fetchImpl: typeof fetch = fetch,
): Promise<CandleFetchResult> {
  const res = await fetchImpl(candlesUrl(instId, period), { cache: 'no-store' })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  const data = await res.json()
  const candles: any[] = Array.isArray(data?.candles) ? data.candles : []
  if (candles.length === 0) {
    return { candles, klineList: [], lastClose: null }
  }
  const klineList = toKlineData(candles)
  const last = klineList[klineList.length - 1]
  // 保持与调用方一致：直接 Number(last.close)，由调用方决定 NaN 处理
  const lastClose = last ? Number(last.close) : null
  return { candles, klineList, lastClose }
}
