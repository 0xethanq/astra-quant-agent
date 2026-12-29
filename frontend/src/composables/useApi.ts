/** 后台 API 请求封装（底层委托 api/http.ts 的 http()，新代码优先使用 useResource） */
import { ref } from 'vue'
import { http, type HttpRequestOptions } from '../api/http'

export function useApi() {
  // 实例级 loading/error 仅作兼容保留（多请求并发会互相覆盖，请用 useResource）
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function api<T = any>(path: string, options: HttpRequestOptions = {}): Promise<T> {
    loading.value = true
    error.value = null
    try {
      return await http<T>(path, options)
    } catch (e: any) {
      error.value = e?.message || String(e)
      throw e
    } finally {
      loading.value = false
    }
  }

  return { loading, error, api }
}
