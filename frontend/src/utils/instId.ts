/** instId 格式工具：标的 ID ↔ 短名的唯一换算入口
 *  支持 OKX (`-USDT-SWAP`)、Gate (`_USDT`)、Binance (`USDT`) 永续格式。 */
import { editionState } from '../config/edition'

/** "BTC-USDT-SWAP" / "BTC_USDT" / "BTCUSDT" → "BTC" */
export function symOf(instId: string | undefined | null): string {
  if (!instId) return ''
  const up = instId.toUpperCase()
  if (up.endsWith('-USDT-SWAP')) return up.slice(0, -'-USDT-SWAP'.length)
  if (up.endsWith('_USDT')) return up.slice(0, -'_USDT'.length)
  if (up.endsWith('-USDT')) return up.slice(0, -'-USDT'.length)
  if (up.endsWith('USDT') && up.length > 4) return up.slice(0, -'USDT'.length)
  return up
}

/** "BTC" → 对应专版合约代码（已是完整格式则原样返回） */
export function instIdOf(sym: string): string {
  const up = (sym || '').toUpperCase()
  if (!up || up.includes('-') || up.includes('_') || (up.endsWith('USDT') && up.length > 4)) {
    return up
  }
  return up + (editionState.symbol_suffix || '-USDT-SWAP')
}

/** 展示用交易对名："BTC" → "BTC/USDT" */
export function pairLabel(sym: string): string {
  const base = symOf(sym) || (sym || '').toUpperCase()
  return base.includes('/') ? base : `${base}/USDT`
}
