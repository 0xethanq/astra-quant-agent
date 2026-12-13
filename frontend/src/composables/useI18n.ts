import { ref, computed } from 'vue'
// 显式保留 /index 后缀以兼容 Node 测试的 TS 加载器
import { zhCN } from '../locales/zh/index'
import { enUS } from '../locales/en/index'

export type LocaleType = 'zh-CN' | 'en-US'

const LOCALE_KEY = 'astra_locale'

/** 界面语言选项（各语言保留自身母语名称以便跨语言切换） */
export const LOCALE_OPTIONS: { value: LocaleType; label: string }[] = [
  { value: 'zh-CN', label: '中文' },
  { value: 'en-US', label: 'English' },
]

type Dict = Record<string, any>

const messages: Record<LocaleType, Dict> = {
  'zh-CN': zhCN as Dict,
  'en-US': enUS as Dict,
}

let currentLocaleRaw = ref<LocaleType>('en-US')
let initialized = false

export function useI18n() {
  const currentLocale = currentLocaleRaw

  function applyLocale(locale: LocaleType) {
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

  function toggleLocale() {
    applyLocale(currentLocale.value === 'zh-CN' ? 'en-US' : 'zh-CN')
  }

  function initLocale() {
    if (initialized) return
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

    applyLocale(preferred)
  }

  /**
   * Safe nested key getter with {placeholder} interpolation:
   *   t('common.confirmPhraseHint', undefined, { phrase: 'DELETE' })
   * 缺失键回退链：当前语言 → zh-CN → fallback → 键路径
   */
  function t(path: string, fallback?: string, params?: Record<string, string | number>): string {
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
  }
}
