<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  Activity, ArrowUpRight, Bot, ChartNoAxesCombined, CircleCheck, CircleHelp,
  CirclePause, Gauge, HeartPulse, RefreshCw, Server, ShieldCheck, TriangleAlert, Wallet,
} from 'lucide-vue-next'
import { useI18n } from '../../composables/useI18n'
import { useResource } from '../../composables/useResource'
import { useTimezone } from '../../composables/useTimezone'
import { fmtDateTime } from '../../utils/format'

const areas = {
  market: { icon: ChartNoAxesCombined, path: '/admin/logs/errors' },
  account: { icon: Wallet, path: '/admin/account' },
  ai: { icon: Bot, path: '/admin/llm' },
  execution: { icon: Activity, path: '/admin/logs/trades' },
  risk: { icon: Gauge, path: '/admin/system/incidents' },
  protection: { icon: ShieldCheck, path: '/admin/account/emergency' },
  system: { icon: Server, path: '/admin/logs/errors' },
  cost: { icon: Gauge, path: '/admin/llm' },
}
const icons = {
  healthy: CircleCheck, critical: TriangleAlert, blocked: CirclePause, degraded: HeartPulse, unknown: CircleHelp,
}
type State = keyof typeof icons
type Metric = number | string | boolean | null
interface Check {
  area: keyof typeof areas
  state: State
  reason: string
  metrics: Record<string, Metric>
}
interface Snapshot {
  state: State
  generated_at_ms: number
  venue: string
  environment: string
  checks: Check[]
}

const { t, currentLocale } = useI18n()
const { activeTz } = useTimezone()
const label = (key: string) => t(`admin.health.${key}`)
const issuesOnly = ref(false)
const { data, loading, error, reload } = useResource<Snapshot>('/api/v1/admin/health-center', {
  immediate: true,
  pollMs: 30_000,
  transform: (raw: Snapshot) => {
    const keys = new Set(raw?.checks?.map(item => item.area))
    if (!Object.hasOwn(icons, raw?.state) || !Number.isFinite(raw?.generated_at_ms) ||
        !Object.keys(areas).every(key => keys.has(key as Check['area'])) ||
        raw.checks.length !== Object.keys(areas).length ||
        raw.checks.some(item => !Object.hasOwn(icons, item.state) || !item.metrics)) {
      throw new Error(label('failed'))
    }
    return raw
  },
  onError: () => { data.value = undefined },
})
const issues = computed(() => data.value?.checks.filter(c => c.state !== 'healthy') ?? [])
const visible = computed(() => issuesOnly.value ? issues.value : data.value?.checks)
const priority = computed(() => issues.value[0])
const counts = computed(() => {
  const tally = new Map<State, number>()
  for (const check of data.value?.checks ?? []) tally.set(check.state, (tally.get(check.state) ?? 0) + 1)
  return tally
})
function resume() {
  if (!document.hidden && !loading.value) void reload()
}
onMounted(() => document.addEventListener('visibilitychange', resume))
onUnmounted(() => document.removeEventListener('visibilitychange', resume))

function format(key: string, value: Metric) {
  if (value === null) return '—'
  if (typeof value === 'boolean') return label(value ? 'yes' : 'no')
  if (key.endsWith('_age') || key === 'oldest_success') {
    const seconds = Number(value)
    if (seconds < 60) return seconds + label('seconds')
    if (seconds < 3600) return Math.floor(seconds / 60) + label('minutes')
    return Math.floor(seconds / 3600) + label('hours')
  }
  if (key === 'risk_level') return label('level.' + value)
  if (key === 'avg_slippage_bps') return value + ' bps'
  if (key === 'avg_fill_wait_ms') {
    const ms = Number(value)
    return ms >= 1000 ? (ms / 1000).toFixed(1) + label('seconds') : ms + ' ms'
  }
  if (key === 'margin_pct' || key === 'entry_budget_pct') return value + '%'
  if (key === 'usd' || key === 'limit' || key === 'trade_fee_usd') return '$' + value
  if (key === 'funding_usd') {
    const num = Number(value)
    return (num > 0 ? '+$' : num < 0 ? '-$' : '$') + String(value).replace(/^-/, '')
  }
  return value.toLocaleString(currentLocale.value)
}
</script>

<template>
  <section class="health" :aria-label="label('title')" :aria-busy="loading">
    <header class="toolbar">
      <h2>{{ label('title') }}</h2>
      <span v-if="data?.venue" class="scope">{{ data.venue.toUpperCase() }} · {{ data.environment.toUpperCase() }}</span>
      <span class="updated">
        <template v-if="data">{{ fmtDateTime(data.generated_at_ms, activeTz) }} · </template>{{ label('poll') }}
      </span>
      <button class="btn btn-ghost btn-sm" type="button" :disabled="loading" @click="reload()">
        <RefreshCw :size="14" class="shrink-0" :class="{ 'animate-spin': loading }" /> {{ t('common.refresh') }}
      </button>
    </header>
    <div v-if="error" role="alert" class="panel notice">
      <CircleHelp :size="20" /> {{ label('failed') }}
      <button type="button" class="btn btn-ghost btn-sm" @click="reload()">{{ label('retry') }}</button>
    </div>
    <p v-else-if="!data" role="status">{{ label('loading') }}</p>
    <template v-else>
      <div class="panel overview" :data-state="data.state">
        <div>
          <h3 role="status"><component :is="icons[data.state]" :size="23" />{{ label('overall.' + data.state) }}</h3>
          <p v-if="priority"><strong>{{ label('area.' + priority.area) }}</strong> · {{ label('reason.' + priority.reason) }}</p>
          <p v-else>{{ label('clear') }}</p>
        </div>
        <div class="summary">
          <div class="strip" aria-hidden="true">
            <span v-for="item in data.checks" :key="item.area" :data-state="item.state" />
          </div>
          <div class="legend">
            <span v-for="[state, count] in counts" :key="state" :data-state="state">
              {{ label('state.' + state) }} <b>{{ count }}</b>
            </span>
          </div>
        </div>
      </div>
      <div class="toolbar">
        <p class="note">{{ label('readonly') }}</p>
        <button type="button" class="btn btn-ghost btn-sm filter" :aria-pressed="issuesOnly" @click="issuesOnly = !issuesOnly">
          {{ label('issues') }} ({{ issues.length }})
        </button>
      </div>
      <p v-if="issuesOnly && !issues.length" role="status">{{ label('clear') }}</p>
      <div class="checks">
        <article v-for="item in visible" :key="item.area" class="panel check" :data-state="item.state">
          <header>
            <component :is="areas[item.area].icon" :size="18" aria-hidden="true" />
            <h3>{{ label('area.' + item.area) }}</h3>
            <span class="state">
              <component :is="icons[item.state]" :size="14" /> {{ label('state.' + item.state) }}
            </span>
          </header>
          <p>{{ label('reason.' + item.reason) }}</p>
          <dl v-if="Object.keys(item.metrics).length">
            <div v-for="(value, key) in item.metrics" :key="key">
              <dt>{{ label('metric.' + key) }}</dt>
              <dd>{{ format(key, value) }}</dd>
            </div>
          </dl>
          <footer>
            <span>{{ label('scope.' + item.area) }}</span>
            <RouterLink :to="areas[item.area].path">
              {{ label('action.' + item.area) }} <ArrowUpRight :size="14" />
            </RouterLink>
          </footer>
        </article>
      </div>
    </template>
  </section>
</template>

<style scoped>
.health { display: grid; gap: 16px; min-width: 0; color: var(--ds-color-text-primary); font-size: var(--text-sm); }
[data-state="healthy"] { --tone: var(--up); }
[data-state="blocked"], [data-state="degraded"] { --tone: var(--warn); }
[data-state="critical"] { --tone: var(--down); }
[data-state="unknown"] { --tone: var(--ds-color-text-description); }
.toolbar, .overview, .legend, .notice, .check header, .check footer, .state, h3, a {
  display: flex; align-items: center; gap: 8px;
}
.toolbar, .overview, .legend, .notice, .check footer { flex-wrap: wrap; }
h2, h3, dl, dd, p { margin: 0; }
h2 { font-size: var(--text-lg); font-weight: 600; }
h3 { font-weight: 600; font-size: var(--text-base); }
p { color: var(--ds-color-text-description); line-height: 1.6; }
.scope, .state { padding: 4px 8px; border-radius: var(--r-ctl); font-size: var(--text-xs); font-weight: 600; }
.scope { background: var(--ds-color-bg-surface-3); }
.updated, .state, .filter { margin-inline-start: auto; }
.updated, .note, footer, dt { color: var(--ds-color-text-description); font-size: var(--text-xs); }
.panel { padding: 16px; border: 1px solid var(--ds-color-border-default); border-radius: var(--r-card); background: var(--ds-color-bg-surface-card); }
.overview { justify-content: space-between; gap: 16px; border-inline-start: 4px solid var(--tone); }
.overview h3 { color: var(--tone); font-size: var(--text-xl); margin-bottom: 6px; }
.overview > div:first-child { flex: 1 1 300px; }
.summary { flex: 1 1 250px; max-width: 430px; }
.strip { display: flex; gap: 4px; margin-bottom: 10px; }
.strip span { flex: 1; height: 7px; background: var(--tone); border-radius: var(--r-ctl); }
.legend { font-size: var(--text-xs); gap: 6px 16px; }
.legend span, .state { color: var(--tone); }
.state { background: color-mix(in srgb, var(--tone) 10%, transparent); gap: 4px; }
.filter[aria-pressed="true"] { background: var(--ds-color-bg-surface-3); box-shadow: inset 0 0 0 1px currentColor; }
.checks { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 390px), 1fr)); gap: 12px; }
.check { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
dl { display: flex; flex-wrap: wrap; gap: 10px 20px; }
dd { margin-top: 4px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
footer { margin-top: auto; justify-content: space-between; border-top: 1px solid var(--ds-color-border-subtle); padding-top: 10px; }
a { color: var(--ds-color-text-primary); gap: 4px; font-weight: 500; }
a:hover { text-decoration: underline; }
@media (max-width: 600px) {
  .panel { padding: 12px; }
  .updated { order: 1; width: 100%; }
  .toolbar button { margin-inline-start: auto; }
}
</style>
