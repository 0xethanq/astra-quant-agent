<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { RefreshCw } from 'lucide-vue-next';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';
import FactorComposerPanel from './FactorComposerPanel.vue';
import StrategyPackageExportModal from './StrategyPackageExportModal.vue';
import type { BuiltinFeatureMeta, PackageKind, StrategyRules } from './strategyHubLogic';

defineProps<{
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'apply-rules', rules: StrategyRules): void;
}>();

const { api } = useApi();
const { t, locale } = useI18n();
const toast = useToast();

const builtinFeatures = ref<BuiltinFeatureMeta[]>([]);
const snapshotTime = ref('');
const snapshotInstruments = ref<Record<string, any>[]>([]);
const snapshotLoading = ref(false);
const snapshotError = ref('');

const exportModalOpen = ref(false);
const exportKind = ref<PackageKind>('factor_set');
const exportTargetId = ref('');
const exportDefaultName = ref('');

const isZh = computed(() => locale.value.startsWith('zh'));

function openExportModal(item: { kind: PackageKind; id: string; name: string }) {
  exportKind.value = item.kind;
  exportTargetId.value = item.id;
  exportDefaultName.value = item.name;
  exportModalOpen.value = true;
}

async function loadCatalogAndSnapshot() {
  snapshotLoading.value = true;
  snapshotError.value = '';
  try {
    const [hubRes, snapRes] = await Promise.all([
      api('/api/v1/admin/strategy-hub/factors') as Promise<{ builtin_features?: BuiltinFeatureMeta[] }>,
      api('/api/v1/cache/factors').catch((err) => {
        snapshotError.value = err instanceof Error ? err.message : String(err);
        return null;
      }) as Promise<Record<string, any> | null>,
    ]);
    builtinFeatures.value = Array.isArray(hubRes?.builtin_features) ? hubRes.builtin_features : [];
    if (snapRes && typeof snapRes === 'object') {
      snapshotTime.value = String(snapRes.generated_at || snapRes.time_str || '');
      snapshotInstruments.value = Array.isArray(snapRes.instruments) ? snapRes.instruments : [];
    } else {
      snapshotInstruments.value = [];
    }
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    snapshotLoading.value = false;
  }
}

function fmtNum(val: unknown, digits = 2): string {
  const n = Number(val);
  return Number.isFinite(n) ? n.toFixed(digits) : '--';
}

function fmtFundingPct(val: unknown): string {
  const n = Number(val);
  return Number.isFinite(n) ? `${(n * 100).toFixed(4)}%` : '--';
}

onMounted(loadCatalogAndSnapshot);
</script>

<template>
  <div class="sf-stack">
    <FactorComposerPanel
      :isSuperadmin="isSuperadmin"
      @apply-rules="(rules) => emit('apply-rules', rules)"
      @export-item="openExportModal"
    />

    <section class="card sf-panel">
      <div class="sf-head">
        <div>
          <h2>{{ t('admin.strategy.factorBuiltinTitle') }}</h2>
          <p class="sf-muted">{{ t('admin.strategy.factorBuiltinDesc') }}</p>
        </div>
        <span class="badge mono">{{ builtinFeatures.length }}</span>
      </div>

      <div v-if="builtinFeatures.length" class="sf-feat-grid">
        <article v-for="feat in builtinFeatures" :key="feat.id" class="sf-feat-card">
          <div class="sf-feat-top">
            <strong class="mono">{{ feat.id }}</strong>
            <span class="badge mono">{{ feat.category }} · {{ feat.timeframe }}</span>
          </div>
          <div class="sf-feat-name">{{ isZh ? feat.label_zh : feat.label_en }}</div>
          <p class="sf-muted">{{ isZh ? feat.desc_zh : feat.desc_en }}</p>
        </article>
      </div>
    </section>

    <section class="card sf-panel">
      <div class="sf-head">
        <div>
          <h2>{{ t('admin.strategy.factorLiveTitle') }}</h2>
          <p class="sf-muted">
            {{ t('admin.strategy.factorLiveDesc') }}
            <span v-if="snapshotTime" class="mono"> · {{ t('admin.strategy.factorLiveUpdatedAt', undefined, { time: snapshotTime }) }}</span>
          </p>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="snapshotLoading" @click="loadCatalogAndSnapshot">
          <RefreshCw :size="14" :class="{ 'animate-spin shrink-0': snapshotLoading }" aria-hidden="true" />
          <span>{{ t('admin.strategy.factorLiveRefresh') }}</span>
        </button>
      </div>

      <p v-if="snapshotError" role="alert" class="sf-error">{{ snapshotError }}</p>

      <div v-if="snapshotInstruments.length" class="sf-table-wrap">
        <table class="table" :aria-label="t('admin.strategy.factorLiveTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.factorLiveColInst') }}</th>
              <th scope="col">{{ t('admin.strategy.factorLiveColRegime') }}</th>
              <th scope="col">{{ t('admin.strategy.factorLiveColMomentum') }}</th>
              <th scope="col">{{ t('admin.strategy.factorLiveColDerivatives') }}</th>
              <th scope="col">{{ t('admin.strategy.factorLiveColAlpha') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in snapshotInstruments" :key="row.instId || row.name">
              <th scope="row" class="mono">
                {{ row.instId || row.name }}
                <span v-if="row.price != null" class="sf-muted"> ${{ fmtNum(row.price, 2) }}</span>
              </th>
              <td class="mono">
                {{ row.market_regime || '--' }} / {{ row.trend_momentum?.macro_4h_regime || '--' }}
              </td>
              <td class="mono num">
                {{ fmtNum(row.trend_momentum?.rsi_14, 1) }} / {{ fmtNum(row.trend_momentum?.adx_1h, 1) }}
              </td>
              <td class="mono num">
                {{ fmtFundingPct(row.smart_money_derivatives?.funding_rate) }} / {{ row.smart_money_derivatives?.oi_usd ?? '--' }}
              </td>
              <td class="mono num">
                <span class="badge mono">{{ fmtNum(row.composite_alpha_score, 1) }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!snapshotLoading" class="sf-muted">{{ t('admin.strategy.factorLiveEmpty') }}</p>
    </section>

    <StrategyPackageExportModal
      :open="exportModalOpen"
      :kind="exportKind"
      :targetId="exportTargetId"
      :defaultName="exportDefaultName"
      @close="exportModalOpen = false"
    />
  </div>
</template>

<style scoped>
.sf-stack,
.sf-panel {
  display: grid;
  gap: var(--ds-space-3);
}
.sf-panel {
  padding: var(--ds-space-4);
}
.sf-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.sf-muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sf-error {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--down);
}
.sf-feat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: var(--ds-space-3);
}
.sf-feat-card {
  display: grid;
  gap: 4px;
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}
.sf-feat-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-2);
}
.sf-feat-name {
  font-size: var(--text-xs);
  font-weight: 600;
}
.sf-table-wrap {
  overflow-x: auto;
}
</style>
