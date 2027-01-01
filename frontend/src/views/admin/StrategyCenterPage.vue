<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Compass, RefreshCw, Upload } from 'lucide-vue-next';
import BaseTabs from '../../components/base/BaseTabs.vue';
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';
import BaseSwitch from '../../components/base/BaseSwitch.vue';
import PageHeader from '../../components/admin/PageHeader.vue';
import { useAdminContext } from '../../composables/useAdminContext';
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

type PrimaryView = 'overview' | 'suites' | 'research' | 'publish' | 'settings';
type SettingsSubTab = 'risk' | 'prompt' | 'council' | 'evolution' | 'schedule' | 'factors';

const VALID_VIEWS: PrimaryView[] = ['overview', 'suites', 'research', 'publish', 'settings'];
const VALID_SUBTABS: SettingsSubTab[] = ['risk', 'prompt', 'council', 'evolution', 'schedule', 'factors'];

const LEGACY_TAB_MAP: Record<string, { view: PrimaryView; sub?: SettingsSubTab }> = {
  workbench: { view: 'overview' },
  overview: { view: 'overview' },
  plaza: { view: 'suites' },
  suites: { view: 'suites' },
  research: { view: 'research' },
  publish: { view: 'publish' },
  settings: { view: 'settings', sub: 'risk' },
  risk: { view: 'settings', sub: 'risk' },
  prompt: { view: 'settings', sub: 'prompt' },
  council: { view: 'settings', sub: 'council' },
  evolution: { view: 'settings', sub: 'evolution' },
  schedule: { view: 'settings', sub: 'schedule' },
  factors: { view: 'settings', sub: 'factors' },
};

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const { syncFromControlPlane } = useAdminContext();
const { api } = useApi();
const { t } = useI18n();
const toast = useToast();

const activeView = ref<PrimaryView>('overview');
const activeSettingsSub = ref<SettingsSubTab>('risk');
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

const primaryTabs = computed<{ key: PrimaryView; label: string }[]>(() => [
  { key: 'overview', label: t('admin.strategy.viewOverview') },
  { key: 'suites', label: t('admin.strategy.viewSuites') },
  { key: 'research', label: t('admin.strategy.viewResearch') },
  { key: 'publish', label: t('admin.strategy.viewPublish') },
  { key: 'settings', label: t('admin.strategy.viewSettings') },
]);

const settingsSubTabs = computed<{ key: SettingsSubTab; label: string }[]>(() => [
  { key: 'risk', label: t('admin.strategy.tabRisk') },
  { key: 'prompt', label: t('admin.strategy.tabPrompt') },
  { key: 'council', label: t('admin.strategy.tabCouncil') },
  { key: 'evolution', label: t('admin.strategy.tabEvolution') },
  { key: 'schedule', label: t('admin.strategy.tabSchedule') },
  { key: 'factors', label: t('admin.strategy.tabFactors') },
]);

const VIEW_PATHS: Record<PrimaryView, string> = {
  overview: '/admin/strategy',
  suites: '/admin/strategy/suites',
  research: '/admin/strategy/research',
  publish: '/admin/strategy/publish',
  settings: '/admin/strategy/risk',
};

const SETTINGS_PATHS: Record<SettingsSubTab, string> = {
  risk: '/admin/strategy/risk',
  prompt: '/admin/strategy/prompt',
  council: '/admin/strategy/council',
  evolution: '/admin/strategy/evolution',
  schedule: '/admin/strategy/schedule',
  factors: '/admin/strategy/factors',
};

const isPaused = computed(() => Boolean(state.value?.trading_paused));

const orderModeLabel = computed(() => {
  const mode = String(state.value?.risk?.order_mode || 'limit').toLowerCase();
  if (mode === 'market') return t('admin.strategy.riskOrderMarket');
  if (mode === 'smart') return t('admin.strategy.riskOrderSmart');
  return t('admin.strategy.riskOrderLimit');
});

function stripTabQuery() {
  const query = { ...route.query };
  delete query.tab;
  return query;
}

watch(
  [() => route.meta?.tab, () => route.meta?.subTab, () => route.query.tab],
  () => {
    const rawQuery = String(route.query.tab || '').toLowerCase();
    if (rawQuery && LEGACY_TAB_MAP[rawQuery]) {
      const mapped = LEGACY_TAB_MAP[rawQuery];
      activeView.value = mapped.view;
      if (mapped.sub) activeSettingsSub.value = mapped.sub;
      const target = mapped.view === 'settings' && mapped.sub
        ? SETTINGS_PATHS[mapped.sub]
        : VIEW_PATHS[mapped.view];
      void router.replace({ path: target, query: stripTabQuery() });
      return;
    }
    const metaTab = String(route.meta?.tab || 'overview').toLowerCase();
    const mapped = LEGACY_TAB_MAP[metaTab] || { view: 'overview' as PrimaryView };
    activeView.value = VALID_VIEWS.includes(mapped.view) ? mapped.view : 'overview';
    const metaSub = String(route.meta?.subTab || mapped.sub || '').toLowerCase() as SettingsSubTab;
    if (VALID_SUBTABS.includes(metaSub)) {
      activeSettingsSub.value = metaSub;
    }
  },
  { immediate: true },
);

watch(activeView, (next) => {
  const target = next === 'settings' ? SETTINGS_PATHS[activeSettingsSub.value] : VIEW_PATHS[next];
  if (route.path !== target || route.query.tab !== undefined) {
    void router.replace({ path: target, query: stripTabQuery() });
  }
});

watch(activeSettingsSub, (next) => {
  if (activeView.value !== 'settings') return;
  const target = SETTINGS_PATHS[next];
  if (route.path !== target) {
    void router.replace({ path: target, query: stripTabQuery() });
  }
});

async function loadState() {
  loading.value = true;
  try {
    state.value = await api('/api/v1/admin/control-plane/state');
    syncFromControlPlane(state.value);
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
      syncFromControlPlane(state.value);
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
  activeView.value = 'research';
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
  if (importedVersion.value) activeView.value = 'publish';
  else if (result.kind === 'factor' || result.kind === 'factor_set') {
    activeView.value = 'settings';
    activeSettingsSub.value = 'factors';
  }
  importInitialUrl.value = '';
  importInitialJson.value = '';
  hubRefreshTick.value += 1;
  await loadState();
}

onMounted(loadState);
</script>

<template>
  <div class="st-page">
    <PageHeader :title="t('admin.strategy.title')">
      <template #actions>
        <div class="st-header-actions">
          <div class="st-header-switch">
            <span class="st-switch-label">{{ t('admin.strategy.kpiEngineState') }}</span>
            <span v-if="!auth.isSuperadmin" class="badge" role="status"
              :title="t('admin.strategy.readonlyNotice')" :aria-label="t('admin.strategy.readonlyNotice')">
              {{ t('admin.shell.readOnly') }}
            </span>
            <BaseSwitch
              :modelValue="!isPaused"
              :disabled="!auth.isSuperadmin || togglingPause"
              :label="t('admin.strategy.kpiEngineState')"
              @update:modelValue="(allow: boolean) => toggleGlobalPause(!allow)"
            />
          </div>
          <button type="button" class="btn btn-quiet btn-sm st-shortcut" :title="t('admin.strategy.hubImportBtn')" :aria-label="t('admin.strategy.hubImportBtn')" @click="importInitialUrl = ''; importInitialJson = ''; importModalOpen = true">
            <Upload :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubImportBtn') }}</span>
          </button>
          <button
            v-if="communityHubHref"
            type="button"
            class="btn btn-quiet btn-sm st-shortcut" :title="t('admin.strategy.hubCatalogBtn')" :aria-label="t('admin.strategy.hubCatalogBtn')"
            @click="catalogDrawerOpen = true"
          >
            <Compass :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubCatalogBtn') }}</span>
          </button>
          <button type="button" class="btn btn-quiet btn-icon" :title="t('admin.strategy.refreshBtn')" :aria-label="t('admin.strategy.refreshBtn')" :disabled="loading" @click="loadState">
            <RefreshCw :size="14" :class="{ 'animate-spin shrink-0': loading }" />
          </button>
        </div>
      </template>
    </PageHeader>

    <BaseLoadingAnnounce :loading="loading" />

    <div class="wb-tabs-wrap">
      <BaseTabs v-model="activeView" baseId="st" :label="t('admin.strategy.title')" :items="primaryTabs" />
    </div>

    <!-- 1. Overview -->
    <div
      id="st-panel-overview"
      role="tabpanel"
      aria-labelledby="st-tab-overview"
      tabindex="0"
      v-show="activeView === 'overview'"
      class="st-view-stack"
    >
      <section v-if="state" class="card st-kpi-strip">
        <div class="st-kpi-cell">
          <span class="st-kpi-label">{{ t('admin.strategy.kpiEngineState') }}</span>
          <strong class="st-kpi-value" :class="isPaused ? 'is-warn' : 'is-up'">
            {{ isPaused ? t('admin.strategy.kpiEnginePaused') : t('admin.strategy.kpiEngineRunning') }}
          </strong>
        </div>
        <div class="st-kpi-cell">
          <span class="st-kpi-label">{{ t('admin.strategy.kpiOrderMode') }}</span>
          <strong class="st-kpi-value">{{ orderModeLabel }}</strong>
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

      <section v-if="state" class="card st-active-banner" :aria-label="t('admin.strategy.activeBannerTitle')">
        <div class="st-banner-info">
          <span class="st-kpi-label">{{ t('admin.strategy.activeBannerTitle') }}</span>
          <div class="st-banner-title-row">
            <strong class="st-kpi-value">
              {{ swActiveStrategy?.name || t('admin.strategy.activeBannerDefault') }}
            </strong>
            <span v-if="swState.active_version" class="badge mono">{{ String(swState.active_version).slice(0, 8) }}</span>
            <span v-if="swState.shadow_status === 'active'" class="badge badge-up mono">
              {{ t('admin.strategy.activeBannerShadowActive', undefined, { id: String(swState.shadow_candidate_version_id || '').slice(0, 8) }) }}
            </span>
            <span v-if="swOverridesCount > 0" class="badge badge-warn mono">
              {{ t('admin.strategy.activeBannerOverridesCount', undefined, { count: swOverridesCount }) }}
            </span>
          </div>
        </div>
        <div class="st-banner-actions">
          <button type="button" class="btn btn-primary btn-sm" @click="activeView = 'research'">
            {{ t('admin.strategy.viewResearch') }}
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="activeView = 'publish'">
            {{ t('admin.strategy.viewPublish') }}
          </button>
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

      <ReportPanel v-if="activeView === 'overview'" mode="strategy" />
    </div>

    <!-- 2. Suite Hub -->
    <div
      id="st-panel-suites"
      role="tabpanel"
      aria-labelledby="st-tab-suites"
      tabindex="0"
      v-show="activeView === 'suites'"
    >
      <StrategyPlazaTab
        v-if="activeView === 'suites'"
        :key="hubRefreshTick"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @open-import-url="openImportWithUrl"
        @open-import-json="openImportWithJson"
        @open-import-modal="importInitialUrl = ''; importInitialJson = ''; importModalOpen = true"
      />
    </div>

    <!-- 3. Research & Replay Workbench & 4. Publish & History -->
    <div
      v-if="activeView === 'research' || activeView === 'publish'"
      :id="`st-panel-${activeView}`"
      role="tabpanel"
      :aria-labelledby="`st-tab-${activeView}`"
      tabindex="0"
    >
      <StrategyWorkbenchTab
        :key="`${hubRefreshTick}-${activeView}`"
        :section-mode="activeView"
        :imported-version="importedVersion"
        :applied-rules="pendingDraftRules"
        :isSuperadmin="auth.isSuperadmin"
        @import-reviewed="importedVersion = ''"
        @rules-consumed="pendingDraftRules = null"
        @changed="loadState"
      />
    </div>

    <!-- 5. Advanced Settings -->
    <div
      id="st-panel-settings"
      role="tabpanel"
      aria-labelledby="st-tab-settings"
      tabindex="0"
      v-show="activeView === 'settings'"
      class="st-view-stack"
    >
      <BaseTabs
        v-model="activeSettingsSub"
        baseId="st-sub"
        :label="t('admin.strategy.viewSettings')"
        :items="settingsSubTabs"
      />
      <StrategyRiskTab
        v-if="activeView === 'settings' && activeSettingsSub === 'risk'"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @refresh="loadState"
      />
      <StrategyPromptTab
        v-if="activeView === 'settings' && activeSettingsSub === 'prompt'"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @refresh="loadState"
      />
      <StrategyCouncilTab
        v-if="activeView === 'settings' && activeSettingsSub === 'council'"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @refresh="loadState"
      />
      <StrategyEvolutionTab
        v-if="activeView === 'settings' && activeSettingsSub === 'evolution'"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @refresh="loadState"
      />
      <StrategyScheduleTab
        v-if="activeView === 'settings' && activeSettingsSub === 'schedule'"
        :state="state"
        :isSuperadmin="auth.isSuperadmin"
        @refresh="loadState"
      />
      <StrategyFactorsTab
        v-if="activeView === 'settings' && activeSettingsSub === 'factors'"
        :key="hubRefreshTick"
        :isSuperadmin="auth.isSuperadmin"
        @apply-rules="handleApplyFactorRulesToWorkbench"
      />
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
      @close="catalogDrawerOpen = false"
      @select-url="openImportWithUrl"
    />
  </div>
</template>

<style scoped>
.st-page,
.st-view-stack {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.st-header-actions {
  display: flex;
  width: 100%;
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
@media (max-width: 767px) {
  .st-header-switch { margin-inline-end: auto; }
  .st-header-actions { gap: var(--ds-space-1); }
}
@media (max-width: 480px) {
  .st-shortcut { padding-inline: var(--ds-space-2); }
  .st-shortcut span { display: none; }
}
</style>
