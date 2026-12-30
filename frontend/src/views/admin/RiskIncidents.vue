<script setup lang="ts">
import { computed, ref } from 'vue'
import { History, RefreshCw } from 'lucide-vue-next'
import { useI18n } from '../../composables/useI18n'
import { useResource } from '../../composables/useResource'
import { useTimezone } from '../../composables/useTimezone'
import { fmtDateTime } from '../../utils/format'

interface Incident {
  id: number
  started_ms: number
  last_ms: number
  recovered_ms: number | null
  duration_ms: number
  stale: boolean
  has_gap: boolean
  initial_reason: string
  last_reason: string
  peak: string
  cycles: number
  blocked_count: number
}
interface Observation {
  at_ms: number
  reason: string
  level: string
  transition: string
  budget_pct: number
  blocked: { symbol: string, action: string, scale_in: boolean, reason: string }[]
}
interface Review {
  environment: string
  venue: string
  latest_ms: number | null
  stale: boolean
  items: Incident[]
  selected: number | null
  events: Observation[]
  next_before: number | null
  next_event: number | null
}
const { t } = useI18n()
const { activeTz } = useTimezone()
const label = (key: string) => t(`admin.incidents.${key}`)
const date = (ms: number) => fmtDateTime(ms, activeTz.value)
const levels = ['mild', 'moderate', 'severe', 'emergency']
const status = ref('all')
const peak = ref('')
const selected = ref<number>()
const pages = ref<number[]>([])
const timeline = ref<number[]>([])
function path() {
  const params = new URLSearchParams({ status: status.value })
  if (peak.value) params.set('peak', peak.value)
  if (pages.value.length) params.set('before', String(pages.value.at(-1)))
  if (selected.value) params.set('incident_id', String(selected.value))
  if (timeline.value.length) params.set('before_event', String(timeline.value.at(-1)))
  return '/api/v1/admin/risk-incidents?' + params
}
const { data, loading, error, reload } = useResource<Review>(path, {
  immediate: true,
  transform: (raw: Review) => {
    if (!Array.isArray(raw?.items) || !Array.isArray(raw.events) ||
        (raw.selected && !raw.items.some(row => row.id === raw.selected))) throw new Error(label('failed'))
    return raw
  },
  onError: () => { data.value = undefined },
})
const detail = computed(() => data.value?.items.find(item => item.id === data.value?.selected))
function choose(id?: number) {
  selected.value = id
  timeline.value = []
  void reload()
}
function reset() {
  pages.value = []
  choose()
}
function navigate(events: boolean, cursor?: number | null) {
  const stack = events ? timeline.value : pages.value
  if (cursor) stack.push(cursor)
  else stack.pop()
  if (events) {
    selected.value = detail.value?.id
    void reload()
  } else choose()
}
function state(row: Incident) {
  return label(row.recovered_ms ? 'recovered' : row.stale ? 'stale' : 'open')
}
function duration(ms: number) {
  const s = Math.floor(ms / 1000)
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60].map(n => String(n).padStart(2, '0')).join(':')
}
</script>

<template>
  <section class="incidents" :aria-label="label('title')" :aria-busy="loading">
    <header class="bar">
      <h2><History :size="20" />{{ label('title') }}</h2>
      <span v-if="data" class="muted">{{ data.venue.toUpperCase() }} · {{ data.environment.toUpperCase() }}</span>
      <span v-if="data?.latest_ms" class="muted">{{ label('last') }} {{ date(data.latest_ms) }}</span>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="reset">
        <RefreshCw :size="14" />{{ t('common.refresh') }}
      </button>
    </header>
    <div class="bar">
      <select class="field" v-model="status" :aria-label="label('status')" :disabled="loading" @change="reset">
        <option v-for="key in ['all', 'open', 'recovered']" :key="key" :value="key">{{ label(key) }}</option>
      </select>
      <select class="field" v-model="peak" :aria-label="label('peak')" :disabled="loading" @change="reset">
        <option value="">{{ label('allLevels') }}</option>
        <option v-for="key in levels" :key="key" :value="key">{{ label('peak') }} · {{ label('levels.' + key) }}</option>
      </select>
      <RouterLink to="/admin/system/health">{{ t('admin.health.title') }}</RouterLink>
    </div>
    <p v-if="error" class="panel" role="alert">{{ label('failed') }}</p>
    <p v-else-if="!data" role="status">{{ t('admin.health.loading') }}</p>
    <template v-else>
      <p v-if="data.stale" class="warning" role="status">{{ label('old') }}</p>
      <p v-if="!data.items.length" class="panel" role="status">
        {{ label(data.latest_ms === null ? 'pending' : 'empty') }}
        <button v-if="pages.length" class="btn btn-ghost btn-sm" type="button" @click="reset">{{ label('reset') }}</button>
      </p>
      <div v-else class="review-grid">
        <section class="panel list">
          <h3>{{ label('list') }}</h3>
          <button v-for="item in data.items" :key="item.id" type="button" class="incident-row" :data-level="item.peak"
            :aria-pressed="item.id === data.selected" :disabled="loading" @click="choose(item.id)">
            <span class="bar"><strong>{{ label('levels.' + item.peak) }}</strong><span>{{ state(item) }}</span></span>
            <b>{{ label('reasons.' + item.initial_reason) }}</b>
            <span class="muted">{{ date(item.started_ms) }} · {{ label('blocked') }} {{ item.blocked_count }}</span>
          </button>
          <div v-if="pages.length || data.next_before" class="bar">
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !pages.length" @click="navigate(false)">{{ label('prev') }}</button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !data.next_before" @click="navigate(false, data.next_before)">{{ label('next') }}</button>
          </div>
        </section>
        <section v-if="detail" class="panel" :data-level="detail.peak">
          <div class="bar"><h3>{{ label('review') }} · {{ state(detail) }}</h3>
            <strong>{{ label('peak') }} · {{ label('levels.' + detail.peak) }}</strong>
          </div>
          <p>{{ label('initial') }} · {{ label('reasons.' + detail.initial_reason) }}</p>
          <dl>
            <div><dt>{{ label('start') }}</dt><dd>{{ date(detail.started_ms) }}</dd></div>
            <div><dt>{{ label(detail.recovered_ms ? 'end' : 'seen') }}</dt><dd>{{ date(detail.last_ms) }}</dd></div>
            <div><dt>{{ label('duration') }}</dt><dd>{{ duration(detail.duration_ms) }}</dd></div>
            <div><dt>{{ label('cycles') }}</dt><dd>{{ detail.cycles }}</dd></div>
            <div><dt>{{ label('blocked') }}</dt><dd>{{ detail.blocked_count }}</dd></div>
          </dl>
          <p v-if="detail.has_gap" class="warning">{{ label('gap') }}</p>
          <h3>{{ label('timeline') }}</h3>
          <ol>
            <li v-for="event in data.events" :key="event.at_ms" :data-level="event.reason === 'not_assessed' ? 'unknown' : event.level">
              <div class="bar"><strong>{{ label('transitions.' + event.transition) }}<template v-if="event.reason !== 'not_assessed'"> · {{ label('levels.' + event.level) }}</template></strong>
                <time>{{ date(event.at_ms) }}</time>
              </div>
              <p>{{ label('reasons.' + event.reason) }}<template v-if="event.reason !== 'not_assessed'"> · {{ label('budget') }} {{ event.budget_pct }}%</template></p>
              <details v-if="event.blocked.length">
                <summary>{{ label('blocked') }} · {{ event.blocked.length }}</summary>
                <p v-for="order in event.blocked" :key="order.symbol">
                  <b>{{ order.symbol }}</b> · {{ label('actions.' + order.action) }} · {{ label(order.scale_in ? 'actions.increase' : 'actions.entry') }} ·
                  {{ label('reasons.' + order.reason) }}
                </p>
              </details>
            </li>
          </ol>
          <div v-if="timeline.length || data.next_event" class="bar">
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !timeline.length" @click="navigate(true)">{{ label('newer') }}</button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !data.next_event" @click="navigate(true, data.next_event)">{{ label('older') }}</button>
          </div>
        </section>
      </div>
    </template>
    <p class="muted">{{ label('note') }}</p>
  </section>
</template>

<style scoped>
.incidents, .panel, .incident-row { display: grid; gap: 12px; align-content: start; min-width: 0; }
.incidents { font-size: var(--text-sm); color: var(--ds-color-text-primary); }
.bar, h2, dl { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.bar > :last-child { margin-inline-start: auto; }
h2, h3, dl, dd, p, ol { margin: 0; }
h2 { font-size: var(--text-lg); }
h3 { font-size: var(--text-base); }
p { line-height: 1.6; }
.review-grid { display: grid; grid-template-columns: minmax(240px, 1fr) minmax(0, 2fr); gap: 16px; align-items: start; }
.panel, select { border: 1px solid var(--ds-color-border-default); background: var(--ds-color-bg-surface-card); border-radius: var(--r-card); padding: 16px; }
select.field { width: auto; max-width: 100%; }
.incident-row { font: inherit; color: inherit; border-radius: var(--r-ctl); padding: 8px 10px; cursor: pointer; }
.incident-row { background: transparent; gap: 6px; text-align: start; border: 1px solid var(--ds-color-border-subtle); border-inline-start: 3px solid var(--tone); }
.incident-row:disabled { cursor: wait; opacity: 0.55; }
.incident-row:hover:not(:disabled), .incident-row[aria-pressed=true] { background: var(--ds-color-bg-surface-3); }
.incident-row[aria-pressed=true] { outline: 1px solid var(--tone); }
[data-level] { --tone: var(--warn); }
[data-level=emergency], [data-level=severe] { --tone: var(--down); }
[data-level=normal] { --tone: var(--up); }
[data-level=unknown] { --tone: var(--ds-color-text-description); }
strong { color: var(--tone); }
.muted, dt, time { color: var(--ds-color-text-description); font-size: var(--text-xs); }
.warning { color: var(--warn); }
dl { gap: 12px 24px; padding-block: 10px; }
dd { margin-top: 4px; font-weight: 600; font-variant-numeric: tabular-nums; }
ol { list-style: none; padding-inline-start: 6px; }
li { position: relative; padding: 0 0 16px 16px; border-inline-start: 1px solid var(--ds-color-border-default); }
li::before { content: ''; position: absolute; left: -5px; top: 5px; width: 9px; height: 9px; background: var(--tone); border-radius: 50%; }
li:last-child { border-color: transparent; padding-bottom: 0; }
li p, details { margin-top: 6px; }
summary { cursor: pointer; font-weight: 600; }
@media (max-width: 780px) {
  .review-grid { grid-template-columns: minmax(0, 1fr); }
  .list { max-height: 340px; overflow-y: auto; }
}
</style>
