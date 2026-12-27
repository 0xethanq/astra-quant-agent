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

type Order = {exchange_id:string, symbol:string, quantity:string|null, filled?:string|null, fee?:string|null, state?:string, requested?:string|null}
type Status = 'equal' | 'different' | 'unknown'
type Check = {local:string|null, actual:string|null, delta:string|null, status:Status}
type Trade = {id:string, size:string, price:string, fee:string|null, currency:string, points?:string|null, at?:number|null}
export type FillReport = {
  exchange_id?:string, count:number, duplicates:number, fees:string, status:Status, complete:boolean, pending:boolean, inconsistent_size:boolean,
  checks:Record<'quantity'|'average'|'fee',Check>, details:Trade[], checked_ms?:number,
  position?:{local:string[], current:Record<string,string>, status:Status}|null
}

function calculate(rows: unknown, order: Order) {
  if (!Array.isArray(rows) || !rows.length || rows.length > 2000 || !order.exchange_id) throw Error('invalid')
  const details: Trade[] = []
  const seen = new Map<string,string>()
  const fees = new Map<string,bigint>()
  let quantity = 0n, value = 0n
  for (const row of rows) {
    const {orderId, symbol, price, size, fee, currency} = row
    const tradeId = row.tradeId?.trim()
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
    details.push({id:tradeId,price,size,fee,currency})
    quantity += qty
    value += px * qty
    fees.set(currency,(fees.get(currency) ?? 0n) + cost)
  }
  const summary = {
    count: seen.size, duplicates: rows.length - seen.size,
    average: format((value + quantity / 2n) / quantity), quantity: format(quantity),
    matches: order.quantity !== null && decimal(order.quantity) === quantity,
    fees: [...fees].sort().map(([currency,fee]) => format(fee) + ' ' + currency).join(' / '),
  }
  return {summary, details, fees}
}

export function compareFills(rows:unknown, order:Order) {
  return calculate(rows, order).summary
}

function check(local:string|null|undefined, actual:string|null, zeroUnknown = false):Check {
  if (local == null || (zeroUnknown && !decimal(local))) local = null
  const delta = local !== null && actual !== null ? decimal(actual) - decimal(local) : null
  return { local, actual, delta:delta === null ? null : format(delta),
    status:delta === null ? 'unknown' : delta ? 'different' : 'equal' }
}

export function compareLocalFills(rows:unknown, order:Order):FillReport {
  const {summary,details,fees} = calculate(rows, order)
  const checks = {
    quantity:check(order.quantity,summary.quantity),
    average:check(order.filled,summary.average,true),
    fee:check(order.fee,fees.size === 1 && fees.has('USDT') ? format(fees.get('USDT')!) : null,true),
  }
  const states = Object.values(checks).map(c => c.status)
  const terminal = ['filled','canceled','rejected'].includes(order.state ?? '')
  const requested = order.requested ? decimal(order.requested) : 0n
  const total = decimal(summary.quantity)
  const inconsistent_size = order.state === 'rejected' || (requested > 0n &&
    (total > requested || (order.state === 'filled' && total !== requested)))
  const status = inconsistent_size || states.includes('different') ? 'different'
    : !terminal || states.includes('unknown') ? 'unknown' : 'equal'
  return {...summary, status, complete:true, checks, details, pending:!terminal, inconsistent_size}
}
