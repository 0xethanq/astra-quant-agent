import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import {
  ensureLocaleNamespaces,
  requiredLocaleNamespacesForPath,
} from '../composables/useI18n'
import { syncAnalyticsForRoute } from '../utils/analytics'
import { publicRoutes } from './public'
import { adminRoute, loginRoute } from './admin'
import { legacyPublicRedirects } from './redirects'
import { sanitizeAdminRedirect } from './authRedirect'
import { updateDocumentTitle as applyDocumentTitle } from './seo'

const routes: RouteRecordRaw[] = [
  ...publicRoutes,
  adminRoute,
  loginRoute,
  ...legacyPublicRedirects,
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('../views/NotFoundView.vue'),
    meta: { isPublic: true },
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior(to) {
    if (to.path === '/docs' && to.hash === '#security_okx') return { el: to.hash }
    return { top: 0 }
  },
})

router.onError((error) => {
  const msg = error?.message || ''
  const isChunkOrModuleError =
    /Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module|Load failed|Unable to preload CSS|Failed to resolve module specifier/i.test(
      msg,
    )
  if (isChunkOrModuleError) {
    const key = 'astra_chunk_reload_lock'
    const attemptsKey = 'astra_chunk_reload_attempts'
    const lastReload = parseInt(sessionStorage.getItem(key) || '0', 10)
    const attempts = parseInt(sessionStorage.getItem(attemptsKey) || '0', 10)
    const now = Date.now()

    if (now - lastReload > 3000 && attempts < 2) {
      sessionStorage.setItem(key, String(now))
      sessionStorage.setItem(attemptsKey, String(attempts + 1))
      const url = new URL(window.location.href)
      url.searchParams.set('_v', String(now))
      window.location.href = url.toString()
    } else {
      sessionStorage.removeItem(attemptsKey)
    }
  }
})

router.beforeEach(async (to) => {
  await ensureLocaleNamespaces(requiredLocaleNamespacesForPath(to.path))
  const auth = useAuthStore()
  if (to.meta.requiresAuth && !auth.isAuthenticated) {
    await auth.restoreSession()
    if (!auth.isAuthenticated) {
      const target = to.fullPath && to.fullPath !== '/admin' ? to.fullPath : ''
      return target
        ? { name: 'admin-login', query: { redirect: target } }
        : { name: 'admin-login' }
    }
  }
  if (to.name === 'admin-login' && auth.isAuthenticated) {
    return sanitizeAdminRedirect(to.query.redirect)
  }
})

export function updateDocumentTitle(to = router.currentRoute.value) {
  applyDocumentTitle(to)
}

router.afterEach((to) => {
  updateDocumentTitle(to)
  syncAnalyticsForRoute(to.path)
  try {
    sessionStorage.removeItem('astra_chunk_reload_attempts')
  } catch {
    // ignore
  }
})

if (typeof window !== 'undefined') {
  window.addEventListener('astra:locale-changed', () => updateDocumentTitle())
  window.addEventListener('astra:edition-changed', () => updateDocumentTitle())
}

export default router
