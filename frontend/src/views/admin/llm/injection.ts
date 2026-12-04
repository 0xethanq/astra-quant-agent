import type { InjectionKey } from 'vue'
import { inject } from 'vue'
import type { useLlmConfig } from '../../../composables/useLlmConfig'

/** LlmPage 的状态与动作集合（就是 composable 的返回值） */
export type LlmCtx = ReturnType<typeof useLlmConfig>

/**
 * LlmPage 使用 provide/inject 共享同一份状态实例（子组件禁止直接调用 useLlmConfig() 以免状态隔离）。
 */
export const LLM_KEY: InjectionKey<LlmCtx> = Symbol('astra.llmCtx')

export function useLlmCtx(): LlmCtx {
  const ctx = inject(LLM_KEY)
  if (!ctx) {
    throw new Error('useLlmCtx() 必须在 <LlmPage> 内使用：父页需 provide(LLM_KEY, useLlmConfig())')
  }
  return ctx
}
