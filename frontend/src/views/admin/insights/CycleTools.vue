<script setup lang="ts">
import { ref } from 'vue'
import { useInsights } from './useInsights'
const props = defineProps<{ cycle: string, symbols: string[] }>()
const { auth, label, loading, error, call } = useInsights()
const symbol = ref(props.symbols[0])
const saved = ref(false)
const check = ref<any>()
async function save() {
  saved.value = !!await call('cases', { cycle: props.cycle })
}
async function inspect() {
  check.value = await call('check?' + new URLSearchParams({cycle:props.cycle, symbol:symbol.value}))
}
</script>
<template>
  <section class="space-y-2 text-sm">
    <div class="flex items-center gap-2 flex-wrap">
      <button v-if="auth.isSuperadmin && !saved" type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="save">{{ label('capture') }}</button>
      <RouterLink v-if="saved" class="btn btn-ghost btn-sm" to="/admin/llm?lab=1">{{ label('lab') }} ↗</RouterLink>
      <template v-if="symbols.length">
        <select v-model="symbol" :aria-label="label('symbol')" class="field" :disabled="loading" @change="check=null"><option v-for="s in symbols" :key="s">{{ s }}</option></select>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="inspect">{{ label('check') }}</button>
      </template>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="check" role="status">{{ check.symbol }} · {{ label(check.status) }} · {{ check.checked.join(' / ') }} · {{ label('samples') }} {{ check.samples }} · {{ label('news') }} {{ check.late_news }} / {{ check.news_unknown }}
      <span v-if="check.at">{{ new Date(check.at).toISOString() }} {{ check.field }}</span>
    </p>
  </section>
</template>
