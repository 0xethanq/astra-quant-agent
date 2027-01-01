<script setup lang="ts">
import { computed, ref } from 'vue';
import { ChevronDown, ExternalLink, Gift, X } from 'lucide-vue-next';
import { useI18n } from '../../composables/useI18n';
import { useAuthStore } from '../../stores/auth';
import { useUi } from '../../composables/useUi';
import { usePublicLinks } from '../../composables/usePublicLinks';
import { SKILLHUB_REBATES_URL } from '../../config/version';
import { editionState } from '../../config/edition';
import { trackEvent } from '../../utils/analytics';

const { t } = useI18n();
const auth = useAuthStore();
const { rebateOpen } = useUi();
const { publicHref, externalClick } = usePublicLinks();

const key = 'astra.public.rebate_banner.dismissed';
const dismissed = ref(false);
const expanded = ref(false);
const visible = computed(() => !dismissed.value && !auth.isAuthenticated && !editionState.strict_promo_mode);
const introText = computed(() =>
  editionState.venue === 'okx'
    ? t('dash.firstRun.public.intro')
    : t('dash.firstRun.public.introVenue', undefined, { venue: editionState.display_name }),
);
const rebatesHref = computed(
  () => editionState.rebates_url || editionState.tradeskill_url || SKILLHUB_REBATES_URL,
);

try {
  dismissed.value = localStorage.getItem(key) === '1';
  if (!dismissed.value && !auth.isAuthenticated) void auth.restoreSession();
} catch { /* Storage may be disabled. */ }

function openRebateModal() {
  trackEvent('rebate_click', { exchange: editionState.venue, placement: 'rebate_banner' });
  rebateOpen.value = true;
}

function dismiss() {
  dismissed.value = true;
  try { localStorage.setItem(key, '1'); } catch { /* Keep the in-memory choice. */ }
}
</script>

<template>
  <aside v-if="visible" class="mx-auto w-full max-w-[1600px] px-4 pt-3 sm:px-6 2xl:px-8 text-xs">
    <div class="rebate-strip flex items-start gap-2 rounded-lg px-3 py-1.5 xl:items-center">
      <div class="flex min-w-0 flex-1 flex-col gap-2 xl:flex-row xl:flex-wrap xl:items-center xl:justify-between">
        <div class="hidden items-center gap-2 xl:flex">
          <Gift :size="14" class="text-[var(--ds-color-brand)]" aria-hidden="true" />
          <span v-if="editionState.venue !== 'okx'">{{ t('dash.firstRun.public.rebateBadge') }}</span>
          <span class="text-[var(--ink-1)]">{{ introText }}</span>
        </div>
        <button type="button" class="flex min-h-8 w-full cursor-pointer items-center gap-2 text-left xl:hidden"
          :aria-expanded="expanded" :aria-controls="visible && expanded ? 'public-links' : undefined" @click="expanded = !expanded">
          <Gift :size="14" class="text-[var(--ds-color-brand)]" aria-hidden="true" />
          <span>{{ t('dash.firstRun.public.rebateBadge') }}</span>
          <ChevronDown :size="16" class="shrink-0" :class="{ 'rotate-180': expanded }" aria-hidden="true" />
        </button>
        <div id="public-links" class="flex-wrap items-center gap-3 xl:flex" :class="expanded ? 'flex' : 'hidden'">
          <span class="w-full xl:hidden">{{ introText }}</span>
          <button type="button" class="btn btn-primary btn-sm" @click="openRebateModal">
            {{ t('dash.firstRun.public.rebateCta') }}
          </button>
          <a
            class="inline-flex items-center gap-1 underline"
            :href="publicHref(rebatesHref, 'rebate_banner')"
            target="_blank"
            rel="noopener noreferrer"
            @click.capture="externalClick('rebate_banner')"
            @click="trackEvent('crosslink_click', { target: 'skillhub_rebates', placement: 'rebate_banner' })"
          >
            <span>{{ t('dash.firstRun.public.rebateGuide') }}</span>
            <ExternalLink :size="12" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </div>
      </div>
      <button type="button" class="btn btn-quiet btn-icon btn-sm self-center" :aria-label="t('common.close')" @click="dismiss">
        <X :size="16" aria-hidden="true" />
      </button>
    </div>
  </aside>
</template>

<style scoped>
.rebate-strip {
  background: var(--ds-panel-image), var(--surface-1);
  border: 1px solid var(--line-2);
}
</style>
