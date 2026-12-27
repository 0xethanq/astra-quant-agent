<script setup lang="ts">
/** 实盘矩阵核心交易工位（资金概览、核心指标、主图表/持仓挂单及因子矩阵） */
import MarketWatch from '../../components/dashboard/MarketWatch.vue';
import DataStatus from '../../components/dashboard/DataStatus.vue';
import BaseCollapse from '../../components/base/BaseCollapse.vue';
import { useLocalStorage } from '../../composables/useLocalStorage';
import { computed, defineAsyncComponent, nextTick, ref, watch } from 'vue';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { symOf } from '../../utils/instId';
import { useI18n } from '../../composables/useI18n';

import KpiRibbon from '../../components/dashboard/KpiRibbon.vue';
import ChartWorkstation from '../../components/dashboard/ChartWorkstation.vue';
import PositionsOrdersPanel from '../../components/dashboard/PositionsOrdersPanel.vue';
import CouncilVerdictRail from '../../components/dashboard/CouncilVerdictRail.vue';

const DecisionSnapshot = defineAsyncComponent(() => import('../../components/dashboard/DecisionSnapshot.vue'));
const FactorMatrix = defineAsyncComponent(() => import('../../components/dashboard/FactorMatrix.vue'));
const RadarDrawer = defineAsyncComponent(() => import('../../components/dashboard/RadarDrawer.vue'));

const store = useDashboardStore();
const { t } = useI18n();

const modes = ['overview', 'chart', 'snapshot'] as const;
const preference = useLocalStorage('astra.desk.view', 'overview');
const mode = computed(() => modes.find(key => key === preference.value) ?? 'overview');
const stale = computed(() => store.isStale || String(store.data?.data_health?.status).toUpperCase() === 'STALE');
const chartPanel = ref<HTMLElement | null>(null);
const chart = ref<InstanceType<typeof ChartWorkstation> | null>(null);
const selectedCycle = ref<any>(null);
const radarMounted = ref(false);
watch(selectedCycle, (val) => {
  if (val) radarMounted.value = true;
});

/** 初始选中：优先当前持仓，其次 BTC */
const pickedSymbol = ref('');
const initialSymbol = computed(() => {
  if (pickedSymbol.value) return pickedSymbol.value;
  const p = store.positions[0];
  return p ? symOf(String(p.instId)) : 'BTC';
});

async function pick(instId: string, focusChart = true) {
  const sym = symOf(instId);
  if (sym) {
    pickedSymbol.value = sym;
    if (mode.value === 'snapshot') preference.value = 'chart';
    await nextTick();
    chart.value?.selectSymbol(sym);
    if (!focusChart && window.matchMedia('(min-width: 1200px)').matches) return;
    chartPanel.value?.focus({ preventScroll: true });
    chartPanel.value?.scrollIntoView({ block: 'nearest' });
  }
}
</script>

<template>
  <div class="w-full terminal desk-page">
    <h1 class="sr-only">{{ t('nav.workspace.desk') }}</h1>
    <DataStatus class="lg:hidden mb-2" />
    <DataGate>
      <p v-if="stale" role="status" class="mb-4 p-3 rounded-lg bg-[var(--warn-bg)] text-[var(--warn)]">
        {{ t('nav.workspace.stale') }}
      </p>
      <KpiRibbon />
      <div role="group" :aria-label="t('nav.workspace.mode')" class="desk-modes">
        <button v-for="key in modes" :key="key" type="button"
          :aria-pressed="mode === key" @click="preference = key">
          {{ t(`nav.workspace.${key}`) }}
        </button>
      </div>
      <div class="mt-4">
        <DecisionSnapshot v-if="mode === 'snapshot'" @pick-symbol="pick" />
        <div v-show="mode !== 'snapshot'" class="grid min-w-0 gap-4" :class="{ 'terminal-grid': mode === 'overview' }">
          <div ref="chartPanel" tabindex="-1" class="flex flex-col min-w-0 min-h-[440px] scroll-mt-24"
            :class="mode === 'chart' ? 'focus-chart' : 'overview-chart'">
            <KeepAlive>
              <ChartWorkstation
                v-if="mode !== 'snapshot'"
                ref="chart"
                @select-symbol="pickedSymbol = $event"
                :initial-symbol="initialSymbol"
                :fill="true"
                chart-height="100%"
              />
            </KeepAlive>
          </div>
          <div v-show="mode === 'overview'" class="min-w-0 flex flex-col gap-4">
            <MarketWatch :symbol="initialSymbol" @pick="pick($event, false)" />
            <PositionsOrdersPanel class="flex-1 max-h-96" scroll-inside @pick-symbol="pick" />
          </div>
        </div>

        <template v-if="mode === 'overview'">
          <CouncilVerdictRail v-if="store.data?.ai_brain_history?.length" class="mt-4" @open-cycle="selectedCycle = $event" />
          <BaseCollapse class="mt-4">
            <template #head>{{ t('dash.matrix.matrix.title') }}</template>
            <FactorMatrix @pick-symbol="pick" />
          </BaseCollapse>
        </template>
      </div>
    </DataGate>

    <!-- 决策白盒审计抽屉（支持从主屏 AI 裁决直达完整多席位辩论） -->
    <RadarDrawer v-if="radarMounted" :cycle="selectedCycle" @close="selectedCycle = null" />
  </div>
</template>

<style scoped>
.terminal-grid > :last-child {
  animation: astra-fade-in var(--dur-base) var(--ease-out);
}
.terminal :deep(.dsh-card-header) {
  padding: 12px 16px;
  border-bottom: 0;
}
@media (max-width: 639px) {
  .terminal :deep(.dsh-card-header) { padding: var(--ds-space-3); }
}
.terminal :deep(.dsh-card) { border-color: var(--line-1); }
.focus-chart { min-height: max(480px, 74dvh); }
@media (min-width: 1200px) {
  .terminal-grid { grid-template-columns: minmax(0, 1fr) clamp(320px, 25vw, 400px); }
  .overview-chart { min-height: 560px; }
}
@media (min-width: 768px) and (max-width: 1199px) {
  .terminal-grid > :last-child { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .overview-chart { min-height: 510px; }
}

.desk-modes {
  display: flex;
  gap: var(--ds-space-5);
  align-items: center;
}
.desk-modes button {
  position: relative;
  min-height: 44px;
  font-size: var(--text-sm);
  transition: color var(--dur-fast) var(--ease-out);
  color: var(--ink-2);
  cursor: pointer;
}
.desk-modes button::after {
  content: '';
  position: absolute;
  inset: auto 25% 2px;
  border-radius: var(--r-pill);
  height: 2px;
  background: var(--ds-color-brand);
  transform: scaleX(0);
  transition: transform var(--dur-base) var(--ease-out);
}
.desk-modes button[aria-pressed="true"]::after { transform: scaleX(1); }
.desk-modes button:hover { color: var(--ink-strong); }
.desk-modes button[aria-pressed="true"] {
  color: var(--ink-strong);
  font-weight: 600;
}
@media (max-width: 639px) {
  .desk-modes { gap: var(--ds-space-2); }
  .desk-modes button { flex: 1 0 auto; font-size: var(--text-xs); }
}
</style>
