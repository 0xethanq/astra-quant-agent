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
    class="fixed inset-x-0 bottom-0 z-[var(--z-header)] border-t md:hidden"
    style="background-color: var(--surface-1); border-color: var(--line-1); padding-bottom: env(safe-area-inset-bottom)"
    aria-label="mobile primary"
  >
    <div class="mx-auto flex max-w-md items-stretch justify-around">
      <button type="button"
        v-for="tab in publicTabs"
        :key="tab.key"
        class="flex min-w-0 min-h-12 flex-1 cursor-pointer items-center justify-center py-2 transition-colors"
        :class="
          activeKey === tab.key ? 'text-[var(--accent)]' : 'text-[var(--ink-2)] hover:text-[var(--ink-1)]'
        "
        :aria-label="t(tab.labelKey)"
        :aria-current="activeKey === tab.key ? 'page' : undefined"
        @click="router.push(tab.path)"
      >
        <span class="mobile-icon rounded-full px-3 py-1" :class="{ 'bg-[var(--astra-brand-bg)]': activeKey === tab.key }">
          <component :is="tab.icon" :size="22" :stroke-width="1.8" aria-hidden="true" />
        </span>
      </button>
    </div>
  </nav>
</template>

<style scoped>
.mobile-icon {
  transition: background-color var(--dur-base) var(--ease-out);
}
</style>
