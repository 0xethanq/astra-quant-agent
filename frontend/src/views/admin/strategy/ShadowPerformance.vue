<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { fmtDateTime } from '../../../utils/format';
import { formatSignedNumber, formatSignedPct, type ComparisonWindow, type ShadowComparison } from './workbenchLogic';

const props = defineProps<{
  report: ShadowComparison;
  daily: ShadowComparison;
  names: Record<string,string>;
  busy: boolean;
  canPromote?: boolean;
  historical?: boolean;
}>();
const emit = defineEmits<{ select: [window: ComparisonWindow]; promote: [id: string] }>();
const { t } = useI18n();
const { activeTz } = useTimezone();
const stamp = (ts: number) => fmtDateTime(ts, activeTz.value);
const windows: ComparisonWindow[] = ['common', '24h', '7d', '30d'];
const periods = computed(() => ({
  common: t('admin.strategy.period.common'),
  '24h': t('admin.strategy.period.24h'),
  '7d': t('admin.strategy.period.7d'),
  '30d': t('admin.strategy.period.30d'),
}));
const colors = ['#1898da', '#16aa86', '#b07aec', '#ed6788', '#a38d29'];
const label = (key: string) => {
  if (key === 'primary' && props.report.simulated_id) return t('admin.strategy.mirror');
  if (key.startsWith('sim-mirror-')) return t('admin.strategy.mirror');
  if (key.startsWith('sim-lock-')) return t('admin.strategy.lockTrial');
  if (key.startsWith('sim-confirm-')) return t('admin.strategy.confirmTrial');
  if (key.startsWith('sim-half-')) return t('admin.strategy.halfDistance');
  return props.names[key] || key.slice(0, 8);
};
const hover = ref<number | null>(null);
const hidden = ref(new Set<string>());
const lines = computed(() => Object.entries(props.report.rows).map(([key, row]) => {
  const index = props.report.ranking.indexOf(key);
  return { key, color: key === 'primary' ? 'var(--accent)' : colors[index % colors.length], ...row };
}));
const visible = computed(() => lines.value.filter(line => !hidden.value.has(line.key)));
watch(() => lines.value.map(line => line.key).join(','), () => {
  if (!visible.value.length) hidden.value.clear();
  hover.value = null;
});
function toggleLine(key: string) {
  if (hidden.value.has(key)) hidden.value.delete(key);
  else if (visible.value.length > 1) hidden.value.add(key);
}
const hasBaseline = computed(() => Boolean(props.report.rows.primary));
const overlaps = computed(() => {
  // Every curve uses the same timestamps. Group equal values only while visible.
  const groups = new Map<string, string[]>();
  for (const line of visible.value) {
    const values = line.curve.map(([, value]) => value).join(',');
    if (!groups.has(values)) groups.set(values, []);
    groups.get(values)!.push(label(line.key));
  }
  return [...groups.values()].filter(group => group.length > 1);
});
const duration = computed(() => {
  const minutes = Math.max(0, Math.round((Number(props.report.end_ms) - Number(props.report.start_ms)) / 60000));
  return t('admin.strategy.actualWindow', undefined, { hours: Math.floor(minutes / 60), minutes: minutes % 60 });
});
const ranked = computed(() => props.report.ranking.map(key => ({ key, ...props.report.rows[key]! })));
const bounds = computed(() => {
  const values = visible.value.flatMap(line => line.curve.map(pair => pair[1]));
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  const pad = Math.max(0.01, (high - low) * 0.1);
  return { min: low - pad, max: high + pad };
});
const y = (value: number) => 180 * (bounds.value.max - value) / (bounds.value.max - bounds.value.min);
const x = (ts: number) => 960 * (ts - Number(props.report.start_ms)) / Math.max(1, Number(props.report.end_ms) - Number(props.report.start_ms));
const ticks = computed(() => lines.value[0]?.curve.map(([ts]) => ts) || []);
const index = computed(() => {
  const list = ticks.value;
  if (hover.value == null) return list.length - 1;
  const nearest = list.findIndex(ts => x(ts) >= Number(hover.value));
  return nearest < 0 ? list.length - 1 : nearest;
});
function move(event: PointerEvent) {
  const box = (event.currentTarget as SVGElement).getBoundingClientRect();
  hover.value = 960 * (event.clientX - box.left) / box.width;
}
</script>

<template>
  <section class="card perf-panel">
    <div class="perf-head">
      <h2>{{ t(historical || !hasBaseline ? 'admin.strategy.historical' : 'admin.strategy.runCompareTitle') }}</h2>
      <div class="perf-options">
        <button v-for="w in windows" :key="w" type="button" class="btn btn-sm"
          :class="report.window === w ? 'btn-primary' : 'btn-ghost'" :aria-pressed="report.window === w"
          :disabled="busy" @click="emit('select', w)">{{ periods[w] }}</button>
      </div>
    </div>
    <p v-if="!hasBaseline" role="status">{{ t('admin.strategy.baselinePending') }}</p>
    <template v-if="lines.length && report.start_ms && report.end_ms">
      <div v-if="hasBaseline && ranked.length">
        <div v-for="item in ranked" :key="item.key" class="perf-rank">
          <div>
            <strong>#{{ item.rank }} · {{ label(item.key) }}</strong>
            <strong class="mono">{{ formatSignedPct(item.return_pct) }}</strong>
            <span v-if="item.alpha_pct != null">{{ t('admin.strategy.runCompareColAlpha') }} {{ formatSignedNumber(item.alpha_pct) }} pp</span>
          </div>
          <div>
            <span>{{ t('admin.strategy.runCompareColCost') }} {{ '$' + item.cost_usd }}</span>
            <span>{{ t('admin.strategy.runDivergenceBtn') }} {{ item.divergences }}</span>
            <span v-if="item.samples">{{ t('admin.strategy.windowEvidence', undefined, {
              samples: item.samples, ok: item.successful ?? '—', due: item.due ?? '—', compared: item.compared ?? '—',
              gaps: item.gaps ?? '—', events: item.events ?? '—',
            }) }}</span>
            <span v-if="item.observation_only" class="badge badge-warn">{{ t('admin.strategy.observeOnly') }}</span>
            <button v-if="canPromote && !item.key.startsWith('sim-') && !item.observation_only" type="button" class="btn btn-ghost btn-sm" :disabled="busy"
              @click="emit('promote', item.key)">{{ t('admin.strategy.runSetPrimaryBtn') }}</button>
          </div>
        </div>
      </div>
      <small>{{ duration }}</small>
      <p v-for="group in overlaps" :key="group.join(',')" class="perf-overlap">
        {{ t('admin.strategy.overlap', undefined, { count: group.length, names: group.join(' / ') }) }}
      </p>
      <div class="perf-plot">
        <span class="mono">{{ bounds.max.toFixed(2) }}%</span>
        <span class="mono">{{ bounds.min.toFixed(2) }}%</span>
        <svg viewBox="0 0 960 180" preserveAspectRatio="none" role="img" :aria-label="t('admin.strategy.runCompareColCurve')"
          @pointermove="move" @pointerleave="hover = null">
          <line x1="0" x2="960" :y1="y(0)" :y2="y(0)" stroke="currentColor" stroke-dasharray="4 4" opacity=".35" />
          <polyline v-for="(line, i) in visible" :key="line.key" :stroke="line.color" fill="none"
            :stroke-dasharray="i ? '8 ' + (visible.length * 8 - 8) : undefined" :stroke-dashoffset="-i * 8"
            :stroke-width="line.key === 'primary' ? 3 : 2" vector-effect="non-scaling-stroke"
            :points="line.curve.map(([ts, value]) => [x(ts), y(value)].join(',')).join(' ')" />
          <line v-if="hover != null && ticks[index]" :x1="x(ticks[index]!)" :x2="x(ticks[index]!)" y1="0" y2="180" stroke="currentColor" opacity=".5" />
        </svg>
      </div>
      <div class="perf-head mono"><span>{{ stamp(report.start_ms) }}</span><span>{{ stamp(report.end_ms) }}</span></div>
      <div class="perf-options">
        <strong v-if="hover != null && ticks[index]">{{ stamp(ticks[index]!) }}</strong>
        <button v-for="line in lines" :key="line.key" type="button" class="btn btn-ghost btn-sm perf-legend"
          :aria-pressed="!hidden.has(line.key)" :disabled="!hidden.has(line.key) && visible.length === 1"
          @click="toggleLine(line.key)">
          <b :style="{color: line.color}">●</b> {{ label(line.key) }}
          <strong class="mono">{{ formatSignedPct(line.curve[index]?.[1]) }}</strong>
        </button>
      </div>
      <small v-if="hasBaseline">{{ t('admin.strategy.rankHint') }}</small>
    </template>
    <p v-else role="status">{{ t('admin.strategy.noSamples') }}</p>
    <details>
      <summary>{{ t('admin.strategy.dailyTitle') }} · {{ daily.day }} UTC+8</summary>
      <p v-if="!daily.ranking.length">{{ t('admin.strategy.noYesterday') }}</p>
      <template v-else>
        <p v-if="daily.rows.primary">{{ t('admin.strategy.runRolePrimary') }} {{ daily.primary_id ? label(daily.primary_id) : '' }} {{ formatSignedPct(daily.rows.primary.return_pct) }}</p>
        <ol>
          <li v-for="(key, i) in daily.ranking" :key="key" :value="daily.rows[key]?.rank ?? i + 1">
            <strong>{{ label(key) }}</strong> · {{ formatSignedPct(daily.rows[key]?.return_pct) }} ·
            {{ t('admin.strategy.runCompareColDd') }} {{ daily.rows[key]?.drawdown_pct }}% ·
            {{ t('admin.strategy.runDivergenceBtn') }} {{ daily.rows[key]?.divergences }} ·
            {{ t('admin.strategy.calls') }} {{ daily.rows[key]?.calls }} · {{ '$' + daily.rows[key]?.cost_usd }}
          </li>
        </ol>
      </template>
    </details>
  </section>
</template>

<style scoped>
.perf-panel { display:grid; gap:var(--ds-space-3); padding:var(--ds-space-4); font-size:var(--text-xs); }
.perf-head,.perf-options { display:flex; flex-wrap:wrap; align-items:center; gap:var(--ds-space-2); }
.perf-head { justify-content:space-between; }
.perf-head h2 { font-size:var(--text-md); margin:0; }
.perf-rank,.perf-rank > div { display:flex; align-items:center; flex-wrap:wrap; gap:var(--ds-space-2); overflow-wrap:anywhere; }
.perf-rank { justify-content:space-between; border-bottom:1px solid var(--ds-color-border-subtle); padding-block:var(--ds-space-2); }
.perf-legend { white-space:normal; min-height:32px; height:auto; overflow-wrap:anywhere; }
.perf-legend[aria-pressed="false"] { opacity:.6; text-decoration:line-through; }
.perf-plot { display:grid; grid-template-columns:auto 1fr; gap:var(--ds-space-2); color:var(--ds-color-text-description); }
.perf-plot svg { grid-column:2; grid-row:1/3; width:100%; height:11rem; }
.perf-plot span:nth-child(2) { align-self:end; }
.perf-panel summary { cursor:pointer; font-weight:600; }
.perf-panel li { margin-top:var(--sp-2); }
.perf-panel small,.perf-panel p { color:var(--ds-color-text-description); font-size:inherit; margin:0; }
.perf-overlap { overflow-wrap:anywhere; }
@media (max-width:760px) {
  .perf-panel .btn { min-height:40px; height:auto; }
  .perf-panel { padding:var(--ds-space-3); }
}
</style>
