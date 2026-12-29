import type { DashboardResponse } from '../types/dashboard'

export function lastAccountSuccess(data: DashboardResponse | null): string | undefined {
  return data?.data_health?.last_success_at || (data?.account?.total_eq != null ? data.timestamp : undefined)
}

export function dashboardNotice(data: DashboardResponse | null) {
  const status = String(data?.data_health?.status ?? '').toUpperCase()
  // A fallback can be NOT_READY even when the last successful balance was zero.
  const hasSnapshot = data?.is_stale || data?.account?.total_eq != null || !!data?.data_health?.last_success_at
  if (status === 'NOT_READY') return hasSnapshot ? 'credentials' : 'setup'
  if (status === 'OFFLINE') return hasSnapshot ? 'stale' : 'offline'
  if (status === 'STALE' || data?.is_stale) return 'stale'
  return null
}
