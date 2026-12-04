/** 安全页（SecurityPage）纯状态派生逻辑（未知状态一律 fail-closed 不报绿） */

/** i18n 取值函数（与 `useI18n().t` 同形；测试里传替身即可）。 */
export type TFn = (path: string, fallback?: string, params?: Record<string, string | number>) => string

export interface VenueLike {
  has_api_key?: boolean
  execution_open?: boolean
  testnet?: boolean
}

export interface MxLike {
  venues?: Record<string, VenueLike | undefined>
  health?: { venues?: Record<string, { ok?: unknown[]; failed?: Record<string, unknown> | unknown[]; unknown?: unknown[]; total?: number; avg_ms?: number; testnet?: boolean }> }
}

/** OKX 是否已连通：**两个条件都要**（READY 且 mode_configured 为真）。 */
export function deriveOkxLinked(runtime: any): boolean {
  return runtime?.status === 'READY' && runtime?.mode_configured === true
}

/**
 * 交易所健康度摘要列表：缺 `health.venues` 返回 null，total 优先取池容量，`unknown > 0` 不视作全绿。
 */
export function deriveMxHealthChips(mx: MxLike | null | undefined) {
  const venues = mx?.health?.venues
  if (!venues) return null
  return Object.entries(venues).map(([name, v]: [string, any]) => {
    const ok = (v.ok || []).length
    const failed = Array.isArray(v.failed) ? v.failed.length : Object.keys(v.failed || {}).length
    const unknown = (v.unknown || []).length
    const total = typeof v.total === 'number' && v.total > 0 ? v.total : ok + failed
    return {
      name,
      ok,
      failed,
      unknown,
      total,
      avg_ms: v.avg_ms || 0,
      testnet: !!v.testnet,
      allOk: unknown === 0 && total > 0 && ok === total,
    }
  })
}

/** OKX 资金档位文字（三态：live / demo / 其它一律 unknown）。 */
export function okxEnvText(okxEnvironment: unknown, t: TFn): string {
  const env = String(okxEnvironment || '')
  return env === 'live' ? t('admin.security.envLive') : env === 'demo' ? t('admin.security.envDemoOkx') : t('admin.security.envUnknown')
}

/** 环境徽章文字：空值兜底 `DEMO`（不是空串）。 */
export function envBadge(env: string | null | undefined): string {
  return (env || 'demo').toUpperCase()
}
