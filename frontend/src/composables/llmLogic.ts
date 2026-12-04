/** LLM 配置页无状态纯逻辑函数集（由 useLlmConfig 消费） */

/** 推理档位下拉项。`label` 由调用方通过 `labelOf` 注入（保持 i18n 在组件层）。 */
export interface EffortOption {
  value: string
  label: string
}

const BASE_EFFORTS = ['high', 'medium', 'low', 'minimal', 'none', 'auto'] as const

const EXTREME_EFFORTS = ['max', 'xhigh'] as const
const EFFORT_KEY: Record<string, string> = {
  high: 'admin.llm.effortHigh',
  medium: 'admin.llm.effortMedium',
  low: 'admin.llm.effortLow',
  minimal: 'admin.llm.effortMinimal',
  none: 'admin.llm.effortNone',
  auto: 'admin.llm.effortAuto',
  max: 'admin.llm.effortMax',
  xhigh: 'admin.llm.effortXhigh',
}

/** 判断模型是否支持极致推理档位（max / xhigh）。 */
export function supportsExtremeEffort(modelId: string | null | undefined): boolean {
  const mid = (modelId || '').toLowerCase()
  return (
    mid.includes('gpt-6') ||
    mid.includes('gpt-5') ||
    mid.includes('o3') ||
    mid.includes('o4') ||
    mid.includes('ultra') ||
    mid.includes('max')
  )
}

/** 返回模型可选推理档位列表（需覆盖后端 STANDARD_REASONING_EFFORTS 全集以便回显）。 */
export function effortOptions(
  modelId: string | null | undefined,
  labelOf: (key: string) => string,
): EffortOption[] {
  const options: EffortOption[] = BASE_EFFORTS.map((value) => ({
    value,
    label: labelOf(EFFORT_KEY[value]),
  }))
  if (supportsExtremeEffort(modelId)) {
    options.unshift(
      ...EXTREME_EFFORTS.map((value) => ({ value, label: labelOf(EFFORT_KEY[value]) })),
    )
  }
  return options
}

/** id 为空时由 name 派生：trim → 小写 → 非 `[a-z0-9_-]` 换 `_`。 */
export function providerIdFromName(name: string | null | undefined): string {
  return String(name ?? '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]/g, '_')
}

/** 供应商列表按关键词过滤（无关键词时返回原数组引用）。 */
export function filterProviders(providers: any[] | null | undefined, query: string): any[] {
  if (!providers) return []
  const q = (query || '').trim().toLowerCase()
  if (!q) return providers
  return providers.filter(
    (p: any) =>
      p.name.toLowerCase().includes(q) ||
      (p.type && p.type.toLowerCase().includes(q)) ||
      (p.group && p.group.toLowerCase().includes(q)) ||
      (p.id && p.id.toLowerCase().includes(q)),
  )
}

/** 远端模型列表按关键词过滤（id / name，大小写无关）。 */
export function filterRemoteModels(models: any[] | null | undefined, query: string): any[] {
  if (!models) return []
  const q = (query || '').trim().toLowerCase()
  if (!q) return models
  return models.filter(
    (m: any) =>
      m.id.toLowerCase().includes(q) || (m.name && m.name.toLowerCase().includes(q)),
  )
}

/** 备用模型候选 = 全部模型**排除**当前主模型。 */
export function fallbackOptionsFor(cfg: any): any[] {
  return (cfg?.models || []).filter((m: any) => m.id !== cfg?.active_model_id)
}

/** 模型显示名：`名称 · 供应商`（无供应商时只显示名称；查不到时原样返回 id）。 */
export function modelDisplayName(models: any[] | null | undefined, id: string): string {
  const m = (models || []).find((x: any) => x.id === id)
  if (!m) return id
  return `${m.name || m.id}${m.provider_name ? ` · ${m.provider_name}` : ''}`
}

/** 原地切换数组元素存在性，保证 Vue 响应式追踪数组变更。 */
export function toggleInArray(arr: any[], value: any): any[] {
  const idx = arr.indexOf(value)
  if (idx > -1) arr.splice(idx, 1)
  else arr.push(value)
  return arr
}

/** 交换 `idx` 与 `idx + dir` 两个位置（越界则原样返回）。 */
export function moveInArray(arr: any[], idx: number, dir: -1 | 1): any[] {
  const target = idx + dir
  if (target < 0 || target >= arr.length) return arr
  ;[arr[idx], arr[target]] = [arr[target], arr[idx]]
  return arr
}

/** api_format 切换后的目标路径与 `response_api` 开关。 */
export interface ApiFormatEffect {
  apiPath: string
  responseApiEnabled: boolean
}

const DEFAULT_PATH: Record<string, string> = {
  claude_messages: '/messages',
  openai_responses: '/responses',
  openai_chat: '/chat/completions',
}

/** 切换 api_format 时仅覆盖默认或空的 api_path，保留用户自定义路径。 */
export function apiFormatEffect(format: string, currentPath: string | null | undefined): ApiFormatEffect {
  const known = Object.values(DEFAULT_PATH)
  const path = currentPath || ''
  const isStandardOrEmpty = !path || known.includes(path)
  const target = DEFAULT_PATH[format]
  return {
    apiPath: isStandardOrEmpty && target ? target : path,
    responseApiEnabled: format === 'openai_responses',
  }
}

/** 将远端模型装配为后端收录 payload。 */
export function buildRemoteModelPayload(
  m: any,
  provider: any,
  /** i18n 取值函数 */
  t: (key: string) => string,
): Record<string, any> {
  return {
    id: m.id,
    name: m.name || m.id,
    provider_id: provider.id,
    provider_name: provider.name,
    base_url: provider.base_url,
    api_format: m.api_format || provider.api_format || 'openai_chat',
    reasoning_type: m.reasoning_type || 'auto',
    reasoning_effort: m.default_effort || 'high',
    capabilities: m.capabilities || ['chat'],
    context_length: m.context_length,
    description: m.description ? m.description.slice(0, 100) : t('admin.llm.remoteAutoCollected'),
  }
}

/** 激活模型的 payload。 */
export function buildActivatePayload(
  modelId: string,
  providerId: string,
  reasoningEffort: string,
): Record<string, any> {
  return { model_id: modelId, provider_id: providerId, reasoning_effort: reasoningEffort }
}

/** 删除供应商时关联模型数量的确认提示。 */
export function providerDeleteCascadeHint(
  provider: any,
  t: (key: string, fallback?: string, params?: Record<string, string | number>) => string,
): string {
  const n = provider?.models_count ?? provider?.models?.length ?? 0
  return n > 0 ? t('admin.llm.cascadeModelsDeleted', undefined, { n }) : ''
}
