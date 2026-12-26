<script setup lang="ts">
import { computed, ref } from 'vue';
import { ArrowUpRight, Search } from 'lucide-vue-next';
import { useRouter } from 'vue-router';
import { publicTabs, allAdminItems } from '../../config/nav';
import { useI18n } from '../../composables/useI18n';
import BaseDialog from './BaseDialog.vue';

const props = defineProps<{ admin?: boolean }>();
const { t } = useI18n();
const router = useRouter();
const open = ref(false);
const query = ref('');
const subPages: Record<string, string> = {
  'admin-strategy-risk': 'admin.strategy.tabRisk',
  'admin-strategy-council': 'admin.strategy.tabCouncil',
  'admin-strategy-prompt': 'admin.strategy.tabPrompt',
  'admin-strategy-evolution': 'admin.strategy.tabEvolution',
  'admin-strategy-schedule': 'admin.strategy.tabSchedule',
  'admin-logs-errors': 'admin.decisions.hubTabErrors',
  'admin-logs-decisions': 'admin.decisions.hubTabDecisions',
  'admin-logs-audit': 'admin.audit.tabAudit',
  'admin-account-pool': 'admin.security.tabPool',
  'admin-account-emergency': 'admin.security.tabEmergency',
  'admin-system-policy': 'admin.policySnapshot.title',
  'admin-system-version': 'admin.about.title',
};
const shortcuts = computed(() => router.getRoutes().flatMap(route => {
  const labelKey = subPages[String(route.name)];
  const parent = allAdminItems.find(item => item.key === route.meta.navKey);
  return labelKey && parent ? [{ ...parent, labelKey, path: route.path, alias: '' }] : [];
}));

const matches = computed(() => {
  const pages = props.admin ? [...allAdminItems, ...publicTabs] : publicTabs;
  const terms = query.value.trim().toLowerCase().split(/\s+/);
  const candidates = props.admin && query.value.trim() ? [...shortcuts.value, ...pages] : pages;
  return candidates.filter(page => {
    const text = [t(page.labelKey), page.alias, page.path].join(' ').toLowerCase();
    return terms.every(term => text.includes(term));
  });
});

function showSearch() {
  query.value = '';
  open.value = true;
}

function visit(path?: string) {
  if (!path) return;
  open.value = false;
  void router.push(path);
}
</script>

<template>
  <slot :show="showSearch">
    <button type="button" class="btn btn-ghost btn-icon shrink-0" :aria-label="t('nav.workspace.search')"
      :title="t('nav.workspace.search')" @click="showSearch">
      <Search class="h-3.5 w-3.5" aria-hidden="true" />
    </button>
  </slot>
  <BaseDialog :open="open" :title="t('nav.workspace.search')" initial-focus="input" @close="open = false">
    <input v-model="query" type="search" class="field w-full" :placeholder="t('nav.workspace.find')"
      :aria-label="t('nav.workspace.find')" @keydown.enter.prevent="!$event.isComposing && visit(matches[0]?.path)" />
    <div class="mt-3 grid gap-1">
      <button v-for="page in matches" :key="page.path" type="button"
        class="flex items-center gap-3 p-3 rounded-lg text-left cursor-pointer hover:bg-[var(--surface-2)]"
        @click="visit(page.path)">
        <component :is="page.icon" :size="16" aria-hidden="true" />
        <span class="flex-1">{{ t(page.labelKey) }}</span>
        <ArrowUpRight :size="14" aria-hidden="true" />
      </button>
      <p v-if="!matches.length" role="status" class="p-3 text-[var(--ink-2)]">{{ t('nav.workspace.empty') }}</p>
    </div>
  </BaseDialog>
</template>
