import { onBeforeUnmount, ref } from 'vue'
import { http } from '../../../api/http'
import { useAuthStore } from '../../../stores/auth'
import { useI18n } from '../../../composables/useI18n'

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === 'AbortError'
}

export function useInsights() {
  const { t } = useI18n()
  const auth = useAuthStore()
  const loading = ref(false)
  const error = ref('')
  const label = (key: string) => t(`admin.insights.${key}`, key)

  let activeGetController: AbortController | null = null
  let activeGetSeq = 0
  let inFlightMutations = 0

  function syncLoading() {
    loading.value = activeGetController !== null || inFlightMutations > 0
  }

  function abortPendingGet() {
    if (activeGetController) {
      activeGetController.abort()
      activeGetController = null
    }
  }

  onBeforeUnmount(() => {
    abortPendingGet()
  })

  async function call<T = any>(
    path: string,
    body?: unknown,
    method = body !== undefined ? 'POST' : 'GET',
  ): Promise<T | null> {
    const upper = method.toUpperCase()
    const isRead = upper === 'GET'
    const reqSeq = isRead ? ++activeGetSeq : 0
    let controller: AbortController | null = null

    if (isRead) {
      abortPendingGet()
      controller = new AbortController()
      activeGetController = controller
    } else {
      inFlightMutations++
    }
    error.value = ''
    syncLoading()

    try {
      const init: RequestInit = { method: upper }
      if (body !== undefined) {
        init.body = JSON.stringify(body)
      }
      if (controller) {
        init.signal = controller.signal
      }
      const data = await http<T>('/api/v1/admin/insights/' + path, init)
      if (isRead && reqSeq !== activeGetSeq) {
        return null
      }
      return data
    } catch (e) {
      if (isRead && (isAbortError(e) || reqSeq !== activeGetSeq)) {
        return null
      }
      const msg = e instanceof Error ? e.message : ''
      error.value = /^[a-z_]+$/.test(msg) ? label(msg) : msg || label('failed')
      return null
    } finally {
      if (isRead) {
        if (activeGetController === controller) {
          activeGetController = null
        }
      } else {
        inFlightMutations = Math.max(0, inFlightMutations - 1)
      }
      syncLoading()
    }
  }

  return { auth, call, loading, label, error }
}
