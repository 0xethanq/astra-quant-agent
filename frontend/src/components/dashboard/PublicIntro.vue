<script setup lang="ts">
import { computed, ref } from 'vue';
import { ChevronDown, X } from 'lucide-vue-next';
import { useI18n } from '../../composables/useI18n';
import { useAuthStore } from '../../stores/auth';
import { OFFICIAL_REPO } from '../../config/version';
import { editionState } from '../../config/edition';
import { trackEvent } from '../../utils/analytics';

const { t } = useI18n();
const auth = useAuthStore();
const key = 'astra.public.intro.dismissed';
const dismissed = ref(false);
const expanded = ref(false);
const visible = computed(() => !dismissed.value && !auth.isAuthenticated);
try {
  dismissed.value = localStorage.getItem(key) === '1';
  if (!dismissed.value && !auth.isAuthenticated) void auth.restoreSession();
} catch { /* Storage may be disabled. */ }

function dismiss() {
  dismissed.value = true;
  try { localStorage.setItem(key, '1'); } catch { /* Keep the in-memory choice. */ }
}
</script>

<template>
  <aside v-if="visible" class="bg-[var(--surface-2)] text-xs">
    <div class="mx-auto flex max-w-[1440px] items-start gap-2 px-4 py-2 sm:px-8 md:items-center">
      <div class="flex flex-1 flex-wrap items-center justify-between gap-2">
        <span class="hidden text-[var(--ink-1)] md:inline">{{ t('dash.firstRun.public.intro') }}</span>
        <button type="button" class="flex items-center gap-2 text-left md:hidden"
          :aria-expanded="expanded" :aria-controls="visible && expanded ? 'public-links' : undefined" @click="expanded = !expanded">
          {{ t('dash.firstRun.public.intro') }}
          <ChevronDown :size="16" class="shrink-0" :class="{ 'rotate-180': expanded }" aria-hidden="true" />
        </button>
        <div id="public-links" class="flex-wrap items-center gap-3 md:flex" :class="expanded ? 'flex' : 'hidden'">
          <RouterLink class="btn btn-primary btn-sm" to="/docs#security_okx">{{ t('dash.firstRun.public.deploy') }}</RouterLink>
          <RouterLink class="underline" to="/docs">{{ t('dash.firstRun.public.docs') }}</RouterLink>
          <a class="underline" :href="editionState.repo_url || OFFICIAL_REPO" target="_blank" rel="noopener noreferrer"
            @click="trackEvent('external_click', { target: 'github', placement: 'intro' })">GitHub<span class="sr-only">{{ t('common.opensInNewTab') }}</span></a>
        </div>
      </div>
      <button type="button" class="btn btn-quiet btn-icon btn-sm" :aria-label="t('common.close')" @click="dismiss">
        <X :size="16" aria-hidden="true" />
      </button>
    </div>
  </aside>
</template>
