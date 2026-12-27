export const maxima = { quantity_pct:25, price_bps:500, fee_cents:1000, daily_count:20, daily_fee:25, failures:3 }
export type Limits = typeof maxima
type Snapshot = {
  limits:Limits, streak:number, stopped:number|null, usage:{count:number, fee:string}
}

export function changedLimits(before:Limits, after:Limits) {
  return (Object.keys(maxima) as (keyof Limits)[]).filter(key => before[key] !== after[key])
}

export function impact(snapshot:Snapshot, draft:Limits) {
  const warnings:string[] = []
  if (snapshot.stopped === null && draft.failures <= snapshot.streak) warnings.push('riskWillStop')
  if (draft.daily_count <= snapshot.usage.count) warnings.push('riskCountFull')
  // The cap is a whole USDT amount. Keep the fractional digits as supplied by the ledger.
  const [whole, fraction=''] = snapshot.usage.fee.split('.')
  if (BigInt(whole) > BigInt(draft.daily_fee) ||
      (BigInt(whole) === BigInt(draft.daily_fee) && /[1-9]/.test(fraction))) warnings.push('riskFeeOver')
  else if (BigInt(whole) === BigInt(draft.daily_fee)) warnings.push('riskFeeZero')
  return warnings
}
