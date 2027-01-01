<script setup lang="ts">
/** 移动端底部标签栏 */
import { useRoute, useRouter } from 'vue-router';
import { computed } from 'vue';
import { publicTabs } from '../../config/nav';
import { useI18n } from '../../composables/useI18n';

const route = useRoute();
const router = useRouter();
const { t } = useI18n();
const activeKey = computed(() => (route.meta?.tab as string) || 'home');
</script>

<template>
  <nav
    class="fixed inset-x-0 bottom-0 z-[var(--z-header)] border-t md:hidden mobile-tabbar"
    aria-label="mobile primary"
  >
    <div class="mx-auto flex max-w-md items-stretch justify-around px-1">
      <button type="button"
        v-for="tab in publicTabs"
        :key="tab.key"
        class="flex min-w-0 min-h-14 flex-auto cursor-pointer flex-col items-center justify-center gap-0.5 py-1.5 transition-colors"
        :class="
          activeKey === tab.key ? 'text-[var(--ink-strong)] font-semibold' : 'text-[var(--ink-2)] hover:text-[var(--ink-1)]'
        "
        :aria-label="t(tab.labelKey)"
        :aria-current="activeKey === tab.key ? 'page' : undefined"
        @click="router.push(tab.path)"
      >
        <span class="mobile-icon inline-flex items-center justify-center rounded-full px-3 py-0.5" :class="activeKey === tab.key ? 'bg-[var(--astra-brand-bg)] text-[var(--ds-color-brand)]' : ''">
          <component :is="tab.icon" :size="19" :stroke-width="1.8" aria-hidden="true" />
        </span>
        <span class="max-w-full text-4xs leading-tight [overflow-wrap:anywhere]">{{ t(tab.labelKey) }}</span>
      </button>
    </div>
  </nav>
</template>

<style scoped>
.mobile-tabbar {
  background-color: var(--ds-color-bg-page);
  border-color: var(--line-1);
  padding-bottom: env(safe-area-inset-bottom);
}
.mobile-icon {
  transition: background-color var(--dur-base) var(--ease-out);
}
</style>
