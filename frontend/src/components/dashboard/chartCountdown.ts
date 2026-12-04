/** K 线周期收线倒计时计算（入参使用北京时间时分秒） */

/** 支持周期倒计时的周期集合；其余走"距今日结束"分支。 */
export const COUNTDOWN_PERIODS = ['15m', '1H', '4H'] as const

export interface Hms {
  /** 北京时间小时 0–23 */
  hr: number
  /** 分钟 0–59 */
  min: number
  /** 秒 0–59 */
  sec: number
}

/** 距本根 K 线收线的剩余秒数（不小于 0）。 */
export function remainingSeconds(period: string, hms: Hms): number {
  const { hr = 0, min = 0, sec = 0 } = hms
  let remainSec: number
  if (period === '15m') {
    remainSec = (15 - (min % 15)) * 60 - sec
  } else if (period === '1H') {
    remainSec = (60 - min) * 60 - sec
  } else if (period === '4H') {
    remainSec = (4 - (hr % 4)) * 3600 - min * 60 - sec
  } else {
    remainSec = 86400 - (hr * 3600 + min * 60 + sec)
  }
  return Math.max(0, remainSec)
}

/** 剩余秒数格式化为累计 MM:SS（分钟不取模，>= 60m 时保留总分钟数） */
export function formatCountdown(remainSec: number): string {
  const totalMinutes = Math.floor(remainSec / 60)
  const s = remainSec % 60
  return `${String(totalMinutes).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

/** 一步到位：周期 + 此刻北京时间时分秒 → `MM:SS`。 */
export function countdownLabel(period: string, hms: Hms): string {
  return formatCountdown(remainingSeconds(period, hms))
}
