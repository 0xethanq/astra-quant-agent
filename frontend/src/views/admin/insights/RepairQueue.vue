<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useTimezone } from '../../../composables/useTimezone'
import { fmtDateTime } from '../../../utils/format'
import { useInsights } from './useInsights'

defineProps<{ automatic:boolean, busy:boolean }>()
const emit = defineEmits<{ review:[order:string], applied:[] }>()
type Attempt = { at:number, status:'equal'|'different'|'unknown', automatic:boolean, reasons:string[] }
type Repair = {
  policy?:{level:'standard'|'warning'|'blocked', version:number, blocked:string[], elevated:string[], requested:string} | null,
  hold?:string, tracking?:boolean, review?:{ attempts:number, recent:Attempt[] } | null,
  id:string, order:string, exchange_id:string, symbol:string, state:'pending'|'applied'|'rejected'|'expired'|'blocked',
  requester:number, reviewer:number|null, created:number, expires:number, decided:number|null,
  changes:Record<string,{before:string|null, after:string|null, delta:string|null}>
}
const { auth, call, label, loading, error } = useInsights()
const { activeTz } = useTimezone()
const stamp = (ms:number) => fmtDateTime(ms, activeTz.value)
const items = ref<Repair[]>([])
const offset = ref(0)
const selected = ref('')
const password = ref('')
const panel = ref<HTMLDetailsElement>()

function cancel() {
  selected.value = ''
  password.value = ''
}
async function load(start = 0) {
  if (loading.value) return
  cancel()
  const rows = await call<Repair[]>('repairs?offset=' + start)
  if (rows) {
    items.value = rows
    offset.value = start
  }
}
async function propose(key:string, at:number) {
  if (loading.value) return
  cancel()
  if (panel.value) {
    panel.value.open = true
    panel.value.scrollIntoView({block:'nearest'})
  }
  const proposal = await call<Repair>('repairs',{key,at})
  if (proposal) {
    await load()
    const current = items.value.find(row => row.id === proposal.id) ?? proposal
    items.value = [current, ...items.value.filter(row => row.id !== proposal.id)]
  }
}
async function decide(row:Repair, approve:boolean) {
  if (loading.value || (approve && row.hold) || (approve && (selected.value !== row.id || !password.value))) return
  const body = approve ? { approve, admin_password:password.value } : { approve }
  cancel()
  const updated = await call<Repair>('repairs/' + row.id,body)
  if (updated) {
    items.value = items.value.map(item => item.id === updated.id ? updated : item)
    if (updated.state === 'applied') emit('applied')
  }
}
function refresh() {
  if (panel.value?.open && !selected.value && !error.value) void load(offset.value)
}
defineExpose({ propose, loading, refresh, reload: () => load(offset.value) })
onMounted(() => void load())
</script>

<template>
  <details ref="panel" class="rounded-lg bg-[var(--surface-2)] p-3" @toggle.self="panel?.open ? load() : cancel()">
    <summary class="cursor-pointer font-semibold">{{ label('repairQueue') }}
      <span v-if="loading" role="status">{{ label('loading') }}</span>
      <span v-if="error" role="status" class="badge badge-warn">{{ label('reviewUnavailable') }}</span>
    </summary>
    <p class="my-2 text-xs">{{ label('repairPolicy') }}</p>
    <button type="button" class="btn btn-sm btn-ghost" :disabled="loading" @click="load()">{{ label('refresh') }}</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="!items.length && !error && !loading" role="status">{{ label('repairEmpty') }}</p>
    <article v-for="row in items" :key="row.id" class="card p-3 mt-2 space-y-2 break-all">
      <strong>{{ row.symbol }} · {{ label('repair_state_' + row.state) }}</strong>
      <div v-if="row.policy" class="text-xs space-y-1">
        <span class="badge" :class="{'badge-warn':row.policy.level!=='standard'}">{{ label('repairRisk_'+row.policy.level) }}</span>
        <span> · {{ label('repairRequested') }} {{ row.policy.requested }} · {{ label('repairRules') }} v{{ row.policy.version }}</span>
        <p v-for="reason in row.policy.blocked" :key="reason">{{ label('repairBlock_'+reason) }}</p>
        <p v-for="reason in row.policy.elevated" :key="reason">{{ label('repairWarning_'+reason) }}</p>
      </div>
      <p v-else-if="row.state==='pending'" role="status">{{ label('repair_policy_changed') }}</p>
      <p class="text-xs mono">{{ row.order }} · {{ row.exchange_id }}</p>
      <p class="text-xs">{{ label('repairRequester') }} #{{ row.requester }} · {{ stamp(row.created) }}
        <span v-if="row.decided"> · {{ label('repairReviewer') }} #{{ row.reviewer }} · {{ stamp(row.decided) }}</span>
        <span v-else-if="row.state!=='blocked'"> · {{ label('repairExpiry') }} {{ stamp(row.expires) }}</span>
      </p>
      <div class="grid grid-cols-4 gap-1 text-xs">
        <b>{{ label('fillCheck') }}</b><b>{{ label('repairBefore') }}</b><b>{{ label('repairAfter') }}</b><b>{{ label('fillDelta') }}</b>
        <template v-for="(change,field) in row.changes" :key="field">
          <span>{{ label('repair_' + field) }}</span><span>{{ change.before ?? '—' }}</span>
          <span>{{ change.after ?? '—' }}</span><span>{{ change.delta ?? '—' }}</span>
        </template>
      </div>
      <div v-if="row.state==='applied'" class="space-y-2 text-xs">
        <p class="mono">{{ label('repairId') }} · {{ row.id }}</p>
        <template v-if="row.review">
          <strong role="status" :class="{'badge badge-warn':row.review.recent[0].status!=='equal'}">
            {{ label('repairResult') }} · {{ label('fill_'+row.review.recent[0].status) }} · {{ stamp(row.review.recent[0].at) }}
          </strong>
          <details>
            <summary class="cursor-pointer">{{ label('repairAttempts') }} {{ row.review.attempts }} · {{ label('repairRecent') }}</summary>
            <ol>
              <li v-for="(attempt,index) in row.review.recent" :key="index" class="mt-1">
                {{ stamp(attempt.at) }} · {{ label(attempt.automatic?'repairAuto':'repairManual') }} · {{ label('fill_'+attempt.status) }}
                <p v-for="reason in attempt.reasons" :key="reason">{{ label(reason) }}</p>
              </li>
            </ol>
          </details>
        </template>
        <p v-if="!row.tracking && !row.review">{{ label('repairNoReview') }}</p>
        <template v-if="row.tracking">
          <p role="status">{{ label(automatic?'repairRecheck':'repairManualOnly') }}</p>
          <button v-if="auth.isSuperadmin" type="button" class="btn btn-sm btn-ghost" :disabled="busy || loading" @click="emit('review',row.order)">{{ label('reviewAgain') }}</button>
        </template>
      </div>
      <p v-if="row.hold" role="status" class="badge badge-warn">{{ label(row.hold) }}</p>
      <div v-if="auth.isSuperadmin && row.state==='pending'" class="flex flex-wrap items-center gap-2">
        <template v-if="selected===row.id">
          <input v-model="password" type="password" autocomplete="current-password" maxlength="256" class="input" :aria-label="label('repairPassword')" :placeholder="label('repairPassword')" />
          <button type="button" class="btn btn-sm btn-primary" :disabled="loading || !password" @click="decide(row,true)">{{ label('repairApply') }}</button>
          <button type="button" class="btn btn-sm btn-quiet" @click="cancel()">{{ label('repairCancel') }}</button>
        </template>
        <template v-else>
          <button v-if="row.policy" :disabled="loading || !!row.hold" type="button" class="btn btn-sm btn-ghost" @click="cancel(); selected=row.id">{{ label('repairReview') }}</button>
          <button type="button" class="btn btn-sm btn-quiet" :disabled="loading" @click="decide(row,false)">{{ label('repairReject') }}</button>
        </template>
      </div>
    </article>
    <div v-if="offset || items.length>=20" class="mt-2 flex gap-2">
      <button type="button" class="btn btn-sm btn-quiet" :disabled="loading || !offset" @click="load(offset-20)">{{ label('prev') }}</button>
      <button type="button" class="btn btn-sm btn-quiet" :disabled="loading || items.length<20" @click="load(offset+20)">{{ label('next') }}</button>
    </div>
  </details>
</template>
