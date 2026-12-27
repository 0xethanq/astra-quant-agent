<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Compass, RefreshCw, Upload } from 'lucide-vue-next';
import BaseTabs from '../../components/base/BaseTabs.vue';
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';
import BaseSwitch from '../../components/base/BaseSwitch.vue';
import PageHeader from '../../components/admin/PageHeader.vue';
import { useApi } from '../../composables/useApi';
import { useI18n } from '../../composables/useI18n';
import { useToast } from '../../composables/useToast';
import { editionState } from '../../config/edition';
import { useAuthStore } from '../../stores/auth';
import SharedSignalHubCard from '../../components/admin/SharedSignalHubCard.vue';
import { buildAskAgentVersionQuery } from './strategy/workbenchLogic';
import { extractSafeImportUrl, type StrategyRules } from './strategy/strategyHubLogic';

const ReportPanel = defineAsyncComponent(() => import('./insights/ReportPanel.vue'));
const StrategyRiskTab = defineAsyncComponent(() => import('./strategy/StrategyRiskTab.vue'));
const StrategyCouncilTab = defineAsyncComponent(() => import('./strategy/StrategyCouncilTab.vue'));
const StrategyPromptTab = defineAsyncComponent(() => import('./strategy/StrategyPromptTab.vue'));
const StrategyEvolutionTab = defineAsyncComponent(() => import('./strategy/StrategyEvolutionTab.vue'));
const StrategyScheduleTab = defineAsyncComponent(() => import('./strategy/StrategyScheduleTab.vue'));
const StrategyWorkbenchTab = defineAsyncComponent(() => import('./strategy/StrategyWorkbenchTab.vue'));
const StrategyFactorsTab = defineAsyncComponent(() => import('./strategy/StrategyFactorsTab.vue'));
const StrategyPlazaTab = defineAsyncComponent(() => import('./strategy/StrategyPlazaTab.vue'));
const StrategyPackageImportModal = defineAsyncComponent(() => import('./strategy/StrategyPackageImportModal.vue'));
const StrategyHubCatalogDrawer = defineAsyncComponent(() => import('./strategy/StrategyHubCatalogDrawer.vue'));

type StrategyTab = 'workbench' | 'factors' | 'plaza' | 'risk' | 'council' | 'prompt' | 'evolution' | 'schedule';
const VALID_TABS: StrategyTab[] = ['workbench', 'factors', 'plaza', 'risk', 'council', 'prompt', 'evolution', 'schedule'];

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const { api } = useApi();
const { t } = useI18n();
const toast = useToast();

const activeTab = ref<StrategyTab>('workbench');
const state = ref<Record<string, any> | null>(null);
const loading = ref(true);
const togglingPause = ref(false);
const importModalOpen = ref(false);
const importModalMounted = ref(false);
const importInitialUrl = ref('');
const importInitialJson = ref('');
const catalogDrawerOpen = ref(false);
const catalogDrawerMounted = ref(false);
watch(importModalOpen, (open) => { if (open) importModalMounted.value = true; });
watch(catalogDrawerOpen, (open) => { if (open) catalogDrawerMounted.value = true; });
const hubRefreshTick = ref(0);
const importedVersion = ref('');
const pendingDraftRules = ref<StrategyRules | null>(null);
const communityHubHref = computed(() =>
  editionState.strict_promo_mode ? '' : String(editionState.community_url || '').trim(),
);
const swState = computed<Record<string, any>>(() => state.value?.strategy_workbench || {});
const swActiveStrategy = computed<Record<string, any> | null>(() => swState.value?.active_strategy || null);
const swOverridesCount = computed(() => Object.keys(swState.value?.account_risk_overrides || {}).length);
const askActiveAgentTo = computed(() => {
  const vid = String(swState.value?.active_version || '').trim();
  if (vid) return { path: '/admin/agent', query: buildAskAgentVersionQuery({ id: vid }) };
  return {
    path: '/admin/agent',
    query: { label: t('admin.strategy.activeBannerAskAgent'), prompt: t('admin.agent.summaryAskWorkbenchPrompt') },
  };
});

const tabItems = computed<{ key: StrategyTab; label: string }[]>(() => [
  { key: 'workbench', label: t('admin.strategy.workbenchTitle') },
  { key: 'factors', label: t('admin.strategy.tabFactors') },
  { key: 'plaza', label: t('admin.strategy.tabPlaza') },
  { key: 'risk', label: t('admin.strategy.tabRisk') },
  { key: 'council', label: t('admin.strategy.tabCouncil') },
  { key: 'prompt', label: t('admin.strategy.tabPrompt') },
  { key: 'evolution', label: t('admin.strategy.tabEvolution') },
  { key: 'schedule', label: t('admin.strategy.tabSchedule') },
]);

const STRATEGY_TAB_PATHS: Record<StrategyTab, string> = {
  workbench: '/admin/strategy',
  factors: '/admin/strategy/factors',
  plaza: '/admin/strategy/plaza',
  risk: '/admin/strategy/risk',
  council: '/admin/strategy/council',
  prompt: '/admin/strategy/prompt',
  evolution: '/admin/strategy/evolution',
  schedule: '/admin/strategy/schedule',
};

const isPaused = computed(() => Boolean(state.value?.trading_paused));

function resolveStrategyTab(): StrategyTab {
  const fromMeta = String(route.meta?.tab || '').toLowerCase() as StrategyTab;
  if (VALID_TABS.includes(fromMeta)) return fromMeta;
  const fromQuery = String(route.query.tab || '').toLowerCase() as StrategyTab;
  if (VALID_TABS.includes(fromQuery)) return fromQuery;
  return 'workbench';
}

function stripTabQuery() {
  const query = { ...route.query };
  delete query.tab;
  return query;
}

watch(
  [() => route.meta?.tab, () => route.query.tab],
  () => {
    const q = String(route.query.tab || '').toLowerCase() as StrategyTab;
    if (q && VALID_TABS.includes(q)) {
      activeTab.value = q;
      const targetPath = STRATEGY_TAB_PATHS[q];
      void router.replace({ path: targetPath, query: stripTabQuery() });
      return;
    }
    activeTab.value = resolveStrategyTab();
  },
  { immediate: true },
);

watch(activeTab, (next) => {
  const targetPath = STRATEGY_TAB_PATHS[next];
  if (route.path !== targetPath || route.query.tab !== undefined) {
    void router.replace({ path: targetPath, query: stripTabQuery() });
  }
});

async function loadState() {
  loading.value = true;
  try {
    state.value = await api('/api/v1/admin/control-plane/state');
  } catch (e: any) {
    toast.err(t('admin.strategy.loadFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    loading.value = false;
  }
}

async function toggleGlobalPause(paused: boolean) {
  if (!auth.isSuperadmin || togglingPause.value) return;
  togglingPause.value = true;
  try {
    await api('/api/v1/admin/control-plane/quick-toggle', {
      method: 'POST',
      body: JSON.stringify({ target: 'trading_paused', enabled: paused, auto_snapshot: false }),
    });
    if (state.value) {
      state.value = { ...state.value, trading_paused: paused };
    }
    window.dispatchEvent(new CustomEvent('astra:control-plane-changed', { detail: { trading_paused: paused } }));
    toast.ok(t('admin.strategy.savedToast'));
  } catch (e: any) {
    toast.err(t('admin.strategy.saveFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    togglingPause.value = false;
  }
}

function openImportWithUrl(url: string) {
  importInitialJson.value = '';
  importInitialUrl.value = url;
  importModalOpen.value = true;
}

function openImportWithJson(jsonText: string) {
  importInitialUrl.value = '';
  importInitialJson.value = jsonText;
  importModalOpen.value = true;
}

function handleApplyFactorRulesToWorkbench(rules: StrategyRules) {
  pendingDraftRules.value = rules;
  activeTab.value = 'workbench';
}

watch(
  () => route.query.import_url,
  (raw) => {
    if (editionState.strict_promo_mode) return;
    const safeUrl = extractSafeImportUrl(raw);
    if (!safeUrl) return;
    openImportWithUrl(safeUrl);
    const nextQuery = { ...route.query };
    delete nextQuery.import_url;
    void router.replace({ path: route.path, query: nextQuery });
  },
  { immediate: true },
);

async function onPackageImported(result: { kind: string; imported_id: string }) {
  importedVersion.value = result.kind === 'strategy' ? result.imported_id : '';
  if (importedVersion.value) activeTab.value = 'workbench';
  else if (result.kind === 'factor' || result.kind === 'factor_set') activeTab.value = 'factors';
  importInitialUrl.value = '';
  importInitialJson.value = '';
  hubRefreshTick.value += 1;
  await loadState();
}

onMounted(loadState);
</script>

<template>
  <div class="st-page">
    <PageHeader
      :title="t('admin.strategy.title')"
      :description="t('admin.strategy.desc')"
    >
      <template #actions>
        <div class="st-header-actions">
          <div class="st-header-switch">
            <span class="st-switch-label">{{ t('admin.strategy.kpiEngineState') }}</span>
            <BaseSwitch
              :modelValue="!isPaused"
              :disabled="!auth.isSuperadmin || togglingPause"
              :label="t('admin.strategy.kpiEngineState')"
              @update:modelValue="(allow: boolean) => toggleGlobalPause(!allow)"
            />
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="importInitialUrl = ''; importInitialJson = ''; importModalOpen = true">
            <Upload :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubImportBtn') }}</span>
          </button>
          <button
            v-if="communityHubHref"
            type="button"
            class="btn btn-ghost btn-sm"
            @click="catalogDrawerOpen = true"
          >
            <Compass :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubCatalogBtn') }}</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="loadState">
            <RefreshCw :size="14" :class="{ 'animate-spin shrink-0': loading }" />
            <span>{{ t('admin.strategy.refreshBtn') }}</span>
          </button>
        </div>
      </template>
    </PageHeader>

    <p v-if="!auth.isSuperadmin" role="status" class="st-readonly">
      {{ t('admin.strategy.readonlyNotice') }}
    </p>

    <BaseLoadingAnnounce :loading="loading" />

    <div class="wb-tabs-wrap">
      <BaseTabs v-model="activeTab" baseId="st" :label="t('admin.strategy.title')" :items="tabItems" />
    </div>

    <!-- KPI Strip -->
    <section v-if="state && activeTab === 'workbench'" class="card st-kpi-strip">
      <div class="st-kpi-cell">
        <span class="st-kpi-label">{{ t('admin.strategy.kpiEngineState') }}</span>
        <strong class="st-kpi-value" :class="isPaused ? 'is-warn' : 'is-up'">
          {{ isPaused ? t('admin.strategy.kpiEnginePaused') : t('admin.strategy.kpiEngineRunning') }}
        </strong>
      </div>
      <div class="st-kpi-cell">
        <span class="st-kpi-label">{{ t('admin.strategy.kpiOrderMode') }}</span>
        <strong class="st-kpi-value mono">{{ state.risk?.order_mode || 'limit' }}</strong>
      </div>
      <div class="st-kpi-cell">
        <span class="st-kpi-label">{{ t('admin.strategy.kpiCouncil') }}</span>
        <strong class="st-kpi-value">
          {{ state.council?.enabled !== false ? t('admin.strategy.enabledBadge') : t('admin.strategy.disabledBadge') }}
        </strong>
      </div>
      <div class="st-kpi-cell">
        <span class="st-kpi-label">{{ t('admin.strategy.kpiEvolution') }}</span>
        <strong class="st-kpi-value">
          {{ state.evolution?.enabled !== false ? t('admin.strategy.enabledBadge') : t('admin.strategy.disabledBadge') }}
        </strong>
      </div>
    </section>

    <section v-if="state && activeTab === 'workbench'" class="card st-active-banner" :aria-label="t('admin.strategy.activeBannerTitle')">
      <div class="st-banner-info">
        <span class="st-kpi-label">{{ t('admin.strategy.activeBannerTitle') }}</span>
        <div class="st-banner-title-row">
          <strong class="st-kpi-value">
            {{ swActiveStrategy?.name || t('admin.strategy.activeBannerDefault') }}
          </strong>
          <span v-if="swState.active_version" class="badge mono">{{ String(swState.active_version).slice(0, 8) }}</span>
          <span v-if="swActiveStrategy?.mode" class="badge badge-accent mono">
            {{ t(`admin.strategy.workbenchMode.${swActiveStrategy.mode}`) }}
          </span>
          <span v-if="swState.account_scope" class="badge mono">
            {{ t('admin.strategy.activeBannerAccount', undefined, { scope: swState.account_scope }) }}
          </span>
          <span v-if="swState.shadow_status === 'active'" class="badge badge-up mono">
            {{ t('admin.strategy.activeBannerShadowActive', undefined, { id: String(swState.shadow_candidate_version_id || '').slice(0, 8) }) }}
          </span>
          <span v-if="swOverridesCount > 0" class="badge badge-warn mono">
            {{ t('admin.strategy.activeBannerOverridesCount', undefined, { count: swOverridesCount }) }}
          </span>
        </div>
      </div>
      <div class="st-banner-actions">
        <RouterLink :to="askActiveAgentTo" class="btn btn-ghost btn-sm">
          {{ t('admin.strategy.activeBannerAskAgent') }}
        </RouterLink>
      </div>
    </section>

    <SharedSignalHubCard
      v-if="state"
      :sharedSignal="state.shared_signal"
      :guardrails="state.execution_guardrails"
      :isSuperadmin="auth.isSuperadmin"
      @refresh="loadState"
    />

    <div id="st-panel-workbench" role="tabpanel" aria-labelledby="st-tab-workbench" tabindex="0"
      v-show="activeTab === 'workbench'">
      <ReportPanel v-if="activeTab === 'workbench'" mode="strategy" />
      <StrategyWorkbenchTab
        v-if="activeTab === 'workbench'"
        :key="hubRefreshTick"
        :imported-version="importedVersion"
        :applied-rules="pendingDraftRules"
        @import-reviewed="importedVersion = ''"
        @rules-consumed="pendingDraftRules = null"
        :isSuperadmin="auth.isSuperadmin"
        @changed="loadState"
      />
    </div>
    <div
      id="st-panel-factors"
      role="tabpanel"
      aria-labelledby="st-tab-factors"
      tabindex="0"
      v-show="activeTab === 'factors'"
    >
      <StrategyFactorsTab
        v-if="activeTab === 'factors'"
        :key="hubRefreshTick"
        :isSuperadmin="auth.isSuperadmin"
        @apply-rules="handleApplyFactorRulesToWorkbench"
      />
    </div>
    <div
      id="st-panel-plaza"
      role="tabpanel"
      aria-labelledby="st-tab-plaza"
      tabindex="0"
      v-show="activeTab === 'plaza'"
    >
      <StrategyPlazaTab
        v-if="activeTab === 'plaza'"
        :key="hubRefreshTick"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @open-import-url="openImportWithUrl"
        @open-import-json="openImportWithJson"
        @open-import-modal="importInitialUrl = ''; importInitialJson = ''; importModalOpen = true"
      />
    </div>
    <div
      id="st-panel-risk"
      role="tabpanel"
      aria-labelledby="st-tab-risk"
      tabindex="0"
      v-show="activeTab === 'risk'"
    >
      <StrategyRiskTab v-if="activeTab === 'risk'" :state="state" :isSuperadmin="auth.isSuperadmin" @refresh="loadState" />
    </div>
    <div
      id="st-panel-council"
      role="tabpanel"
      aria-labelledby="st-tab-council"
      tabindex="0"
      v-show="activeTab === 'council'"
    >
      <StrategyCouncilTab v-if="activeTab === 'council'" :state="state" :isSuperadmin="auth.isSuperadmin" @refresh="loadState" />
    </div>
    <div
      id="st-panel-prompt"
      role="tabpanel"
      aria-labelledby="st-tab-prompt"
      tabindex="0"
      v-show="activeTab === 'prompt'"
    >
      <StrategyPromptTab v-if="activeTab === 'prompt'" :state="state" :isSuperadmin="auth.isSuperadmin" @refresh="loadState" />
    </div>
    <div
      id="st-panel-evolution"
      role="tabpanel"
      aria-labelledby="st-tab-evolution"
      tabindex="0"
      v-show="activeTab === 'evolution'"
    >
      <StrategyEvolutionTab v-if="activeTab === 'evolution'" :state="state" :isSuperadmin="auth.isSuperadmin" @refresh="loadState" />
    </div>
    <div
      id="st-panel-schedule"
      role="tabpanel"
      aria-labelledby="st-tab-schedule"
      tabindex="0"
      v-show="activeTab === 'schedule'"
    >
      <StrategyScheduleTab v-if="activeTab === 'schedule'" :state="state" :isSuperadmin="auth.isSuperadmin" @refresh="loadState" />
    </div>

    <StrategyPackageImportModal
      v-if="importModalMounted"
      :open="importModalOpen"
      :isSuperadmin="auth.isSuperadmin"
      :initialUrl="importInitialUrl"
      :initialJson="importInitialJson"
      @close="importModalOpen = false; importInitialJson = ''"
      @imported="onPackageImported"
    />

    <StrategyHubCatalogDrawer
      v-if="catalogDrawerMounted"
      :open="catalogDrawerOpen"
      :isSuperadmin="auth.isSuperadmin"
      @close="catalogDrawerOpen = false"
      @select-url="openImportWithUrl"
    />
  </div>
</template>

<style scoped>
.st-page {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.st-header-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-3);
  flex-wrap: wrap;
}
.st-header-switch {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.st-switch-label {
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.st-readonly {
  margin: 0;
  padding: var(--sp-4) var(--ds-space-3);
  border: 1px solid var(--warn-line);
  border-radius: var(--r-ctl);
  background-color: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-xs);
}
.st-kpi-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.st-kpi-cell {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--ds-space-3) var(--ds-space-4);
}
.st-kpi-label {
  font-size: var(--text-3xs);
  color: var(--ds-color-text-description);
}
.st-kpi-value {
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.st-kpi-value.is-up {
  color: var(--up);
}
.st-kpi-value.is-warn {
  color: var(--warn);
}
.st-active-banner {
  flex-direction: row;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) var(--ds-space-4);
  flex-wrap: wrap;
}
.st-banner-info {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.st-banner-title-row,
.st-banner-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
@media (max-width: 960px) {
  .st-kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .st-header-actions { gap: var(--ds-space-2); }
}
</style>
