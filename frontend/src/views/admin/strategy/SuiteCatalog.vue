<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { Download, RefreshCw, Search } from 'lucide-vue-next';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';

const emit = defineEmits<{ (e: 'select-url', url: string): void }>();
const { api } = useApi();
const { t } = useI18n();
const toast = useToast();

const pageSize = 24;
const filters = ref({ q: '', style: '', risk_tier: '', timeframe: '', requires_llm: '' });
const options = {
  style: ['trend', 'breakout', 'mean_reversion', 'range', 'multi_factor', 'discretionary', 'custom'],
  risk_tier: ['conservative', 'balanced', 'aggressive', 'custom'],
  timeframe: ['15m', '30m', '1h', '2h', '4h', 'multi'],
  requires_llm: ['true', 'false'],
};
interface Suite {
  slug: string;
  kind: string;
  name: string;
  summary: string;
  latest_version: string;
  author_name: string;
  author_handle: string;
  timeframe: string;
  risk_tier: string;
  requires_llm: boolean;
}
const page = ref(1);
const total = ref(0);
const items = ref<Suite[]>([]);
const loading = ref(false);
const offline = ref(false);
const enabled = ref(false);
const hubUrl = ref('');
let requestId = 0;

async function loadCatalog(nextPage = 1) {
  const id = ++requestId;
  loading.value = true;
  try {
    const params = new URLSearchParams({
      kind: 'strategy', limit: String(pageSize), offset: String((nextPage - 1) * pageSize),
    });
    for (const [key, value] of Object.entries(filters.value)) {
      if (value.trim()) params.set(key, value.trim());
    }
    const result = await api<{
      enabled: boolean;
      offline: boolean;
      hub_url: string;
      items: Suite[];
      total: number;
    }>(`/api/v1/admin/strategy-hub/catalog?${params}`);
    if (id !== requestId) return;
    enabled.value = result.enabled;
    offline.value = result.offline;
    hubUrl.value = result.hub_url;
    items.value = result.items.filter(item => item.kind === 'strategy');
    total.value = result.total;
    page.value = nextPage;
  } catch (err) {
    if (id !== requestId) return;
    items.value = [];
    total.value = 0;
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    if (id === requestId) loading.value = false;
  }
}

function selectPackage(item: Suite) {
  if (!hubUrl.value || !item.slug) return;
  const url = `${hubUrl.value.replace(/\/$/, '')}/api/v1/packages/${item.slug}/download?version=${encodeURIComponent(item.latest_version)}`;
  emit('select-url', url);
}

onMounted(() => loadCatalog());
</script>

<template>
  <div class="hub-cat-body" :aria-busy="loading">
    <form class="hub-cat-filters" @submit.prevent="loadCatalog()">
      <input
        v-model="filters.q"
        type="search"
        maxlength="100"
        class="field"
        :aria-label="t('admin.strategy.hubCatalogSearch')"
        :placeholder="t('admin.strategy.hubCatalogSearch')"
      />
      <select
        v-for="(values, key) in options"
        :key="key"
        v-model="filters[key]"
        class="field"
        :aria-label="t(`admin.strategy.suiteFilter.${key}`)"
        @change="loadCatalog()"
      >
        <option value="">{{ t(`admin.strategy.suiteFilter.${key}`) }}</option>
        <option v-for="value in values" :key="value" :value="value">
          {{ key === 'timeframe' && value !== 'multi' ? value : t(`admin.strategy.suiteFilter.${value}`) }}
        </option>
      </select>
      <button type="submit" class="btn btn-ghost btn-sm" :disabled="loading">
        <RefreshCw v-if="loading" :size="14" class="animate-spin shrink-0" aria-hidden="true" />
        <Search v-else :size="14" aria-hidden="true" />
        {{ t('admin.strategy.hubCatalogSearchBtn') }}
      </button>
    </form>

    <p v-if="!loading && !enabled" role="status" class="hub-cat-notice">
      {{ t('admin.strategy.hubCatalogDisabledHint') }}
    </p>
    <p v-else-if="!loading && offline" role="status" class="hub-cat-notice">
      {{ t('admin.strategy.hubCatalogOfflineHint') }}
    </p>
    <div v-else-if="!loading && items.length" class="hub-cat-list">
      <article v-for="item in items" :key="item.slug" class="hub-cat-card">
        <div class="hub-cat-head">
          <strong>{{ item.name }}</strong>
          <span class="badge mono">{{ item.timeframe === 'multi' ? t('admin.strategy.suiteFilter.multi') : item.timeframe }}</span>
          <span class="badge">{{ t(`admin.strategy.suiteFilter.${item.risk_tier}`) }}</span>
          <span class="badge">{{ t(`admin.strategy.suiteFilter.${item.requires_llm}`) }}</span>
          <span v-if="item.latest_version" class="badge mono">v{{ item.latest_version }}</span>
        </div>
        <p v-if="item.summary" class="hub-cat-desc">{{ item.summary }}</p>
        <div class="hub-cat-foot">
          <span class="hub-cat-desc mono">
            {{ item.author_name || item.author_handle || 'community' }}
          </span>
          <button type="button" class="btn btn-primary btn-sm" @click="selectPackage(item)">
            <Download :size="13" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubCatalogInspectBtn') }}</span>
          </button>
        </div>
      </article>
    </div>
    <p v-else-if="!loading" role="status" class="hub-cat-notice">
      {{ t('admin.strategy.hubCatalogEmpty') }}
    </p>
    <div v-if="!loading && total > pageSize" class="hub-cat-foot">
      <button type="button" class="btn btn-ghost btn-sm" :disabled="page <= 1" @click="loadCatalog(page - 1)">
        {{ t('common.prevPage') }}
      </button>
      <span>{{ page }} / {{ Math.ceil(total / pageSize) }}</span>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="page * pageSize >= total" @click="loadCatalog(page + 1)">
        {{ t('common.nextPage') }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.hub-cat-body,
.hub-cat-list {
  display: grid;
  gap: var(--ds-space-3);
}
.hub-cat-filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 140px), 1fr));
  gap: var(--sp-2);
  align-items: center;
}
.hub-cat-list {
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
}
.hub-cat-card {
  display: grid;
  gap: var(--sp-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}
.hub-cat-head,
.hub-cat-foot {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-2);
}
.hub-cat-desc,
.hub-cat-notice {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
</style>
