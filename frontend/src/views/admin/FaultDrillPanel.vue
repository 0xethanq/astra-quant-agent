<script setup lang="ts">
import { computed, ref } from 'vue'
import { Play, ShieldAlert } from 'lucide-vue-next'
import { useApi } from '../../composables/useApi'
import { useI18n } from '../../composables/useI18n'
import { useResource } from '../../composables/useResource'
import { useTimezone } from '../../composables/useTimezone'
import { fmtDateTime } from '../../utils/format'

interface DrillScenarioMeta {
  id: string
  category: string
  invariant: string
}

interface DrillResultItem {
  id: string
  category: string
  invariant: string
  passed: boolean
  duration_ms: number
  error_type?: string
}

interface DrillReport {
  offline_isolated: boolean
  live_state_touched: boolean
  finished_at_ms: number
  duration_ms: number
  total: number
  passed: number
  failed: number
  status: 'passed' | 'failed'
  results: DrillResultItem[]
}

interface DrillStatusPayload {
  scenarios: DrillScenarioMeta[]
  latest: DrillReport | null
}

defineProps<{ canRun?: boolean }>()

const { t } = useI18n()
const { activeTz } = useTimezone()
const { api } = useApi()
const label = (key: string) => t(`admin.drills.${key}`)

const running = ref(false)
const runError = ref(false)

const { data, loading, error, reload } = useResource<DrillStatusPayload>('/api/v1/admin/system/fault-drills', {
  immediate: true,
  transform: (raw: DrillStatusPayload) => {
    if (!raw || !Array.isArray(raw.scenarios)) throw new Error(label('failed'))
    return raw
  },
  onError: () => { data.value = undefined },
})

const latestById = computed(() => {
  const map = new Map<string, DrillResultItem>()
  for (const row of data.value?.latest?.results ?? []) map.set(row.id, row)
  return map
})

async function runAll() {
  if (running.value) return
  running.value = true
  runError.value = false
  try {
    const report = await api<DrillReport>('/api/v1/admin/system/fault-drills/run', {
      method: 'POST',
      body: JSON.stringify({}),
    })
    if (data.value) data.value = { ...data.value, latest: report }
    else void reload()
  } catch {
    runError.value = true
  } finally {
    running.value = false
  }
}
</script>

<template>
  <section class="card drill-card" :aria-label="label('title')" :aria-busy="loading || running">
    <header class="card-head">
      <h2 class="card-title"><ShieldAlert :size="14" />{{ label('title') }}</h2>
      <div class="drill-actions">
        <span
          v-if="data?.latest"
          class="badge mono"
          :class="data.latest.status === 'passed' ? 'badge-up' : 'badge-down'"
        >
          {{ label(data.latest.status === 'passed' ? 'passed' : 'partialFail') }}
        </span>
        <button
          v-if="canRun"
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="running || loading"
          @click="runAll"
        >
          <Play :size="12" />
          <span>{{ running ? label('running') : label('runAll') }}</span>
        </button>
      </div>
    </header>

    <p class="drill-sub">{{ label('subtitle') }}</p>
    <p v-if="error || runError" class="drill-warn" role="alert">{{ label('failed') }}</p>
    <p v-else-if="running" class="drill-sub" role="status">{{ label('running') }}</p>
    <template v-else-if="data">
      <p v-if="data.latest" class="drill-meta mono num" role="status">
        {{ t('admin.drills.summary', undefined, { passed: data.latest.passed, total: data.latest.total, ms: data.latest.duration_ms }) }}
        · {{ label('lastRun') }} {{ fmtDateTime(data.latest.finished_at_ms, activeTz) }}
      </p>
      <p v-else class="drill-sub" role="status">{{ label('neverRun') }}</p>

      <div class="drill-table-wrap">
        <table class="table" :aria-label="label('tableLabel')">
          <thead>
            <tr>
              <th scope="col">{{ label('colScenario') }}</th>
              <th scope="col">{{ label('colCategory') }}</th>
              <th scope="col">{{ label('colResult') }}</th>
              <th scope="col">{{ label('colDuration') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="sc in data.scenarios" :key="sc.id">
              <td>{{ label('scenarios.' + sc.id) }}</td>
              <td class="mono">{{ label('categories.' + sc.category) }}</td>
              <td>
                <span
                  v-if="latestById.has(sc.id)"
                  class="badge mono"
                  :class="latestById.get(sc.id)?.passed ? 'badge-up' : 'badge-down'"
                >
                  {{ label(latestById.get(sc.id)?.passed ? 'passTag' : 'failTag') }}
                </span>
                <span v-else class="badge mono">{{ label('pendingTag') }}</span>
              </td>
              <td class="mono num">
                {{ latestById.has(sc.id) ? `${latestById.get(sc.id)?.duration_ms ?? 0} ms` : '—' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>

<style scoped>
.drill-card { display: grid; gap: 12px; }
.drill-actions { display: flex; align-items: center; gap: 8px; }
.drill-sub, .drill-meta, .drill-warn { margin: 0; font-size: var(--text-xs); }
.drill-sub { color: var(--ds-color-text-description); }
.drill-meta { color: var(--ds-color-text-secondary); }
.drill-warn { color: var(--warn); }
.drill-table-wrap { overflow-x: auto; }
</style>
