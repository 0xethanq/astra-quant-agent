import { ref, computed } from 'vue'
// 显式导入轻量公共词条（~4KB/语），保障 store / http.ts / Node 单测组件外同步可用
import { zhCommon } from '../locales/zh/common'
import { enCommon } from '../locales/en/common'

export type LocaleType = 'zh-CN' | 'en-US'
export type LocaleNamespace = 'public' | 'admin' | 'docs'

const LOCALE_KEY = 'astra_locale'

/** 界面语言选项（各语言保留自身母语名称以便跨语言切换） */
export const LOCALE_OPTIONS: { value: LocaleType; label: string }[] = [
  { value: 'zh-CN', label: '中文' },
  { value: 'en-US', label: 'English' },
]

type Dict = Record<string, any>

const messages: Record<LocaleType, Dict> = {
  'zh-CN': { ...(zhCommon as Dict) },
  'en-US': { ...(enCommon as Dict) },
}

const loadedNamespaces: Record<LocaleType, Set<LocaleNamespace>> = {
  'zh-CN': new Set(),
  'en-US': new Set(),
}

const inflightLoads = new Map<string, Promise<void>>()
const activeNamespaces = new Set<LocaleNamespace>()

// 显式保留文件/index 路径后缀，兼顾 Vite 代码分割与 Node 测试 TS 加载器
const NAMESPACE_LOADERS: Record<LocaleType, Record<LocaleNamespace, () => Promise<Dict>>> = {
  'zh-CN': {
    public: () => import('../locales/zh/public').then((m) => m.zhPublic as Dict),
    admin: () => import('../locales/zh/admin/index').then((m) => ({ admin: m.zhAdmin })),
    docs: () => import('../locales/zh/docs').then((m) => ({ docs: m.zhDocs })),
  },
  'en-US': {
    public: () => import('../locales/en/public').then((m) => m.enPublic as Dict),
    admin: () => import('../locales/en/admin/index').then((m) => ({ admin: m.enAdmin })),
    docs: () => import('../locales/en/docs').then((m) => ({ docs: m.enDocs })),
  },
}

const currentLocaleRaw = ref<LocaleType>('en-US')
const dictVersion = ref(0)
let initialized = false
let localeSwitchSeq = 0

export function requiredLocaleNamespacesForPath(pathname: string): LocaleNamespace[] {
  const clean = (pathname || '/').replace(/\/+$/, '') || '/'
  if (clean === '/admin' || clean.startsWith('/admin/')) {
    return ['public', 'admin']
  }
  if (clean === '/docs' || clean.startsWith('/docs/')) {
    return ['public', 'docs']
  }
  return ['public']
}

function loadNamespace(locale: LocaleType, ns: LocaleNamespace): Promise<void> {
  if (loadedNamespaces[locale].has(ns)) return Promise.resolve()
  const key = `${locale}:${ns}`
  const existing = inflightLoads.get(key)
  if (existing) return existing

  const task = NAMESPACE_LOADERS[locale][ns]()
    .then((patch) => {
      Object.assign(messages[locale], patch)
      loadedNamespaces[locale].add(ns)
      dictVersion.value++
    })
    .finally(() => {
      inflightLoads.delete(key)
    })

  inflightLoads.set(key, task)
  return task
}

export async function ensureLocaleNamespaces(
  namespaces: LocaleNamespace[],
  locale: LocaleType = currentLocaleRaw.value,
): Promise<void> {
  const tasks: Promise<void>[] = []
  for (const ns of namespaces) {
    activeNamespaces.add(ns)
    if (!loadedNamespaces[locale].has(ns)) {
      tasks.push(loadNamespace(locale, ns))
    }
  }
  if (tasks.length > 0) {
    await Promise.all(tasks)
  }
}

export function useI18n() {
  const currentLocale = currentLocaleRaw

  function commitLocale(locale: LocaleType) {
    currentLocale.value = locale
    if (typeof document !== 'undefined') {
      document.documentElement.setAttribute('lang', locale)
      try {
        localStorage.setItem(LOCALE_KEY, locale)
      } catch {
        // ignore storage error in private browsing
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new Event('astra:locale-changed'))
      }
    }
  }

  function applyLocale(locale: LocaleType): Promise<void> {
    const missing = [...activeNamespaces].filter((ns) => !loadedNamespaces[locale].has(ns))
    if (missing.length === 0) {
      localeSwitchSeq++
      commitLocale(locale)
      return Promise.resolve()
    }
    const seq = ++localeSwitchSeq
    return ensureLocaleNamespaces(missing, locale).then(() => {
      if (seq === localeSwitchSeq) {
        commitLocale(locale)
      }
    })
  }

  function toggleLocale(): Promise<void> {
    return applyLocale(currentLocale.value === 'zh-CN' ? 'en-US' : 'zh-CN')
  }

  function initLocale(): LocaleType {
    if (initialized) return currentLocale.value
    initialized = true

    let preferred: LocaleType = 'en-US'
    try {
      const urlLang = typeof window !== 'undefined' && window.location?.search
        ? new URLSearchParams(window.location.search).get('lang')?.trim() || ''
        : ''
      if (urlLang && /^zh/i.test(urlLang)) {
        preferred = 'zh-CN'
      } else if (urlLang && /^en/i.test(urlLang)) {
        preferred = 'en-US'
      } else {
        const saved = localStorage.getItem(LOCALE_KEY)
        if (saved === 'zh-CN' || saved === 'en-US') {
          preferred = saved
        } else if (typeof navigator !== 'undefined') {
          const navLang = (navigator.language || '').toLowerCase()
          if (navLang.startsWith('zh')) {
            preferred = 'zh-CN'
          }
        }
      }
    } catch {
      // fallback
    }

    commitLocale(preferred)
    return preferred
  }

  /**
   * Safe nested key getter with {placeholder} interpolation:
   *   t('common.confirmPhraseHint', undefined, { phrase: 'DELETE' })
   * 缺失键回退链：当前语言 → zh-CN（若已加载）→ fallback → 键路径
   */
  function t(path: string, fallback?: string, params?: Record<string, string | number>): string {
    // 追踪异步词典加载版本，确保动态分包落盘后自动重绘
    void dictVersion.value
    const lookup = (dict: Dict): string | null => {
      let curr: any = dict
      for (const p of path.split('.')) {
        if (curr && typeof curr === 'object' && p in curr) curr = curr[p]
        else return null
      }
      return typeof curr === 'string' ? curr : null
    }
    let out = lookup(messages[currentLocale.value]) ?? lookup(messages['zh-CN']) ?? fallback ?? path
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        out = out.replaceAll(`{${k}}`, String(v))
      }
    }
    return out
  }

  /** 取原始值（数组/对象），用于列表型文案 */
  function tm(path: string): any {
    void dictVersion.value
    const lookup = (dict: Dict): any => {
      let curr: any = dict
      for (const p of path.split('.')) {
        if (curr && typeof curr === 'object' && p in curr) curr = curr[p]
        else return undefined
      }
      return curr
    }
    return lookup(messages[currentLocale.value]) ?? lookup(messages['zh-CN'])
  }

  const isEn = computed(() => currentLocale.value === 'en-US')
  const locale = computed(() => currentLocale.value)

  return {
    locale,
    currentLocale,
    LOCALE_OPTIONS,
    isEn,
    t,
    tm,
    setLocale: applyLocale,
    toggleLocale,
    initLocale,
    ensureLocaleNamespaces,
  }
}
