<script setup lang="ts">
import { ref, watch } from 'vue';
import { Download, RefreshCw, Search } from 'lucide-vue-next';
import BaseDrawer from '../../../components/base/BaseDrawer.vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';

const props = defineProps<{
  open: boolean;
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'select-url', url: string): void;
}>();

const { api } = useApi();
const { t } = useI18n();
const toast = useToast();

const kind = ref('');
const query = ref('');
const loading = ref(false);
const offline = ref(false);
const enabled = ref(false);
const hubUrl = ref('');
const items = ref<any[]>([]);

async function loadCatalog() {
  loading.value = true;
  try {
    const params = new URLSearchParams();
    if (kind.value) params.set('kind', kind.value);
    if (query.value.trim()) params.set('q', query.value.trim());
    params.set('limit', '24');
    const res = await api(`/api/v1/admin/strategy-hub/catalog?${params.toString()}`) as {
      enabled: boolean;
      offline: boolean;
      hub_url: string;
      items: any[];
    };
    enabled.value = Boolean(res.enabled);
    offline.value = Boolean(res.offline);
    hubUrl.value = String(res.hub_url || '');
    items.value = Array.isArray(res.items) ? res.items : [];
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    loading.value = false;
  }
}

function selectPackage(item: { slug: string }) {
  if (!hubUrl.value || !item.slug) return;
  const url = `${hubUrl.value.replace(/\/$/, '')}/api/v1/packages/${item.slug}/download`;
  emit('select-url', url);
  emit('close');
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) void loadCatalog();
  },
);
</script>

<template>
  <BaseDrawer
    :open="open"
    :title="t('admin.strategy.hubCatalogTitle')"
    :subtitle="t('admin.strategy.hubCatalogDesc')"
    width="640px"
    @close="emit('close')"
  >
    <div class="hub-cat-body">
      <div class="hub-cat-filters">
        <input
          v-model="query"
          type="search"
          class="field"
          :aria-label="t('admin.strategy.hubCatalogSearch')"
          :placeholder="t('admin.strategy.hubCatalogSearch')"
          @keyup.enter="loadCatalog"
        />
        <select
          v-model="kind"
          class="field"
          :aria-label="t('admin.strategy.hubImportMetaKind')"
          @change="loadCatalog"
        >
          <option value="">{{ t('admin.strategy.hubCatalogAllKinds') }}</option>
          <option value="strategy">{{ t('admin.strategy.hubKind.strategy') }}</option>
          <option value="prompt">{{ t('admin.strategy.hubKind.prompt') }}</option>
          <option value="factor">{{ t('admin.strategy.hubKind.factor') }}</option>
          <option value="factor_set">{{ t('admin.strategy.hubKind.factor_set') }}</option>
          <option value="council">{{ t('admin.strategy.hubKind.council') }}</option>
        </select>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="loadCatalog">
          <RefreshCw v-if="loading" :size="14" class="animate-spin shrink-0" aria-hidden="true" />
          <Search v-else :size="14" aria-hidden="true" />
          <span>{{ t('admin.strategy.hubCatalogSearchBtn') }}</span>
        </button>
      </div>

      <p v-if="!loading && !enabled" role="status" class="hub-cat-notice">
        {{ t('admin.strategy.hubCatalogDisabledHint') }}
      </p>
      <p v-else-if="!loading && offline" role="status" class="hub-cat-notice">
        {{ t('admin.strategy.hubCatalogOfflineHint') }}
      </p>
      <div v-else-if="items.length" class="hub-cat-list">
        <article v-for="item in items" :key="item.id || item.slug" class="hub-cat-card">
          <div class="hub-cat-head">
            <strong>{{ item.name }}</strong>
            <span class="badge mono">{{ item.kind }}</span>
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
    </div>
  </BaseDrawer>
</template>

<style scoped>
.hub-cat-body,
.hub-cat-list {
  display: grid;
  gap: var(--ds-space-3);
}
.hub-cat-filters {
  display: grid;
  grid-template-columns: 1fr auto auto;
  gap: var(--sp-2);
  align-items: center;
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
