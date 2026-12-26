// Decimal strings only. Keep 18 places through multiplication, round once at display.
const unit = 10n ** 18n
function decimal(raw: unknown) {
  if (typeof raw !== 'string' || !/^-?\d{1,24}(?:\.\d{1,18})?$/.test(raw)) throw Error('invalid')
  const [whole, fraction = ''] = raw.replace('-', '').split('.')
  return (BigInt(whole) * unit + BigInt(fraction.padEnd(18,'0'))) * (raw.startsWith('-') ? -1n : 1n)
}
function format(value: bigint): string {
  if (value < 0n) return '-' + format(-value)
  const fraction = String(value % unit).padStart(18,'0').replace(/0+$/, '')
  return String(value / unit) + (fraction ? '.' + fraction : '')
}

export function compareFills(rows: unknown, order: {exchange_id:string, symbol:string, quantity:string|null}) {
  if (!Array.isArray(rows) || !rows.length || rows.length > 2000 || !order.exchange_id) throw Error('invalid')
  const seen = new Map<string,string>()
  const fees = new Map<string,bigint>()
  let quantity = 0n, value = 0n
  for (const row of rows) {
    const {orderId, symbol, tradeId, price, size, fee, currency} = row
    if (orderId !== order.exchange_id || symbol !== order.symbol ||
        typeof tradeId !== 'string' || !tradeId.trim() || typeof currency !== 'string' ||
        !/^[A-Z0-9]{1,16}$/.test(currency)) throw Error('invalid')
    const px = decimal(price), qty = decimal(size), cost = decimal(fee)
    if (px <= 0n || qty <= 0n) throw Error('invalid')
    const signature = [px,qty,cost,currency].join('/')
    if (seen.has(tradeId)) {
      if (seen.get(tradeId) !== signature) throw Error('conflict')
      continue
    }
    seen.set(tradeId,signature)
    quantity += qty
    value += px * qty
    fees.set(currency,(fees.get(currency) ?? 0n) + cost)
  }
  return {
    count: seen.size, duplicates: rows.length - seen.size,
    average: format((value + quantity / 2n) / quantity), quantity: format(quantity),
    matches: order.quantity !== null && decimal(order.quantity) === quantity,
    fees: [...fees].sort().map(([currency,fee]) => format(fee) + ' ' + currency).join(' / '),
  }
}
