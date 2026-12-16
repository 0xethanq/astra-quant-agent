import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useI18n } from '../composables/useI18n'
import { allAdminItems } from '../config/nav'
import { editionState } from '../config/edition'
import { syncAnalyticsForRoute } from '../utils/analytics'

/**
 * 路由表：path 与后端钉扎路由严格一致（SEO/CF 缓存/test_docs_images_route）。
 * 前台 6 条 path 全部映射 DashboardLayout，meta.tab 区分视图。
 */
const routes: RouteRecordRaw[] = [
  { path: '/', name: 'dashboard-home', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'trading' } },
  { path: '/trading', name: 'dashboard-trading', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'trading' } },
  { path: '/factors', name: 'dashboard-factors', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'factors' } },
  { path: '/news', name: 'dashboard-news', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'news' } },
  { path: '/lab', name: 'dashboard-lab', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'lab' } },
  { path: '/history', name: 'dashboard-history', component: () => import('../layouts/DashboardLayout.vue'), meta: { isPublic: true, tab: 'history' } },
  { path: '/docs', name: 'docs', component: () => import('../views/docs/DocsView.vue'), meta: { isPublic: true } },
  { path: '/doc', redirect: '/docs' },
  {
    path: '/admin',
    component: () => import('../layouts/AdminLayout.vue'),
    meta: { requiresAuth: true, isPublic: false },
    children: [
      { path: '', redirect: '/admin/agent' },
      { path: 'agent', name: 'admin-agent', component: () => import('../views/admin/AgentConsolePage.vue') },
      { path: 'strategy', name: 'admin-strategy', component: () => import('../views/admin/StrategyCenterPage.vue') },
      { path: 'overview', redirect: '/admin/agent' },
      { path: 'council', redirect: { path: '/admin/strategy', query: { tab: 'council' } } },
      { path: 'promptlib', redirect: { path: '/admin/strategy', query: { tab: 'prompt' } } },
      { path: 'evolution', redirect: { path: '/admin/strategy', query: { tab: 'evolution' } } },
      { path: 'risk', redirect: { path: '/admin/strategy', query: { tab: 'risk' } } },
      { path: 'gateway', redirect: { path: '/admin/strategy', query: { tab: 'schedule' } } },
      { path: 'agents', redirect: '/admin/agent' },
      { path: 'decision-plugins', redirect: '/admin/agent' },
      { path: 'interceptors', redirect: '/admin/agent' },
      { path: 'plugins', redirect: '/admin/agent' },
      { path: 'security', name: 'admin-security', component: () => import('../views/admin/SecurityPage.vue') },
      { path: 'symbols', redirect: '/admin/security' },
      { path: 'manual-trade', redirect: '/admin/security' },
      { path: 'llm', name: 'admin-llm', component: () => import('../views/admin/LlmPage.vue') },
      { path: 'notify', name: 'admin-notify', component: () => import('../views/admin/NotifyPage.vue') },
      { path: 'decisions', name: 'admin-decisions', component: () => import('../views/admin/DecisionsPage.vue') },
      { path: 'logs', redirect: '/admin/decisions' },
      { path: 'audit', redirect: { path: '/admin/decisions', query: { tab: 'audit' } } },
      { path: 'backup', name: 'admin-backup', component: () => import('../views/admin/BackupPage.vue') },
      { path: 'backups', redirect: '/admin/backup' },
      { path: 'adminsys', redirect: { path: '/admin/backup', query: { tab: 'adminsys' } } },
      { path: 'accounts', redirect: { path: '/admin/backup', query: { tab: 'adminsys' } } },
      { path: 'policy', redirect: { path: '/admin/backup', query: { tab: 'policy' } } },
      { path: 'about', redirect: { path: '/admin/backup', query: { tab: 'version' } } },
    ],
  },
  {
    path: '/admin/login',
    name: 'admin-login',
    component: () => import('../views/admin/LoginPage.vue'),
    meta: { isPublic: true },
  },
  {
    path: '/login',
    redirect: '/admin/login',
  },
  // 404 兜底路由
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
  const auth = useAuthStore()
  if (to.meta.requiresAuth && !auth.isAuthenticated) {
    // Try restore & validate session before entering protected admin views
    await auth.restoreSession()
    if (!auth.isAuthenticated) {
      return { name: 'admin-login' }
    }
  }
  // Redirect logged-in users away from login page
  if (to.name === 'admin-login' && auth.isAuthenticated) {
    return { name: 'admin-agent' }
  }
})

interface PublicRouteSeoMeta {
  title: string
  description: string
  image: string
}

interface PublicRouteSeoConfig {
  seoKey: 'home' | 'factors' | 'news' | 'lab' | 'history' | 'docs'
  image: string
}

/* SEO 标题与描述：与后端 SSR 元数据及 sitemap.xml 保持一致，后台 noindex */
const PUBLIC_ROUTE_SEO: Record<string, PublicRouteSeoConfig> = {
  '/': { seoKey: 'home', image: '/images/dashboard_preview.png' },
  '/factors': { seoKey: 'factors', image: '/images/v920_decisions.png' },
  '/news': { seoKey: 'news', image: '/images/v920_news.png' },
  '/lab': { seoKey: 'lab', image: '/images/v920_review.png' },
  '/history': { seoKey: 'history', image: '/images/v920_ledger.png' },
  '/docs': { seoKey: 'docs', image: '/images/v920_cot_drawer.png' },
}

function upsertMeta(attr: 'name' | 'property', key: string, content: string) {
  let el = document.querySelector(`meta[${attr}="${key}"]`) as HTMLMetaElement | null
  if (!el) {
    el = document.createElement('meta')
    el.setAttribute(attr, key)
    document.head.appendChild(el)
  }
  el.content = content
}

function upsertCanonical(href: string) {
  let link = document.querySelector('link[rel="canonical"]') as HTMLLinkElement | null
  if (!link) {
    link = document.createElement('link')
    link.rel = 'canonical'
    document.head.appendChild(link)
  }
  link.href = href
}

export function updateDocumentTitle(to = router.currentRoute.value) {
  const { t, locale } = useI18n()
  let title = 'AstraQuant'
  let isNoIndex = false
  let seoMeta: PublicRouteSeoMeta | null = null
  const path = to.path.replace(/\/+$/, '') || '/'
  const canonPath = path === '/trading' ? '/' : path

  if (to.name === 'not-found') {
    isNoIndex = true
    const notFoundText = t('common.notFound.title') || 'Page not found'
    title = to.path.startsWith('/admin')
      ? `${notFoundText} · ${t('nav.actions.console')} · AstraQuant`
      : `${notFoundText} · AstraQuant`
  } else if (to.path === '/admin/login' || to.name === 'admin-login') {
    isNoIndex = true
    title = `${t('admin.login.submit')} · ${t('nav.actions.console')} · AstraQuant`
  } else if (to.path.startsWith('/admin')) {
    isNoIndex = true
    const hit = allAdminItems.find((item) => item.path === to.path || item.key === to.name)
    const pageName = hit ? t(hit.labelKey) : ''
    title = pageName
      ? `${pageName} · ${t('nav.actions.console')} · AstraQuant`
      : `${t('nav.actions.console')} · AstraQuant`
  } else {
    const matched = PUBLIC_ROUTE_SEO[canonPath]
    if (matched) {
      const venue = editionState.display_name || 'OKX'
      seoMeta = {
        title: t(`nav.seo.${matched.seoKey}.title`, undefined, { venue }),
        description: t(`nav.seo.${matched.seoKey}.description`, undefined, { venue }),
        image: matched.image,
      }
      title = seoMeta.title
    }
  }

  document.title = title

  upsertMeta(
    'name',
    'robots',
    isNoIndex
      ? 'noindex, nofollow, noarchive'
      : 'index, follow, max-image-preview:large, max-snippet:-1, max-video-preview:-1',
  )

  if (isNoIndex) {
    document.querySelector('link[rel="canonical"]')?.remove()
  } else if (seoMeta) {
    const origin = window.location.origin
    const canonicalUrl = `${origin}${canonPath}`
    const imageUrl = `${origin}${seoMeta.image}`
    upsertCanonical(canonicalUrl)
    upsertMeta('name', 'description', seoMeta.description)
    upsertMeta('property', 'og:title', title)
    upsertMeta('property', 'og:description', seoMeta.description)
    upsertMeta('property', 'og:url', canonicalUrl)
    upsertMeta('property', 'og:image', imageUrl)
    upsertMeta('property', 'og:locale', locale.value === 'zh-CN' ? 'zh_CN' : 'en_US')
    upsertMeta('name', 'twitter:title', title)
    upsertMeta('name', 'twitter:description', seoMeta.description)
    upsertMeta('name', 'twitter:url', canonicalUrl)
    upsertMeta('name', 'twitter:image', imageUrl)
  }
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
