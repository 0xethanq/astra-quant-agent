import { createApp } from 'vue'
import { createPinia } from 'pinia'
import router from './router'
import './styles/index.css'
import App from './App.vue'
import {
  useI18n,
  ensureLocaleNamespaces,
  requiredLocaleNamespacesForPath,
} from './composables/useI18n'
import { markBootStage } from './utils/perf'

const app = createApp(App)

app.config.errorHandler = (err, _instance, info) => {
  console.error('[AstraQuant Global Error]', err, info)
}

if (typeof window !== 'undefined') {
  window.addEventListener('unhandledrejection', (event) => {
    console.error('[AstraQuant Unhandled Rejection]', event.reason)
  })
  window.addEventListener('vite:preloadError', (event) => {
    event.preventDefault()
    try {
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
      }
    } catch {
      window.location.reload()
    }
  })
}

app.use(createPinia())
const activeLocale = useI18n().initLocale()
const initialPath = typeof window !== 'undefined' ? window.location.pathname : '/'
const i18nReady = ensureLocaleNamespaces(requiredLocaleNamespacesForPath(initialPath), activeLocale)
  .then(() => markBootStage('i18n-ready'))
  .catch((err) => {
    console.error('[AstraQuant i18n preload error]', err)
  })

app.use(router)

void Promise.all([i18nReady, router.isReady()]).then(() => {
  app.mount('#app')
  markBootStage('app-mounted')
})
