import type { LocationQuery, RouteRecordRaw } from 'vue-router'

function stripTabQuery(query: LocationQuery) {
  const next = { ...query }
  delete next.tab
  return next
}

function redirectOldDecisions(to: { query: LocationQuery }) {
  const tab = String(Array.isArray(to.query.tab) ? to.query.tab[0] : to.query.tab || '').toLowerCase()
  const query = stripTabQuery(to.query)
  if (tab === 'errors' || tab === 'error') return { path: '/admin/logs/errors', query }
  if (tab === 'audit') return { path: '/admin/logs/audit', query }
  if (tab === 'logs' || tab === 'stream') return { path: '/admin/logs', query }
  return { path: '/admin/logs/decisions', query }
}

function redirectOldBackup(to: { query: LocationQuery }) {
  const tab = String(Array.isArray(to.query.tab) ? to.query.tab[0] : to.query.tab || '').toLowerCase()
  const query = stripTabQuery(to.query)
  if (tab === 'policy') return { path: '/admin/system/policy', query }
  if (tab === 'adminsys' || tab === 'accounts') return { path: '/admin/system/accounts', query }
  if (tab === 'version' || tab === 'about') return { path: '/admin/system/version', query }
  return { path: '/admin/system', query }
}

function redirectOldSecurity(to: { query: LocationQuery }) {
  const tab = String(Array.isArray(to.query.tab) ? to.query.tab[0] : to.query.tab || '').toLowerCase()
  const query = stripTabQuery(to.query)
  if (tab === 'pool') return { path: '/admin/account/pool', query }
  if (tab === 'emergency') return { path: '/admin/account/emergency', query }
  return { path: '/admin/account', query }
}

/**
 * Single-hop redirects for legacy public paths (mirrors backend 308 redirects).
 */
export const legacyPublicRedirects: RouteRecordRaw[] = [
  { path: '/trading', redirect: (to) => ({ path: '/', query: to.query, hash: to.hash }) },
  { path: '/factors', redirect: (to) => ({ path: '/decisions', query: to.query, hash: to.hash }) },
  { path: '/lab', redirect: (to) => ({ path: '/review', query: to.query, hash: to.hash }) },
  { path: '/history', redirect: (to) => ({ path: '/ledger', query: to.query, hash: to.hash }) },
  { path: '/doc', redirect: (to) => ({ path: '/docs', query: to.query, hash: to.hash }) },
  { path: '/login', redirect: (to) => ({ path: '/admin/login', query: to.query }) },
]

/**
 * Flat 1-hop legacy redirects kept for recent admin paths only.
 * Ancient retired aliases (plugins/interceptors/decision-plugins/agents/symbols/manual-trade/backups) were removed.
 */
export const adminLegacyRedirects: RouteRecordRaw[] = [
  // Canonicalize explicit default sub-paths back to their parent URL
  { path: 'strategy/workbench', redirect: '/admin/strategy' },
  { path: 'logs/stream', redirect: '/admin/logs' },
  { path: 'account/venues', redirect: '/admin/account' },
  { path: 'system/backup', redirect: '/admin/system' },

  // Recent admin path redirects (1 hop straight to canonical destination)
  { path: 'overview', redirect: '/admin/agent' },
  { path: 'risk', redirect: '/admin/strategy/risk' },
  { path: 'council', redirect: '/admin/strategy/council' },
  { path: 'promptlib', redirect: '/admin/strategy/prompt' },
  { path: 'evolution', redirect: '/admin/strategy/evolution' },
  { path: 'gateway', redirect: '/admin/strategy/schedule' },
  { path: 'decisions', redirect: redirectOldDecisions },
  { path: 'audit', redirect: '/admin/logs/audit' },
  { path: 'security', redirect: redirectOldSecurity },
  { path: 'backup', redirect: redirectOldBackup },
  { path: 'adminsys', redirect: '/admin/system/accounts' },
  { path: 'accounts', redirect: '/admin/system/accounts' },
  { path: 'policy', redirect: '/admin/system/policy' },
  { path: 'about', redirect: '/admin/system/version' },
]
