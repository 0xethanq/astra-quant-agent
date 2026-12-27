<script setup lang="ts">
import { ref } from 'vue'
import { useRoute } from 'vue-router'
import { useInsights } from './useInsights'
const { auth, call, label, error, loading } = useInsights()
const route = useRoute()
const data = ref<any>()
const selected = ref<string[]>([])
const models = ref(['',''])
const promptTest = ref(false)
const repeats = ref(1)
const rate = ref('')
const budget = ref('')
const comparison = ref<any>()
const job = ref<any>()
const confirmed = ref(false)
async function load() {
  data.value = await call('lab')
  if (data.value) {
    job.value = data.value.runs.find((r:any)=>r.id===route.query.run) || data.value.runs[0]
    selected.value = []
    confirmed.value = false
    comparison.value = null
  }
}
async function compare() {
  comparison.value = await call('compare?' + new URLSearchParams({a:selected.value[0], b:selected.value[1]}))
}
async function prepare() {
  confirmed.value = false
  const draft = await call('prepare',{cases:selected.value, models:promptTest.value?[models.value[0],models.value[0]]:models.value,prompt_test:promptTest.value, repeats:repeats.value,rate:rate.value,budget:budget.value})
  if (draft) {
    job.value = draft
    data.value.runs.unshift(job.value)
  } else {
    job.value = undefined
  }
}
async function retryPreview() {
  const previous = job.value
  const last = previous.results.at(-1)
  const index = previous.state === 'interrupted' ? previous.results.length : last?.index
  if (index == null) return
  selected.value = [previous.case_ids[Math.floor(index / (2 * previous.repeats))]]
  models.value = [...previous.models]
  promptTest.value = previous.models[0] === previous.models[1]
  repeats.value = 1
  rate.value = previous.rate
  budget.value = previous.budget
  comparison.value = null
  await prepare()
}
async function removeCase(cycleId: string) {
  const res = await call('cases/' + encodeURIComponent(cycleId), undefined, 'DELETE')
  if (res) {
    selected.value = selected.value.filter(id => id !== cycleId)
    comparison.value = null
    await load()
  }
}
async function step(stop: boolean) {
  const result = await call('runs/'+job.value.id,{index:job.value.results.length,confirm:confirmed.value,stop})
  confirmed.value = false
  if (result) {
    Object.assign(job.value,result)
  }
}
function opened(e:Event) {
  if ((e.target as HTMLDetailsElement).open) void load()
}
</script>
<template>
  <details class="card p-4 text-sm space-y-3" :open="route.query.lab==='1'" @toggle.self="opened">
    <summary class="cursor-pointer font-semibold">{{ label('lab') }}</summary>
    <p>{{ label('labNote') }} <RouterLink to="/admin/logs/decisions">{{ label('recent') }} ↗</RouterLink></p>
    <button type="button" class="btn btn-sm btn-quiet" :disabled="loading" @click="load">{{ label('refresh') }}</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="data?.cases.length">
      <div class="max-h-64 overflow-auto">
        <div v-for="c in data.cases" :key="c.id" class="flex gap-2 p-2 items-center justify-between break-all">
          <label class="flex gap-2 items-center min-w-0">
            <input v-model="selected" type="checkbox" class="disabled:opacity-50 disabled:cursor-not-allowed" :value="c.id" :disabled="loading" @change="comparison=null" />
            <span>{{ new Date(c.at).toISOString() }} · {{ c.version || '—' }} · {{ c.id }} · {{ c.tokens }} tokens · {{ c.latency ?? '—' }} ms
              <span v-if="!Object.keys(c.features).length">{{ label('readOnly') }}</span>
            </span>
          </label>
          <button v-if="auth.isSuperadmin" type="button" class="btn btn-sm btn-quiet shrink-0" :disabled="loading" @click="removeCase(c.id)">{{ label('deleteCase') }}</button>
        </div>
      </div>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || selected.length!==2" @click="compare">{{ label('compare') }}</button>
      <div v-if="comparison">
        <p v-if="!comparison.comparable" class="text-[var(--warn)]">{{ label('different') }}</p>
        <p v-for="row in comparison.rows" :key="row.symbol">{{ row.symbol }} · {{ row.a ?? '—' }} → {{ row.b ?? '—' }}</p>
      </div>
      <details v-if="auth.isSuperadmin">
        <summary class="cursor-pointer">{{ label('paid') }}</summary>
        <p class="my-2">{{ label('policy') }}</p>
        <label><input v-model="promptTest" type="checkbox" class="disabled:opacity-50 disabled:cursor-not-allowed" :disabled="loading" /> {{ label('promptTest') }}</label>
        <div class="grid sm:grid-cols-2 gap-3">
          <label v-for="(_,i) in models.slice(0,promptTest?1:2)" :key="i" class="field-stack">{{ label(i?'candidate':'baseline') }}
            <select v-if="data.available_models?.length" v-model="models[i]" :aria-label="label(i?'candidate':'baseline')" class="field" :disabled="loading">
              <option value="">{{ label('selectModel') }}</option>
              <option v-for="m in data.available_models" :key="m.id" :value="m.id">{{ m.id }} · {{ m.api_format }}</option>
            </select>
            <input v-else v-model.trim="models[i]" class="field" />
          </label>
          <label class="field-stack">{{ label('rate') }}<input v-model.trim="rate" inputmode="decimal" class="field" /></label>
          <label class="field-stack">{{ label('budget') }}<input v-model.trim="budget" inputmode="decimal" class="field" /></label>
          <label class="field-stack">{{ label('repeats') }}<input v-model.number="repeats" type="number" inputmode="numeric" min="1" max="3" class="field" /></label>
        </div>
        <button type="button" class="btn btn-ghost btn-sm mt-2" :disabled="loading || !selected.length || selected.length>5 || !rate || !budget || !models[0] || (!promptTest && !models[1])" @click="prepare">{{ label('prepare') }}</button>
      </details>
      <select v-if="data.runs.length" :value="data.runs.indexOf(job)" :aria-label="label('history')" class="field max-w-full" :disabled="loading" @change="job=data.runs[Number(($event.target as HTMLSelectElement).value)];confirmed=false">
        <option v-for="(r,i) in data.runs" :key="r.id" :value="i">{{ new Date(r.created).toISOString() }} · {{ r.models.join(' / ') }}</option>
      </select>
      <section v-if="job" class="space-y-2 break-all">
        <b>{{ job.models.join(' / ') }} · {{ label(job.state) }} · {{ job.results.length }}/{{ job.calls }} · {{ label('estimate') }} ${{ job.reserve }} / ${{ job.budget }}</b>
        <details><summary class="cursor-pointer">{{ label('outbound') }}</summary>
          <p>A · {{ job.prompt }}</p>
          <p v-if="job.candidate_prompt!==job.prompt">B · {{ job.candidate_prompt }}</p>
          <p v-for="c in data.cases.filter((x:any)=>job.case_ids.includes(x.id))" :key="c.id" class="text-xs mono">{{ c.id }} · {{ JSON.stringify(c.features) }}</p>
        </details>
        <template v-if="auth.isSuperadmin && ['draft','ready'].includes(job.state)">
          <label class="block"><input v-model="confirmed" type="checkbox" class="disabled:opacity-50 disabled:cursor-not-allowed" :disabled="loading" /> {{ label('consent') }} · {{ job.models[job.results.length%2] }}</label>
          <button type="button" class="btn btn-primary btn-sm" :disabled="loading || !confirmed" @click="step(false)">{{ label('send') }}</button>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="step(true)">{{ label('stop') }}</button>
        </template>
        <template v-if="auth.isSuperadmin && (job.state==='interrupted' || (job.state==='stopped' && job.results.length))">
          <p>{{ label('retryNote') }}</p>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="retryPreview">{{ label('retryPreview') }}</button>
        </template>
        <p v-for="r in job.results" :key="r.index" class="p-2 bg-[var(--surface-2)] rounded-lg">{{ r.index%2?'B':'A' }} · {{ r.case }} · {{ r.model }} · {{ label(r.status) }} · {{ r.latency }} ms · ${{ r.cost ?? '—' }}<br />
          {{ r.labels }} <span v-if="r.changed?.length">{{ label('changed') }} {{ r.changed.join(', ') }}</span>
          <span v-if="r.conflicts?.length">{{ label('conflicts') }} {{ r.conflicts.join(', ') }}</span>
          <span v-if="r.unstable">{{ label('unstable') }}</span>
        </p>
      </section>
    </template>
  </details>
</template>
