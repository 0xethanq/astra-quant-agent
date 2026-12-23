import type { RouteRecordRaw } from 'vue-router'

/**
 * Canonical public routes — strictly aligned with backend SEO, sitemap, and SPA shell routes.
 */
export const publicRoutes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'dashboard-home',
    component: () => import('../layouts/DashboardLayout.vue'),
    meta: { isPublic: true, tab: 'home' },
  },
  {
    path: '/decisions',
    name: 'dashboard-decisions',
    component: () => import('../layouts/DashboardLayout.vue'),
    meta: { isPublic: true, tab: 'decisions' },
  },
  {
    path: '/news',
    name: 'dashboard-news',
    component: () => import('../layouts/DashboardLayout.vue'),
    meta: { isPublic: true, tab: 'news' },
  },
  {
    path: '/review',
    name: 'dashboard-review',
    component: () => import('../layouts/DashboardLayout.vue'),
    meta: { isPublic: true, tab: 'review' },
  },
  {
    path: '/ledger',
    name: 'dashboard-ledger',
    component: () => import('../layouts/DashboardLayout.vue'),
    meta: { isPublic: true, tab: 'ledger' },
  },
  {
    path: '/docs',
    name: 'docs',
    component: () => import('../views/docs/DocsView.vue'),
    meta: { isPublic: true },
  },
]
