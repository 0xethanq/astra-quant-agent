/** 异步提交动作状态管理（提供 busy 态与错误消息，默认通过 toast 提示失败） */
import { ref, type Ref } from 'vue'
import { useToast } from './useToast'

export interface UseAsyncActionOptions<R> {
  /** 出错时的处理；给了它就不再默认弹 toast */
  onError?: (error: Error) => void
  /** 成功回调（toast.ok 等） */
  onSuccess?: (result: R) => void
  /** 出错时既不弹 toast 也不做别的（仅写 `error`） */
  silent?: boolean
  /** busy 初始值（首屏加载传 true 避免空态闪烁，默认 false） */
  initialBusy?: boolean
}

export interface UseAsyncActionResult<Args extends any[], R> {
  run: (...args: Args) => Promise<R | undefined>
  busy: Ref<boolean>
  error: Ref<string | null>
}

export function useAsyncAction<Args extends any[] = any[], R = any>(
  fn: (...args: Args) => Promise<R>,
  options: UseAsyncActionOptions<R> = {},
): UseAsyncActionResult<Args, R> {
  const toast = useToast()
  const busy = ref(Boolean(options.initialBusy))
  const error = ref<string | null>(null)

  async function run(...args: Args): Promise<R | undefined> {
    busy.value = true
    error.value = null
    try {
      const result = await fn(...args)
      options.onSuccess?.(result)
      return result
    } catch (e: any) {
      const err = e instanceof Error ? e : new Error(String(e))
      const message = err.message || String(e)
      error.value = message
      if (options.onError) options.onError(err)
      else if (!options.silent) toast.err(message)
      return undefined
    } finally {
      busy.value = false
    }
  }

  return { run, busy, error }
}
