<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, provide, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { AlertTriangle, ArrowLeft, Loader2, RefreshCw } from 'lucide-vue-next';
import PageHeader from '../../components/admin/PageHeader.vue';
import BaseTabs from '../../components/base/BaseTabs.vue';
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';
import { useI18n } from '../../composables/useI18n';
import { SECURITY_KEY, useSecurityAdmin, type SecurityTabKey } from './security/useSecurityAdmin';
import SecurityVenueTab from './security/SecurityVenueTab.vue';
const SecurityPortfolioTab = defineAsyncComponent(() => import('./security/SecurityPortfolioTab.vue'));
const SecurityEmergencyTab = defineAsyncComponent(() => import('./security/SecurityEmergencyTab.vue'));

const route = useRoute();
const router = useRouter();
const { t } = useI18n();

const ctx = useSecurityAdmin();
provide(SECURITY_KEY, ctx);

const {
  activeTab,
  bandFacts,
  config,
  loadPositions,
  loadAll,
  loadError,
  loading,
} = ctx;

const TABS = computed<{ key: SecurityTabKey; label: string }[]>(() => [
  { key: 'venues', label: t('admin.security.tabVenues') },
  { key: 'pool', label: t('admin.security.tabPool') },
  { key: 'emergency', label: t('admin.security.tabEmergency') },
]);

const ACCOUNT_TAB_PATHS: Record<SecurityTabKey, string> = {
  venues: '/admin/account',
  pool: '/admin/account/pool',
  emergency: '/admin/account/emergency',
};

function normalizeSecurityTab(raw: unknown): SecurityTabKey | '' {
  const s = String(Array.isArray(raw) ? raw[0] : raw || '').toLowerCase();
  if (s === 'venue' || s === 'venues') return 'venues';
  if (s === 'pool') return 'pool';
  if (s === 'emergency') return 'emergency';
  return '';
}

function stripTabQuery() {
  const query = { ...route.query };
  delete query.tab;
  return query;
}

watch(activeTab, (tab) => {
  if (tab === 'emergency') void loadPositions();
});

function refreshAccount() {
  void loadAll();
  if (activeTab.value === 'emergency') void loadPositions();
}

function syncFromRoute() {
  const fromQuery = normalizeSecurityTab(route.query.tab);
  if (fromQuery) {
    activeTab.value = fromQuery;
    void router.replace({ path: ACCOUNT_TAB_PATHS[fromQuery], query: stripTabQuery() });
    return;
  }
  const fromMeta = normalizeSecurityTab(route.meta?.tab) || 'venues';
  activeTab.value = fromMeta;
}

watch(
  [() => route.meta?.tab, () => route.query.tab],
  () => {
    syncFromRoute();
  },
  { immediate: true },
);

const fromStrategy = computed(() => route.query.from === 'strategy');

watch(
  [() => route.hash, () => config.value, () => activeTab.value],
  ([hash, cfg, tab]) => {
    if (hash === '#exchange-credentials' && cfg && tab === 'venues') {
      void nextTick(() => {
        const el = document.getElementById('exchange-credentials');
        if (!el) return;
        const reduce = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
        el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
      });
    }
  },
  { immediate: true },
);

watch(activeTab, (next) => {
  const targetPath = ACCOUNT_TAB_PATHS[next];
  if (route.path !== targetPath || route.query.tab !== undefined) {
    void router.replace({ path: targetPath, query: stripTabQuery(), hash: route.hash });
  }
});
</script>

<template>
  <div class="sc">
    <PageHeader :compact="!fromStrategy" :title="t('nav.admin.account')">
      <template #actions>
        <RouterLink v-if="fromStrategy" to="/admin/strategy" class="btn btn-ghost btn-sm">
          <ArrowLeft :size="14" aria-hidden="true" />
          <span>{{ t('admin.shell.backToStrategy') }}</span>
        </RouterLink>
        <button type="button" class="btn btn-quiet btn-icon" :aria-label="t('common.refresh')" :title="t('common.refresh')" :disabled="loading" @click="refreshAccount">
          <Loader2 v-if="loading && config" :size="14" class="animate-spin shrink-0" />
          <RefreshCw v-else :size="14" />
        </button>
      </template>
    </PageHeader>

    <div v-if="loading && !config" class="sc-skel">
      <BaseLoadingAnnounce />
      <div v-for="i in 6" :key="i" class="skeleton skeleton-row" />
    </div>

    <div v-else-if="loadError && !config" role="alert" class="state-block is-error">
      <span class="state-icon"><AlertTriangle :size="17" /></span>
      <p class="state-title">{{ t('common.loadFailed') }}</p>
      <p class="state-desc">{{ loadError }}</p>
      <button type="button" class="btn btn-ghost btn-sm mt-1" :disabled="loading" @click="refreshAccount">
        <Loader2 v-if="loading" :size="14" class="animate-spin shrink-0" />
        <RefreshCw v-else :size="14" />
        <span>{{ t('common.retry') }}</span>
      </button>
    </div>

    <template v-else-if="config">
      <div class="wb-tabs-wrap">
        <BaseTabs v-model="activeTab" baseId="sc" :label="t('admin.security.tabsLabel')" :items="TABS" />
      </div>

      <section class="card band">
        <div v-for="f in bandFacts" :key="f.label" class="fact">
          <span class="fact-label"><component :is="f.icon" :size="12" />{{ f.label }}</span>
          <span class="fact-value" :class="f.tone">{{ f.value }}</span>
          <span class="fact-foot mono">{{ f.foot }}</span>
        </div>
      </section>

      <div
        id="sc-panel-venues"
        role="tabpanel"
        aria-labelledby="sc-tab-venues"
        tabindex="0"
        v-show="activeTab === 'venues'"
      >
        <SecurityVenueTab />
      </div>
      <div
        id="sc-panel-pool"
        role="tabpanel"
        aria-labelledby="sc-tab-pool"
        tabindex="0"
        v-show="activeTab === 'pool'"
      >
        <SecurityPortfolioTab v-if="activeTab === 'pool'" />
      </div>
      <div
        id="sc-panel-emergency"
        role="tabpanel"
        aria-labelledby="sc-tab-emergency"
        tabindex="0"
        v-show="activeTab === 'emergency'"
      >
        <SecurityEmergencyTab v-if="activeTab === 'emergency'" />
      </div>
    </template>
  </div>
</template>

<style scoped>
.sc {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.sc-skel {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
}
</style>
