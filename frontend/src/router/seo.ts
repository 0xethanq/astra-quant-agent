import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { useI18n } from '../composables/useI18n'
import { allAdminItems } from '../config/nav'
import { editionState } from '../config/edition'

interface PublicRouteSeoMeta {
  title: string
  description: string
  image: string
}

interface PublicRouteSeoConfig {
  seoKey: 'home' | 'decisions' | 'news' | 'review' | 'ledger' | 'docs'
  image: string
}

/* SEO titles & descriptions — aligned with backend seo.py and sitemap.xml; admin is noindex */
const PUBLIC_ROUTE_SEO: Record<string, PublicRouteSeoConfig> = {
  '/': { seoKey: 'home', image: '/images/dashboard_preview.png' },
  '/decisions': { seoKey: 'decisions', image: '/images/v920_decisions.png' },
  '/news': { seoKey: 'news', image: '/images/v920_news.png' },
  '/review': { seoKey: 'review', image: '/images/v920_review.png' },
  '/ledger': { seoKey: 'ledger', image: '/images/v920_ledger.png' },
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

export function updateDocumentTitle(to: RouteLocationNormalizedLoaded) {
  const { t, locale } = useI18n()
  let title = 'AstraQuant'
  let isNoIndex = false
  let seoMeta: PublicRouteSeoMeta | null = null
  const canonPath = to.path.replace(/\/+$/, '') || '/'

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
    const navKey = (to.meta?.navKey as string) || (to.name as string)
    const hit = allAdminItems.find((item) => item.key === navKey || item.path === to.path)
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
