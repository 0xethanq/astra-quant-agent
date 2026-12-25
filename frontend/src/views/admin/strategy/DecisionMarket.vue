<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { marketMarkerGroups } from './workbenchLogic';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';

type Candle = [number, string, string, string, string];
interface Context {
  start_ms: number;
  as_of_ms: number;
  candles: Candle[];
  factors: Record<string, string>;
}
interface Position {
  inst_id: string;
  open_ts_ms: number;
  close_ts_ms?: number;
  open_px: string;
  close_px?: string;
}
const props = defineProps<{ cycleId: string; symbols: string[]; positions: Position[] }>();
const { api } = useApi();
const { t } = useI18n();
const selected = ref(props.symbols[0] || '');
const data = ref<Context>();
const busy = ref(false);
const error = ref(false);
watch([() => props.cycleId, selected], async ([id, symbol], _, onCleanup) => {
  let active = true;
  onCleanup(() => { active = false; });
  data.value = undefined;
  error.value = false;
  busy.value = true;
  try {
    const url = `/api/v1/admin/strategy-workbench/trace/cycles/${encodeURIComponent(id)}/market`;
    const next = await api<Context>(`${url}?${new URLSearchParams({ symbol })}`);
    if (active) data.value = next;
  } catch {
    if (active) error.value = true;
  } finally {
    if (active) busy.value = false;
  }
}, { immediate: true });

const events = computed(() => {
  const current = data.value;
  if (!current) return [];
  const result = [{ ms: current.as_of_ms, label: t('admin.decisions.marketDecision'), price: '' }];
  for (const position of props.positions) {
    if (position.inst_id !== selected.value) continue;
    result.push({ ms: position.open_ts_ms, label: t('admin.decisions.marketOpen'), price: position.open_px });
    if (position.close_ts_ms) result.push({
      ms: position.close_ts_ms, label: t('admin.decisions.marketClose'), price: position.close_px || '',
    });
  }
  return result.sort((a, b) => a.ms - b.ms);
});
const chart = computed(() => {
  const current = data.value;
  if (!current?.candles.length) return null;
  const low = Math.min(...current.candles.map(c => Number(c[3])));
  const high = Math.max(...current.candles.map(c => Number(c[2])));
  const y = (price: string) => high === low ? 92 : 164 - (Number(price) - low) / (high - low) * 144;
  const x = (ms: number) => (ms - current.start_ms) / 900000 * 10;
  const marks = marketMarkerGroups(events.value, current.start_ms);
  return { low, high, x, y, marks };
});
</script>

<template>
  <section class="space-y-2 text-xs" :aria-busy="busy">
    <label class="flex items-center gap-2">
      {{ t('admin.decisions.marketTitle') }}
      <select v-model="selected" class="field" :aria-label="t('admin.decisions.marketTitle')">
        <option v-for="symbol in symbols" :key="symbol" :value="symbol">{{ symbol }}</option>
      </select>
    </label>
    <p v-if="error" role="status">{{ t('admin.decisions.marketMissing') }}</p>
    <template v-if="data">
      <div class="flex flex-wrap gap-2 font-mono">
        <span v-for="(value, key) in data.factors" :key="key">{{ key }} · {{ value }}</span>
      </div>
      <svg v-if="chart" viewBox="0 0 480 182" class="w-full" role="img" :aria-label="t('admin.decisions.marketTitle')">
        <g v-for="c in data.candles" :key="c[0]" :transform="`translate(${chart.x(c[0]) + 5},0)`"
          :color="Number(c[4]) >= Number(c[1]) ? 'var(--up)' : 'var(--down)'">
          <title>{{ new Date(c[0]).toISOString() }} · {{ c.slice(1).join(' / ') }}</title>
          <line :y1="chart.y(c[2])" :y2="chart.y(c[3])" stroke="currentColor" />
          <rect x="-3" width="6" :y="Math.min(chart.y(c[1]), chart.y(c[4]))"
            :height="Math.max(1, Math.abs(chart.y(c[1]) - chart.y(c[4])))" fill="currentColor" />
        </g>
        <g v-for="(event, i) in chart.marks" :key="i" :transform="`translate(${event.x},0)`">
          <line y1="16" y2="166" stroke="currentColor" stroke-dasharray="3 3" />
          <text :x="Math.max(24, Math.min(456, event.x)) - event.x" y="12" font-size="10" fill="currentColor" text-anchor="middle">
            {{ event.first === event.last ? event.first : event.first + '–' + event.last }}
          </text>
        </g>
        <text x="480" text-anchor="end" y="179" font-size="10" fill="currentColor">↑ {{ chart.high }}</text>
        <text y="179" font-size="10" fill="currentColor">↓ {{ chart.low }}</text>
      </svg>
      <p v-if="data.candles.length < 48">{{ t('admin.decisions.marketCoverage', undefined, { n: data.candles.length }) }}</p>
      <ol class="font-mono break-words">
        <li v-for="(event, i) in events" :key="i">{{ i + 1 }} · {{ new Date(event.ms).toISOString() }} · {{ event.label }} {{ event.price }}</li>
      </ol>
    </template>
  </section>
</template>
