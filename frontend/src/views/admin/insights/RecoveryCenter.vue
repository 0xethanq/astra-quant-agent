<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useTimezone } from '../../../composables/useTimezone'
import { fmtDateTime } from '../../../utils/format'
import { useInsights } from './useInsights'
import type { FillReport } from './fills'
import RepairQueue from './RepairQueue.vue'
import RiskConsole from './RiskConsole.vue'
const risk = ref<InstanceType<typeof RiskConsole>>()
const repairs = ref<InstanceType<typeof RepairQueue>>()

type Evidence = {
  status: FillReport['status'], reasons: string[], checks?: FillReport['checks'],
  position?: FillReport['position'], fees?: string, exchange_id?: string
}
type Case = {
  key: string, symbol: string, cycle: string, at: number, level: number,
  repair_id?: string, first: number, last: number, next?: number, attempts: number, ack?: number,
  problem: Evidence, evidence: Evidence
}
type Page = {
  health: 'off'|'starting'|'healthy'|'running'|'failed'|'stalled', oldest_due?:number,
  enabled: boolean, running: boolean, notify: boolean, environment: string,
  checked: number, active: number, resolved: number, items: Case[], due: number, tick?: number,
  last?: { at:number, symbol:string, status: FillReport['status'] }
}

const { auth, label, loading, error, call } = useInsights()
const { activeTz } = useTimezone()
const stamp = (ms:number) => fmtDateTime(ms, activeTz.value)
const panel = ref<HTMLDetailsElement>()
const page = ref<Page>()
const history = ref(false)
const offset = ref(0)
const outcome = ref('')
const total = computed(() => history.value ? page.value?.resolved : page.value?.active)
const busy = computed(() => loading.value || page.value?.running)
let timer: ReturnType<typeof setInterval> | undefined

async function load(resolved = history.value, start = offset.value) {
  if (loading.value) return
  const result = await call<Page>(`recovery?resolved=${resolved}&offset=${start}`)
  if (!result) return
  history.value = resolved
  offset.value = start
  page.value = result
  repairs.value?.refresh()
  void risk.value?.load()
  if (start && !result.items.length) await load(resolved, 0)
}

async function change(path:string, body:object, method = 'POST') {
  if (loading.value) return
  outcome.value = ''
  const res = await call<{status?:string}>(path, body, method)
  if (!res) return
  if (res.status) outcome.value = label(res.status === 'idle' ? 'reviewIdle' : 'fill_' + res.status)
  await load()
}

async function review(order?:string) {
  if (!auth.isSuperadmin || busy.value) return
  if (panel.value && !panel.value.open) {
    panel.value.open = true
    panel.value.scrollIntoView({block:'nearest'})
  }
  await change('recovery/run', order ? { order } : {})
}
defineExpose({review, busy})

onMounted(() => {
  void load()
  timer = setInterval(() => {
    if ((panel.value?.open || page.value?.enabled) && !document.hidden && !loading.value) void load()
  }, 30000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <details ref="panel" class="card p-4 mb-3 text-sm" @toggle.self="panel?.open && load()">
    <summary class="cursor-pointer font-semibold">
      {{ label('reviewCenter') }}
      <span v-if="page" class="badge ml-2" :class="{'badge-warn':page.active}">{{ label('reviewActive') }} {{ page.active }}</span>
      <span role="status" v-if="error" class="ml-2 badge badge-warn">{{ label('reviewUnavailable') }}</span>
      <span v-else-if="page" class="ml-2 text-xs" :class="{'badge badge-warn':['failed','stalled'].includes(page.health)}">{{ label('scan_'+page.health) }}</span>
    </summary>
    <div class="grid gap-3 mt-3 min-w-0">
      <p v-if="error" role="alert">{{ error }}</p>
      <div class="flex flex-wrap items-center gap-2">
        <button class="btn btn-sm btn-ghost" type="button" :disabled="loading" @click="load()">{{ label('refresh') }}</button>
        <template v-if="page && auth.isSuperadmin">
          <button class="btn btn-sm btn-ghost" type="button" :disabled="loading" @click="change('recovery',{enabled:!page.enabled},'PUT')">{{ label(page.enabled ? 'reviewDisable' : 'reviewEnable') }}</button>
          <button class="btn btn-sm btn-ghost" type="button" :disabled="busy" @click="review()">{{ label('reviewNext') }}</button>
        </template>
        <span role="status">{{ busy ? label('loading') : outcome }}</span>
      </div>
      <template v-if="page">
        <RiskConsole ref="risk" @changed="repairs?.reload()" />
        <RepairQueue ref="repairs" :automatic="page.enabled" :busy="!!busy" @review="review" @applied="load()" />
        <p class="text-xs text-[var(--ink-2)]">{{ label('reviewPolicy') }} {{ label(page.notify?'reviewNotify':'reviewSilent') }}</p>
        <p v-if="page.enabled" class="text-xs">{{ label('reviewTick') }} {{ page.tick ? stamp(page.tick) : '—' }} · {{ label('reviewDueCount') }} {{ page.due }}
          <span v-if="page.oldest_due"> · {{ label('reviewOldest') }} {{ stamp(page.oldest_due) }}</span>
        </p>
        <p v-if="['failed','stalled'].includes(page.health)" role="alert">{{ label('reviewInterrupted') }}</p>
        <p>{{ page.environment }} · {{ label('reviewCount') }} {{ page.checked }}
          <span v-if="page.last"> · {{ label('reviewLast') }} {{ stamp(page.last.at) }} · {{ page.last.symbol }} · {{ label('fill_'+page.last.status) }}</span>
        </p>
        <div class="flex flex-wrap gap-2">
          <button v-for="tab in [false,true]" :key="String(tab)" class="btn btn-sm" type="button" :aria-pressed="history===tab" :class="history===tab?'btn-primary':'btn-ghost'" :disabled="loading" @click="load(tab,0)">
            {{ label(tab?'reviewHistory':'reviewActive') }} {{ tab?page.resolved:page.active }}
          </button>
        </div>
        <p role="status" v-if="!page.items.length && !error && (history || !['failed','stalled','starting'].includes(page.health))">{{ label(history?'reviewNoHistory':'reviewEmpty') }}</p>
        <article v-for="item in page.items" :key="item.key+':'+item.first" class="rounded-lg p-3 space-y-2 bg-[var(--surface-2)] break-words min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <strong>{{ item.symbol }}</strong>
            <span class="badge" :class="{'badge-warn':item.level}">{{ label(['recovered','fill_unknown','fill_different'][item.level]) }}</span>
            <span v-if="item.ack" class="text-xs">{{ label('read') }} {{ stamp(item.ack) }}</span>
            <RouterLink v-if="item.cycle" :to="{path:'/admin/logs/decisions',query:{cycle_id:item.cycle}}">{{ label('reviewDecision') }} ↗</RouterLink>
          </div>
          <p class="mono text-xs break-all">{{ item.key }} · {{ item.evidence.exchange_id || item.problem.exchange_id || '—' }}</p>
          <p v-if="item.repair_id" class="text-xs mono">{{ label('repairId') }} · {{ item.repair_id }}</p>
          <p class="text-xs">{{ label('reviewFirst') }} {{ stamp(item.first) }} · {{ label('reviewLast') }} {{ stamp(item.last) }} (×{{ item.attempts }})
            <span v-if="page.enabled && item.next"> · {{ label('reviewDue') }} {{ stamp(item.next) }}</span>
          </p>
          <template v-for="which in (['problem','evidence'] as const)" :key="which">
            <div v-if="which==='evidence' || (item.attempts>1 && (history || item.evidence.status!==item.problem.status))" class="space-y-1">
              <b>{{ label(which==='problem'?'reviewEvidence':'reviewLatest') }} · {{ label('fill_'+item[which].status) }}</b>
              <p v-for="reason in item[which].reasons" :key="reason">{{ label(reason) }}</p>
              <div v-if="item[which].checks" class="grid grid-cols-4 gap-1 text-xs break-all">
                <span>{{ label('fillCheck') }}</span><span>{{ label('fillLedger') }}</span><span>{{ label('fillVenue') }}</span><span>{{ label('fillDelta') }}</span>
                <template v-for="(check, field) in item[which].checks" :key="field">
                  <span>{{ label(field==='quantity'?'size':field) }}</span>
                  <span>{{ check.local ?? '—' }}</span><span>{{ check.actual ?? '—' }}</span>
                  <span :class="{'badge-warn':check.status!=='equal'}">{{ check.delta ?? label('fill_unknown') }}</span>
                </template>
              </div>
              <p v-if="item[which].checks?.fee.status==='unknown'" class="text-xs">{{ item[which].fees }} {{ label('fillFeeNote') }}</p>
              <p v-if="item[which].position" class="text-xs">
                {{ label('positionCheck') }} · {{ label('fill_'+item[which].position.status) }} ·
                {{ item[which].position.local.join(' / ') || label('flatPosition') }} →
                <span v-for="(qty,side) in item[which].position.current" :key="side">{{ side }} {{ qty }} </span>
                <span v-if="!Object.keys(item[which].position.current).length">{{ label('flatPosition') }}</span>
              </p>
            </div>
          </template>
          <p v-if="!history && item.level===2" class="text-xs text-[var(--ink-2)]">{{ label('reviewGuidance') }}</p>
          <div v-if="!history && auth.isSuperadmin" class="flex flex-wrap gap-2">
            <button type="button" class="btn btn-sm btn-ghost" :disabled="busy" @click="review(item.key)">{{ label('reviewAgain') }}</button>
            <button type="button" class="btn btn-sm btn-ghost" :disabled="busy || repairs?.loading" @click="repairs?.propose(item.key,item.at)">{{ label('repairPropose') }}</button>
            <button v-if="!item.ack" type="button" class="btn btn-sm btn-quiet" :disabled="loading" @click="change('recovery/ack',{key:item.key,at:item.at})">{{ label('ack') }}</button>
          </div>
        </article>
        <div v-if="total && total>20" class="flex items-center gap-2">
          <button type="button" class="btn btn-sm btn-quiet" :disabled="!offset || loading" @click="load(history,offset-20)">{{ label('prev') }}</button>
          {{ offset+1 }}–{{ Math.min(total,offset+20) }} / {{ total }}
          <button type="button" class="btn btn-sm btn-quiet" :disabled="offset+20>=total || loading" @click="load(history,offset+20)">{{ label('next') }}</button>
        </div>
      </template>
    </div>
  </details>
</template>
