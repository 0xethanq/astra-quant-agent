import { ref } from 'vue'
import { useApi } from '../../../composables/useApi'
import { useAuthStore } from '../../../stores/auth'
import { useI18n } from '../../../composables/useI18n'

export function useInsights() {
  const { api, loading } = useApi()
  const { t } = useI18n()
  const auth = useAuthStore()
  const error = ref('')
  const label = (key: string) => t(`admin.insights.${key}`, key)
  async function call(path: string, body?: unknown, method = body ? 'POST' : 'GET') {
    error.value = ''
    try {
      return await api('/api/v1/admin/insights/' + path, { method, body: JSON.stringify(body) })
    } catch (e) {
      const msg = e instanceof Error ? e.message : ''
      error.value = /^[a-z_]+$/.test(msg) ? label(msg) : msg || label('failed')
      return null
    }
  }
  return { auth, call, loading, label, error }
}
