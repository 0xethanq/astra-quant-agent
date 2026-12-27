<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useInsights } from './useInsights'
import { fmtDateTime } from '../../../utils/format'
import { useTimezone } from '../../../composables/useTimezone'

import { maxima, changedLimits, impact, type Limits } from './risk'

const emit = defineEmits<{ changed:[] }>()
type Dashboard = {
  limits:Limits, revision:number, version:number, streak:number, stopped:number|null,
  remaining:{ count:number, fee:string, failures:number, fee_over:boolean, fee_percent:number },
  checked:number, reset:number,
  usage:{count:number, fee:string, days:{day:number, applied:number, blocked:number}[]},
  events:{at:number, actor:number|null, action:string, version:number, limits:Limits, previous?:Limits, triggered?:boolean}[]
}
const { auth, call, label, loading, error } = useInsights()
const { activeTz } = useTimezone()
const data = ref<Dashboard>()
const draft = ref({...maxima})
const mode = ref<'save'|'reset'|''>('')
const password = ref('')
const saved = ref(false)
const peak = computed(() => Math.max(1,...(data.value?.usage.days.map(day => day.applied + day.blocked) ?? [])))
const date = (ms:number) => new Date(ms).toISOString().slice(5,10)

const changes = computed(() => data.value ? changedLimits(data.value.limits,draft.value) : [])
const valid = computed(() => changes.value.every(key => Number.isInteger(draft.value[key]) && draft.value[key]>=1 && draft.value[key]<=maxima[key]))
const preview = computed(() => data.value && valid.value ? impact(data.value,draft.value) : [])
const status = computed(() => {
  const row = data.value
  if (!row) return ''
  if (row.stopped!==null) return 'risk_stopped'
  if (!row.remaining.count) return 'riskCountFull'
  if (row.remaining.fee_over) return 'riskFeeOver'
  if (row.remaining.fee_percent===100) return 'riskFeeZero'
  if (row.streak || row.remaining.fee_percent>=80 || row.usage.count*5>=row.limits.daily_count*4) return 'riskAttention'
  return 'riskReady'
})
const stamp = (ms:number) => fmtDateTime(ms,activeTz.value)
async function load() {
  if (loading.value || mode.value) return
  const result = await call<Dashboard>('repair-risk')
  if (result) data.value = result
}
function edit(action:'save'|'reset'|'') {
  saved.value = false
  password.value = ''
  mode.value = action
  if (data.value) draft.value = {...data.value.limits}
}
async function submit() {
  if (!mode.value || !data.value || loading.value || !password.value) return
  if (mode.value==='save' && (!valid.value || !changes.value.length)) return
  const body = { revision:data.value.revision, limits:mode.value==='save'?draft.value:null, admin_password:password.value }
  password.value = ''
  const result = await call('repair-risk',body,'PUT')
  if (result) {
    edit('')
    saved.value = true
    emit('changed')
    await load()
  }
}
defineExpose({load})
onMounted(load)
</script>

<template>
  <details class="rounded-lg p-3 bg-[var(--surface-2)]" @toggle.self="($event.target as HTMLDetailsElement).open ? load() : edit('')">
    <summary class="cursor-pointer font-semibold">
      {{ label('riskConsole') }}
      <span v-if="data && !error" role="status" class="badge ml-2" :class="{'badge-warn':status!=='riskReady'}">
        {{ label(status) }}
      </span>
      <span v-if="error" role="status" class="badge badge-warn">{{ label('reviewUnavailable') }}</span>
    </summary>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="saved" role="status">{{ label('riskSaved') }}</p>
    <div class="flex flex-wrap gap-2 items-center my-2 text-xs">
      <button type="button" class="btn btn-sm btn-ghost" :disabled="loading || !!mode" @click="load">{{ label(loading?'loading':'refresh') }}</button>
      <span v-if="data">{{ label('riskChecked') }} {{ stamp(data.checked) }} · {{ label('riskNextReset') }} {{ stamp(data.reset) }}</span>
    </div>
    <div v-if="data" class="grid gap-3 text-xs">
      <p>{{ label('riskScope') }} · {{ label('repairRules') }} v{{ data.version }}</p>
      <div class="grid gap-2 sm:grid-cols-3">
        <div class="card p-3 grid gap-1">
          <span>{{ label('riskToday') }}</span>
          <strong class="text-base mono">{{ data.usage.count }} / {{ data.limits.daily_count }}</strong>
          <progress class="w-full" :aria-label="label('riskToday')" :max="data.limits.daily_count" :value="data.usage.count" />
          <span>{{ label('riskLeft') }} {{ data.remaining.count }}</span>
        </div>
        <div class="card p-3 grid gap-1 break-all">
          <span>{{ label('riskFees') }}</span>
          <strong class="text-base mono">{{ data.usage.fee }} / {{ data.limits.daily_fee }} USDT</strong>
          <progress class="w-full" :aria-label="label('riskFees')" max="100" :value="data.remaining.fee_percent" />
          <span>{{ label('riskLeft') }} {{ data.remaining.fee }} USDT</span>
        </div>
        <div class="card p-3 grid gap-1">
          <span>{{ label('riskStreak') }}</span>
          <strong class="text-base mono">{{ data.streak }} / {{ data.limits.failures }}</strong>
          <progress class="w-full" :aria-label="label('riskStreak')" :max="data.limits.failures" :value="data.streak" />
          <span>{{ data.stopped!==null ? label('risk_stopped') : label('riskUntilStop')+' '+data.remaining.failures }}</span>
        </div>
      </div>
      <p v-if="data.stopped!==null" role="alert">{{ stamp(data.stopped) }} · {{ label('riskPauseHelp') }}</p>
      <p v-if="!data.remaining.count || data.remaining.fee_over" role="status">{{ label('riskResetHelp') }}</p>
      <div class="card p-3 space-y-2">
        <b>{{ label('riskTrend') }}</b>
        <p><span style="color:#0d9488">●</span> {{ label('repair_state_applied') }} {{ data.usage.days.reduce((sum,d)=>sum+d.applied,0) }} · <span style="color:#d97706">●</span> {{ label('repair_state_blocked') }} {{ data.usage.days.reduce((sum,d)=>sum+d.blocked,0) }}</p>
        <div v-for="day in data.usage.days" :key="day.day" class="flex gap-2 items-center">
          <span class="mono">{{ date(day.day) }}</span>
          <div aria-hidden="true" class="flex flex-1 h-2 rounded overflow-hidden bg-[var(--surface-2)]">
            <span :style="{width:100*day.applied/peak+'%',background:'#0d9488'}"></span>
            <span :style="{width:100*day.blocked/peak+'%',background:'#d97706'}"></span>
          </div>
          <span class="mono">{{ day.applied }} / {{ day.blocked }}</span>
        </div>
      </div>
      <p>{{ label('riskNote') }}</p>
      <form class="grid gap-2" @submit.prevent="submit">
        <div class="grid gap-2 sm:grid-cols-2">
          <label v-for="(max,key) in maxima" :key="key" class="flex justify-between items-center gap-2">
            <span>{{ label('risk_'+key) }} <small v-if="mode==='save'">(1–{{ max }})</small></span>
            <input v-if="mode==='save'" v-model.number="draft[key]" type="number" inputmode="numeric" class="input w-24" min="1" :max="max" required />
            <strong v-else>{{ data.limits[key] }}</strong>
          </label>
        </div>
        <div v-if="mode==='save'" class="card p-3 space-y-1" role="status">
          <b>{{ label(changes.length?'riskPreview':'riskNoChange') }}</b>
          <p v-for="key in changes" :key="key">{{ label('risk_'+key) }} · {{ data.limits[key] }} → {{ draft[key] }}</p>
          <p v-if="!valid">{{ label('risk_invalid') }}</p>
          <p v-for="issue in preview" :key="issue" class="badge badge-warn">{{ label(issue) }}</p>
        </div>
        <p v-if="mode==='reset'" role="status">{{ label('riskResetNote') }}</p>
        <div v-if="auth.isSuperadmin" class="flex flex-wrap gap-2">
          <template v-if="mode">
            <input v-model="password" type="password" autocomplete="current-password" class="input" maxlength="256" required :aria-label="label('repairPassword')" :placeholder="label('repairPassword')" />
            <button type="submit" class="btn btn-sm btn-primary"  :disabled="loading || !password || (mode==='save' && (!valid || !changes.length))">{{ label('riskAction_'+mode) }}</button>
            <button type="button" class="btn btn-sm btn-quiet" :disabled="loading" @click="edit('')">{{ label('repairCancel') }}</button>
          </template>
          <template v-else>
            <button type="button" class="btn btn-sm btn-ghost" :disabled="loading" @click="edit('save')">{{ label('riskEdit') }}</button>
            <button v-if="data.stopped!==null" type="button" class="btn btn-sm btn-ghost" :disabled="loading" @click="edit('reset')">{{ label('riskAction_reset') }}</button>
          </template>
        </div>
      </form>
      <details v-if="data.events.length">
        <summary class="cursor-pointer">{{ label('riskEvents') }}</summary>
        <div v-for="(event,i) in data.events" :key="i" class="mt-2 card p-2">
          <b>{{ stamp(event.at) }} · {{ label('riskAction_'+event.action) }} · v{{ event.version }} <span v-if="event.actor">#{{ event.actor }}</span></b>
          <span v-if="event.triggered" class="badge badge-warn">{{ label('riskAction_stop') }}</span>
          <template v-if="event.previous">
            <p v-for="key in changedLimits(event.previous,event.limits)" :key="key">{{ label('risk_'+key) }} · {{ event.previous[key] }} → {{ event.limits[key] }}</p>
          </template>
        </div>
      </details>
    </div>
  </details>
</template>

<style scoped>
progress { height: 6px; accent-color: #0d9488; }
progress[value="100"] { accent-color: #d97706; }
</style>
