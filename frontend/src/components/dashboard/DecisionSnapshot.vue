<script setup lang="ts">
import { computed, ref } from 'vue';
import { ChevronRight, ChartCandlestick } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { decisionSummary } from '../../utils/decisionSummary';
import { pairLabel } from '../../utils/instId';
import FactorDrawer from './FactorDrawer.vue';

const emit = defineEmits<{ (e: 'pick-symbol', instId: string): void }>();
const store = useDashboardStore();
const { t } = useI18n();
const selectedId = ref('');
const filter = ref('all');
const rows = computed(() => store.factors.map(factor => ({ factor, ...decisionSummary(factor) })));
const visible = computed(() => rows.value.filter(row => filter.value === 'all' || row.status === filter.value));
const selected = computed(() => store.factors.find(f => f.instId === selectedId.value) ?? null);

function showChart(id: string) {
  selectedId.value = '';
  emit('pick-symbol', id);
}
</script>

<template>
  <section class="snapshot rounded-xl border border-[var(--line-1)] bg-[var(--surface-1)] p-4 sm:p-6">
    <div class="flex flex-wrap items-center justify-between gap-3 pb-4">
      <div>
        <h2 class="text-base font-semibold">{{ t('nav.workspace.snapshot') }}</h2>
        <p class="text-[var(--ink-2)] mt-1">{{ t('nav.workspace.intent') }}</p>
      </div>
      <select v-model="filter" class="field sm:max-w-48" :aria-label="t('nav.workspace.filter')">
        <option v-for="key in ['all', 'blocked', 'omitted', 'wait', 'long', 'short', 'unknown']"
          :key="key" :value="key">{{ t(`nav.workspace.${key}`) }}</option>
      </select>
    </div>
    <div v-for="row in visible" :key="row.factor.instId"
      class="flex items-center gap-2 border-t border-[var(--line-1)] py-2">
      <button type="button" class="summary-row" @click="selectedId = row.factor.instId">
        <strong class="font-mono">{{ pairLabel(row.factor.instId) }}</strong>
        <span class="badge" :class="{ 'badge-warn': row.status === 'blocked' }">{{ t(`nav.workspace.${row.status}`) }}</span>
        <span class="line-clamp-2 break-words text-[var(--ink-2)]">{{ row.reason || '—' }}</span>
        <ChevronRight class="justify-self-end" :size="14" aria-hidden="true" />
      </button>
      <button type="button" class="btn btn-ghost btn-icon" :title="t('nav.workspace.chart')"
        :aria-label="pairLabel(row.factor.instId) + ' ' + t('nav.workspace.chart')" @click="showChart(row.factor.instId)">
        <ChartCandlestick :size="16" aria-hidden="true" />
      </button>
    </div>
    <p v-if="!visible.length" class="py-8 text-center text-[var(--ink-2)]" role="status">{{ t('nav.workspace.noData') }}</p>
    <FactorDrawer :factor="selected" @close="selectedId = ''" @pick-symbol="showChart" />
  </section>
</template>

<style scoped>
.snapshot { animation: astra-fade-in var(--dur-base) var(--ease-out); }
.summary-row {
  display: grid;
  flex: 1;
  min-width: 0;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  justify-items: start;
  text-align: left;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border-radius: var(--r-ctl);
  cursor: pointer;
  transition: background-color var(--dur-fast) var(--ease-out);
}
.summary-row:hover { background: var(--surface-2); }
@media (min-width: 768px) {
  .summary-row { grid-template-columns: minmax(124px, 18%) 132px minmax(0, 1fr) auto; }
}
</style>
