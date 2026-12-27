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
  <aside v-if="visible" class="border-b border-[var(--line-1)] bg-[var(--surface-2)] text-xs">
    <div class="mx-auto flex max-w-[1600px] items-start gap-2 px-4 py-2 sm:px-6 2xl:px-8 md:items-center">
      <div class="flex flex-1 flex-wrap items-center justify-between gap-2">
        <div class="hidden items-center gap-2 md:flex">
          <span class="badge badge-accent inline-flex shrink-0 items-center gap-1">
            <Gift :size="12" aria-hidden="true" />
            <span>{{ t('dash.firstRun.public.rebateBadge') }}</span>
          </span>
          <span class="text-[var(--ink-1)]">{{ introText }}</span>
        </div>
        <button type="button" class="flex items-center gap-2 text-left md:hidden"
          :aria-expanded="expanded" :aria-controls="visible && expanded ? 'public-links' : undefined" @click="expanded = !expanded">
          <span class="badge badge-accent inline-flex shrink-0 items-center gap-1">
            <Gift :size="12" aria-hidden="true" />
            <span>{{ t('dash.firstRun.public.rebateBadge') }}</span>
          </span>
          <span class="text-[var(--ink-1)]">{{ introText }}</span>
          <ChevronDown :size="16" class="shrink-0" :class="{ 'rotate-180': expanded }" aria-hidden="true" />
        </button>
        <div id="public-links" class="flex-wrap items-center gap-3 md:flex" :class="expanded ? 'flex' : 'hidden'">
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
      <button type="button" class="btn btn-quiet btn-icon btn-sm" :aria-label="t('common.close')" @click="dismiss">
        <X :size="16" aria-hidden="true" />
      </button>
    </div>
  </aside>
</template>
