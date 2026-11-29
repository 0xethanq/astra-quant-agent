<script setup lang="ts">
/**
 * MatrixView.vue · AstraQuant 实盘矩阵核心交易工位
 * 从零重新设计信息层级与工位排布：
 * 1. 资金概览与图表全屏入口
 * 2. 核心指标 HUD 区域（低饱和黑白分层卡片）
 * 3. 首屏直达核心工位：左侧主图表 + 右侧持仓挂单与 OKX 账户
 * 4. 底部 7 梯队微观结构因子矩阵
 */
import { computed, ref } from 'vue';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { symOf } from '../../utils/instId';
import { useI18n } from '../../composables/useI18n';

import KpiRibbon from '../../components/dashboard/KpiRibbon.vue';
import ChartWorkstation from '../../components/dashboard/ChartWorkstation.vue';
import PositionsOrdersPanel from '../../components/dashboard/PositionsOrdersPanel.vue';
import CouncilVerdictRail from '../../components/dashboard/CouncilVerdictRail.vue';
import FactorMatrix from '../../components/dashboard/FactorMatrix.vue';
import RadarDrawer from '../../components/dashboard/RadarDrawer.vue';

const store = useDashboardStore();
const { t } = useI18n();

const chart = ref<InstanceType<typeof ChartWorkstation> | null>(null);
const selectedCycle = ref<any>(null);

/** 初始选中：优先当前持仓，其次 BTC */
const initialSymbol = computed(() => {
  const p = store.positions[0];
  return p ? symOf(String(p.instId)) : 'BTC';
});

function pick(instId: string) {
  const sym = String(instId || '').split('-')[0].toUpperCase();
  if (sym) chart.value?.selectSymbol(sym);
}
</script>

<template>
  <div class="w-full">
    <h1 class="sr-only">{{ t('dash.matrix.title') }}</h1>

    <DataGate>
      <!-- 无边框开放式 Portfolio Hero Strip -->
      <KpiRibbon />

      <!-- 舒展留白双区工作台：色调分层区块 + 大间距留白取代硬切线 -->
      <div class="space-y-6 mt-6">
        <div class="grid grid-cols-1 gap-6 xl:grid-cols-12 items-stretch">
          <div class="xl:col-span-8 flex flex-col min-h-[440px] xl:min-h-[660px]">
            <ChartWorkstation
              ref="chart"
              :initial-symbol="initialSymbol"
              :fill="true"
              chart-height="100%"
            />
          </div>
          <div class="xl:col-span-4 flex flex-col gap-5">
            <PositionsOrdersPanel class="flex-1" @pick-symbol="pick" />
            <CouncilVerdictRail class="shrink-0" @open-cycle="selectedCycle = $event" />
          </div>
        </div>

        <!-- 7 梯队微观结构因子矩阵（独立色调面板） -->
        <FactorMatrix @pick-symbol="pick" />
      </div>
    </DataGate>

    <!-- 决策白盒审计抽屉（支持从主屏 AI 裁决直达完整多席位辩论） -->
    <RadarDrawer :cycle="selectedCycle" @close="selectedCycle = null" />
  </div>
</template>
