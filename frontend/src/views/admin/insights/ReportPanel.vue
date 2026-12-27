<script setup lang="ts">
import { compareLocalFills, type FillReport } from './fills'
import { ref } from 'vue'
import RecoveryCenter from './RecoveryCenter.vue'
import { useInsights } from './useInsights'
import { fmtDateTime } from '../../../utils/format'
import { useTimezone } from '../../../composables/useTimezone'
const props = defineProps<{ mode: 'strategy' | 'orders' | 'daily' }>()
const { auth, call, loading, label, error } = useInsights()
const { activeTz } = useTimezone()
const stamp = (ms: number) => ms ? fmtDateTime(ms, activeTz.value) : '—'
const data = ref<any>()
const center = ref<InstanceType<typeof RecoveryCenter>>()
const fill = ref<{id:string, result?:FillReport}>()
const fields = ['quantity','average','fee'] as const
let request = 0
const fillLoadingId = ref('')
async function inspect(event:Event, order:any) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  const seq = ++request
  fill.value = undefined
  try {
    if (file.size > 1048576) throw Error('limit')
    const result = compareLocalFills(JSON.parse(await file.text()), order)
    if (seq === request) fill.value = {id:order.id,result}
  } catch {
    if (seq === request) fill.value = {id:order.id}
  }
}
async function fetchVenueFills(order:any) {
  const seq = ++request
  fill.value = undefined
  fillLoadingId.value = order.id
  try {
    const res = await call<FillReport>('orders/' + encodeURIComponent(order.id) + '/fills')
    if (seq === request && res) {
      fill.value = { id: order.id, result: res }
    }
  } finally {
    if (fillLoadingId.value === order.id) fillLoadingId.value = ''
  }
}
const hours = ref(24)
const activation = ref(0)
const offset = ref(0)
const issues = ref(false)
const link = (id: string) => ({ path: '/admin/logs/decisions', query: { cycle_id: id } })
async function load(page = 0) {
  if (!Number.isInteger(hours.value) || hours.value < 1 || hours.value > 744) return
  request++
  offset.value = page
  const q = new URLSearchParams({ hours: String(hours.value), issues_only: String(issues.value), offset: String(page) })
  if (activation.value) q.set('activation', String(activation.value))
  fill.value = undefined
  const res = await call(props.mode === 'daily' ? 'daily' : 'report?' + q)
  if (res) {
    data.value = res
  } else if (error.value) {
    data.value = null
    activation.value = 0
  }
}
async function change(path: string, body: object, method: string) {
  if (await call(path, body, method)) await load()
}
function opened(event: Event) {
  if ((event.target as HTMLDetailsElement).open) void load()
}
</script>

<template>
  <RecoveryCenter v-if="mode==='orders' && auth.isAuthenticated" ref="center" />
  <details class="card p-4 mb-3 text-sm" @toggle.self="opened">
    <summary class="cursor-pointer font-semibold">{{ label(mode) }}</summary>
    <div class="grid gap-3 mt-3 min-w-0">
      <div class="flex flex-wrap items-center gap-2">
        <template v-if="mode !== 'daily'">
          <select v-if="mode === 'strategy'" v-model.number="activation" :aria-label="label('activation')" class="field max-w-full" :disabled="loading" @change="load()">
            <option :value="0">{{ label('rolling') }}</option>
            <option v-for="w in data?.windows" :key="w.start" :value="w.start">{{ stamp(w.start) }} · {{ w.version }}</option>
          </select>
          <label class="flex items-center gap-2">{{ label('hours') }}
            <input v-model.number="hours" type="number" inputmode="numeric" min="1" max="744" class="field w-20" :disabled="loading" />
          </label>
          <button v-for="n in [24,168]" :key="n" type="button" class="btn btn-sm btn-ghost" :disabled="loading" @click="hours=n;load()">{{ n === 24 ? '24h' : '7d' }}</button>
          <label v-if="mode==='orders'"><input v-model="issues" type="checkbox" class="disabled:opacity-50 disabled:cursor-not-allowed" :disabled="loading" @change="load()" /> {{ label('flagged') }}</label>
        </template>
        <button type="button" class="btn btn-sm btn-ghost" :disabled="loading || hours < 1 || hours > 744" @click="load()">{{ label('refresh') }}</button>
      </div>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="loading && !fillLoadingId" role="status">{{ label('loading') }}</p>
      <template v-else-if="data">
        <p class="text-xs text-[var(--ink-2)]">{{ label('scope') }} {{ data.environment }} · {{ stamp(data.metrics.start) }} — {{ stamp(data.metrics.end) }}</p>
        <div class="flex flex-wrap gap-2">
          <span v-for="q in data.sources || [data.quality]" :key="q.source" class="badge" :class="{ 'badge-warn': q.status !== 'current' }">{{ label(q.source) }} · {{ label(q.status) }} · {{ stamp(q.last_success_ms) }}</span>
        </div>
        <div v-if="mode !== 'orders'" class="grid grid-cols-2 md:grid-cols-4 gap-3">
          <div v-for="k in ['cycles','decisions','orders','closed','open','carried','net','tokens']" :key="k" class="min-w-0">
            <div class="text-xs text-[var(--ink-2)]">{{ label(k==='orders'?'orderCount':k) }}</div>
            <b class="mono break-all">{{ data.metrics[k] ?? '—' }}</b>
          </div>
        </div>
        <p v-if="!data.metrics.cycles || data.metrics.unassigned_orders || data.metrics.unassigned_positions" role="status" class="text-[var(--warn)]">
          {{ label('gaps') }} · {{ label('orderCount') }} {{ data.metrics.unassigned_orders }} · {{ label('positions') }} {{ data.metrics.unassigned_positions }}
        </p>
        <template v-if="mode==='strategy' || mode==='daily'">
          <p v-if="data.metrics.open" class="text-xs text-[var(--ink-2)]">
            {{ label('floating') }} <b class="mono">{{ data.metrics.floating ?? '—' }}</b>
            · {{ data.metrics.floating == null ? label('missingMarks') : stamp(data.metrics.marked_at) }}
          </p>
          <p v-if="data.metrics.version" class="text-xs text-[var(--ink-2)]">{{ label('duration') }} {{ Math.floor((data.metrics.end-data.metrics.start)/60000) }} min · {{ label('coverage') }} {{ data.metrics.orders }}/{{ data.metrics.orders + data.metrics.unassigned_orders }}</p>
          <details v-if="data.prior" class="break-words">
            <summary class="cursor-pointer">{{ label('prior') }} · {{ data.prior.version }}</summary>
            <p class="my-2">{{ stamp(data.prior.start) }} — {{ stamp(data.prior.end) }}</p>
            <p>{{ label('cycles') }} {{ data.prior.cycles }} · {{ label('orderCount') }} {{ data.prior.orders }} · {{ label('closed') }} {{ data.prior.closed }} · {{ label('net') }} {{ data.prior.net ?? '—' }}</p>
            <p>{{ label('regimes') }} <span v-for="(count,key) in data.prior.regimes" :key="key">{{ key }} × {{ count }} </span></p>
            <p class="text-xs text-[var(--ink-2)]">{{ label('priorNote') }}</p>
          </details>
          <details v-if="data.metrics.unassigned_orders && mode==='strategy'">
            <summary class="cursor-pointer">{{ label('unassigned') }}</summary>
            <p v-for="o in data.orders.filter((x:any)=>x.issues.includes('unassigned') || x.issues.includes('unmatched_cycle'))" :key="o.id" class="break-all">{{ stamp(o.at) }} · {{ o.symbol }} · {{ o.id }}</p>
            <RouterLink to="/admin/logs/decisions">{{ label('orders') }} ↗</RouterLink>
          </details>
          <div v-for="k in ['blocks','regimes']" :key="k" class="flex gap-2 flex-wrap">{{ label(k) }}
            <span v-for="(count,key) in data.metrics[k]" :key="key" class="badge">{{ key }} × {{ count }}</span>
          </div>
          <details><summary class="cursor-pointer">{{ label('recent') }}</summary>
            <RouterLink v-for="row in data.metrics.recent" :key="row.id" class="block py-2" :to="link(row.id)">{{ stamp(row.at) }} · {{ row.state }} ↗</RouterLink>
          </details>
        </template>
        <template v-if="mode==='orders'">
          <p>{{ label('flagged') }} {{ data.flagged }} · {{ label('orderNote') }}</p>
          <article v-for="o in data.orders" :key="o.id" class="rounded-lg p-3 bg-[var(--surface-2)] space-y-1 break-all">
            <RouterLink :to="link(o.cycle)" class="font-semibold">{{ o.symbol }} · {{ o.side }} · {{ o.state }} ↗</RouterLink>
            <p class="mono text-xs">{{ stamp(o.at) }} · {{ o.id }} / {{ o.exchange_id || '—' }}</p>
            <p>{{ label('price') }} {{ o.planned ?? '—' }} → {{ o.filled ?? '—' }} · {{ label('size') }} {{ o.quantity ?? '—' }}/{{ o.requested ?? '—' }} · {{ label('slip') }} {{ o.adverse_bps ?? '—' }} bp</p>
            <p>{{ label('fee') }} {{ o.fee ?? '—' }} · {{ label('funding') }} {{ o.funding ?? '—' }} · {{ label('net') }} {{ o.net ?? '—' }}</p>
            <span v-for="issue in o.issues" :key="issue" class="badge badge-warn mr-1">{{ label(issue) }}</span>
            <details>
              <summary class="cursor-pointer">{{ label('fills') }}</summary>
              <div class="flex flex-wrap items-center gap-2 my-2">
                <button type="button" class="btn btn-sm btn-ghost" :disabled="fillLoadingId===o.id" @click="fetchVenueFills(o)">{{ label(fillLoadingId===o.id ? 'loading' : 'fetchFills') }}</button>
                <button v-if="auth.isSuperadmin" type="button" class="btn btn-sm btn-ghost" :disabled="loading || center?.busy" @click="center?.review(o.id)">{{ label('reviewTrack') }}</button>
              </div>
              <p v-if="o.exchange_id" class="text-xs my-2">{{ label('fillFormat') }}</p>
              <input v-if="o.exchange_id" type="file" accept=".json" :aria-label="label('fills')" class="max-w-full" @change="inspect($event,o)" />
              <template v-if="fill && fill.id===o.id">
                <section v-if="fill.result" class="mt-3 space-y-2" aria-live="polite">
                  <div class="flex flex-wrap items-center gap-2">
                    <strong class="badge" :class="{'badge-warn':fill.result.status!=='equal'}">{{ label('fill_'+fill.result.status) }}</strong>
                    <span>{{ label('fillCount') }} {{ fill.result.count }} · {{ label('duplicates') }} {{ fill.result.duplicates }}</span>
                    <span class="text-xs">{{ fill.result.checked_ms ? stamp(fill.result.checked_ms) : label('localFile') }}</span>
                  </div>
                  <p v-if="!o.exchange_id && fill.result.exchange_id">{{ label('recoveredId') }} {{ fill.result.exchange_id }}</p>
                  <p v-if="!fill.result.complete" class="badge badge-warn">{{ label('fillLimited') }}</p>
                  <p v-if="fill.result.pending">{{ label('fillPending') }}</p>
                  <p v-if="fill.result.inconsistent_size">{{ label('fillSizeConflict') }}</p>
                  <p v-if="!fill.result.count">{{ label('noExchangeFills') }}</p>
                  <div class="grid grid-cols-4 gap-2 text-xs">
                    <span>{{ label('fillCheck') }}</span><span>{{ label('fillLedger') }}</span>
                    <span>{{ label(fill.result.checked_ms ? 'fillVenue' : 'localFile') }}</span><span>{{ label('fillDelta') }}</span>
                    <template v-for="key in fields" :key="key">
                      <span>{{ label(key==='quantity'?'size':key) }}{{ key==='fee'?' (USDT)':'' }}</span>
                      <span class="mono">{{ fill.result.checks[key].local ?? '—' }}</span>
                      <span class="mono">{{ fill.result.checks[key].actual ?? '—' }}</span>
                      <span :class="{'badge-warn':fill.result.checks[key].status!=='equal'}">{{ fill.result.checks[key].delta ?? label('fill_unknown') }}</span>
                    </template>
                  </div>
                  <p>{{ label('fee') }} {{ fill.result.fees || '—' }}</p>
                  <p v-if="fill.result.checks.fee.status==='unknown'" class="text-xs">{{ label('fillFeeNote') }}</p>
                  <div v-if="fill.result.position" class="text-xs">
                    {{ label('positionCheck') }} · {{ label('fill_'+fill.result.position.status) }}
                    <p>{{ label('fillLedger') }} {{ fill.result.position.local.join(' / ') || label('flatPosition') }}
                      · {{ label('fillVenue') }}
                      <span v-for="(qty,side) in fill.result.position.current" :key="side">{{ side }} {{ qty }} </span>
                      <span v-if="!Object.keys(fill.result.position.current).length">{{ label('flatPosition') }}</span>
                    </p>
                  </div>
                  <p v-else-if="fill.result.checked_ms">{{ label('positionUnavailable') }}</p>
                  <details v-if="fill.result.count">
                    <summary class="cursor-pointer">{{ label('fillTrades') }} ({{ fill.result.count }})</summary>
                    <ul class="max-h-72 overflow-auto divide-y text-xs">
                      <li v-for="trade in fill.result.details" :key="trade.id" class="py-2">
                        <p class="mono">{{ trade.id }} <span v-if="trade.at">· {{ stamp(trade.at) }}</span></p>
                        {{ trade.size }} × {{ trade.price }} · {{ label('fee') }} {{ trade.fee ?? '—' }} {{ trade.currency || '—' }}
                        <span v-if="trade.points && trade.points!=='0'"> + {{ trade.points }} POINT</span>
                      </li>
                    </ul>
                  </details>
                </section>
                <p v-else role="alert">{{ label('badFile') }}</p>
              </template>
            </details>
          </article>
          <div class="flex items-center gap-2">
            <button type="button" class="btn btn-sm btn-quiet" :disabled="!offset" @click="load(offset-50)">{{ label('prev') }}</button>
            {{ data.total ? offset+1 : 0 }}–{{ Math.min(data.total,offset+50) }} / {{ data.total }}
            <button type="button" class="btn btn-sm btn-quiet" :disabled="offset+50>=data.total" @click="load(offset+50)">{{ label('next') }}</button>
          </div>
        </template>
        <template v-if="mode==='daily'">
          <p>{{ label('monitorNote') }}</p>
          <button type="button" class="btn btn-ghost btn-sm justify-self-start" :disabled="!auth.isSuperadmin || loading" @click="change('monitor',{enabled:!data.enabled},'PUT')">{{ label(data.enabled?'disable':'enable') }}</button>
          <p v-if="data.delivery.length">{{ label('delivery') }} · {{ stamp(data.delivery[0].at) }} · {{ label(data.delivery[0].state) }}<span v-if="data.delivery[0].detail"> · {{ data.delivery[0].detail }}</span></p>
          <div v-for="item in data.events" :key="item.key" class="flex flex-wrap items-center gap-2">
            <span class="badge" :class="{'badge-warn':item.level}">{{ label(['recovered','warning','critical'][item.level]) }}</span>
            {{ label(item.key.split(':')[0]) }} {{ item.key.split(':')[1] }} · {{ stamp(item.at) }}
            <button v-if="auth.isSuperadmin && item.level && !item.ack" type="button" class="btn btn-sm btn-quiet" :disabled="loading" @click="change('ack',{key:item.key,at:item.at},'POST')">{{ label('ack') }}</button>
            <span v-if="item.ack">{{ label('read') }}</span>
          </div>
        </template>
      </template>
    </div>
  </details>
</template>
