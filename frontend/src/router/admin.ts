import type { RouteRecordRaw } from 'vue-router'
import { adminLegacyRedirects } from './redirects'

const StrategyCenterPage = () => import('../views/admin/StrategyCenterPage.vue')
const DecisionsPage = () => import('../views/admin/DecisionsPage.vue')
const SecurityPage = () => import('../views/admin/SecurityPage.vue')
const BackupPage = () => import('../views/admin/BackupPage.vue')

/**
 * Admin console routes (7 top-level sidebar sections; container pages use clean nested paths).
 * Parent paths render their default sub-view directly without an extra redirect hop.
 */
export const adminRoute: RouteRecordRaw = {
  path: '/admin',
  component: () => import('../layouts/AdminLayout.vue'),
  meta: { requiresAuth: true, isPublic: false },
  children: [
    { path: '', redirect: '/admin/agent' },
    {
      path: 'agent',
      name: 'admin-agent',
      component: () => import('../views/admin/AgentConsolePage.vue'),
      meta: { navKey: 'admin-agent' },
    },
    {
      path: 'strategy',
      name: 'admin-strategy',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'overview' },
    },
    {
      path: 'strategy/suites',
      name: 'admin-strategy-suites',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'suites' },
    },
    {
      path: 'strategy/research',
      name: 'admin-strategy-research',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'research' },
    },
    {
      path: 'strategy/publish',
      name: 'admin-strategy-publish',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'publish' },
    },
    {
      path: 'strategy/settings',
      name: 'admin-strategy-settings',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'risk' },
    },
    {
      path: 'strategy/factors',
      name: 'admin-strategy-factors',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'factors' },
    },
    {
      path: 'strategy/plaza',
      name: 'admin-strategy-plaza',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'suites' },
    },
    {
      path: 'strategy/risk',
      name: 'admin-strategy-risk',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'risk' },
    },
    {
      path: 'strategy/council',
      name: 'admin-strategy-council',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'council' },
    },
    {
      path: 'strategy/prompt',
      name: 'admin-strategy-prompt',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'prompt' },
    },
    {
      path: 'strategy/evolution',
      name: 'admin-strategy-evolution',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'evolution' },
    },
    {
      path: 'strategy/schedule',
      name: 'admin-strategy-schedule',
      component: StrategyCenterPage,
      meta: { navKey: 'admin-strategy', tab: 'settings', subTab: 'schedule' },
    },
    {
      path: 'logs',
      name: 'admin-logs',
      component: DecisionsPage,
      meta: { navKey: 'admin-logs', tab: 'logs' },
    },
    {
      path: 'logs/errors',
      name: 'admin-logs-errors',
      component: DecisionsPage,
      meta: { navKey: 'admin-logs', tab: 'errors' },
    },
    {
      path: 'logs/decisions',
      name: 'admin-logs-decisions',
      component: DecisionsPage,
      meta: { navKey: 'admin-logs', tab: 'decisions' },
    },
    {
      path: 'logs/trades',
      name: 'admin-logs-trades',
      component: DecisionsPage,
      meta: { navKey: 'admin-logs', tab: 'trades' },
    },
    {
      path: 'logs/audit',
      name: 'admin-logs-audit',
      component: DecisionsPage,
      meta: { navKey: 'admin-logs', tab: 'audit' },
    },
    {
      path: 'account',
      name: 'admin-account',
      component: SecurityPage,
      meta: { navKey: 'admin-account', tab: 'venues' },
    },
    {
      path: 'account/pool',
      name: 'admin-account-pool',
      component: SecurityPage,
      meta: { navKey: 'admin-account', tab: 'pool' },
    },
    {
      path: 'account/emergency',
      name: 'admin-account-emergency',
      component: SecurityPage,
      meta: { navKey: 'admin-account', tab: 'emergency' },
    },
    {
      path: 'llm',
      name: 'admin-llm',
      component: () => import('../views/admin/LlmPage.vue'),
      meta: { navKey: 'admin-llm' },
    },
    {
      path: 'notify',
      name: 'admin-notify',
      component: () => import('../views/admin/NotifyPage.vue'),
      meta: { navKey: 'admin-notify' },
    },
    {
      path: 'system',
      name: 'admin-system',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'backup' },
    },
    {
      path: 'system/health',
      name: 'admin-system-health',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'health' },
    },
    {
      path: 'system/incidents',
      name: 'admin-system-incidents',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'incidents' },
    },
    {
      path: 'system/policy',
      name: 'admin-system-policy',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'policy' },
    },
    {
      path: 'system/accounts',
      name: 'admin-system-accounts',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'adminsys' },
    },
    {
      path: 'system/version',
      name: 'admin-system-version',
      component: BackupPage,
      meta: { navKey: 'admin-system', tab: 'version' },
    },
    ...adminLegacyRedirects,
  ],
}

export const loginRoute: RouteRecordRaw = {
  path: '/admin/login',
  name: 'admin-login',
  component: () => import('../views/admin/LoginPage.vue'),
  meta: { isPublic: true },
}
