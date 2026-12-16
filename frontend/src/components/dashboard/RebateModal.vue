<script setup lang="ts">
import { usePublicLinks } from '../../composables/usePublicLinks';
import { computed, onMounted, ref } from 'vue';
import { ExternalLink, Gift, Globe, ShieldCheck } from 'lucide-vue-next';
import BaseDialog from '../base/BaseDialog.vue';
import CopyButton from '../base/CopyButton.vue';
import { useUi } from '../../composables/useUi';
import { useI18n } from '../../composables/useI18n';
import {
  resolveChannelUrl,
  useReferralChannels,
  type MirrorRegion,
} from '../../composables/useReferralChannels';
import { SKILLHUB_REBATES_URL } from '../../config/version';
import { editionState } from '../../config/edition';
import { trackEvent } from '../../utils/analytics';

const { rebateOpen } = useUi();
const { t, currentLocale } = useI18n();
const { channels, partnerChannels, load: loadChannels } = useReferralChannels();

const mirror = ref<MirrorRegion>(currentLocale.value === 'zh-CN' ? 'cn' : 'global');

onMounted(loadChannels);

const visible = computed(() => rebateOpen.value && !editionState.strict_promo_mode);
const isOkxEdition = computed(() => editionState.venue === 'okx');
const siblingMap = computed(() =>
  Object.fromEntries((editionState.sibling_editions || []).map((s) => [s.venue, s])),
);
const rebatesFooterHref = computed(
  () => editionState.rebates_url || editionState.tradeskill_url || SKILLHUB_REBATES_URL,
);

const allChannels = computed(() => {
  const combined = isOkxEdition.value ? [...channels.value, ...partnerChannels.value] : [...channels.value];
  return combined.map((ch) => {
    const isApiSupported = ch.key === editionState.venue;
    const siblingSiteUrl =
      !isApiSupported && !editionState.strict_promo_mode
        ? (siblingMap.value[ch.key]?.site_url || '')
        : '';
    return {
      ...ch,
      isApiSupported,
      siblingSiteUrl,
      href: resolveChannelUrl(ch, mirror.value),
    };
  });
});
const { publicHref, externalClick } = usePublicLinks();
</script>

<template>
  <BaseDialog
    :open="visible"
    :title="t('dash.about.rebateModal.title')"
    :desc="t('dash.about.rebateModal.desc')"
    size="md"
    @close="rebateOpen = false"
  >
    <template #title>
      <div class="flex items-center gap-2.5">
        <div
          class="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--astra-brand-line)] bg-[var(--astra-brand-bg)] text-[var(--ds-color-brand)]"
        >
          <Gift class="h-4 w-4" aria-hidden="true" />
        </div>
        <div>
          <h2 class="text-sm font-semibold" style="color: var(--ink-1)">{{ t('dash.about.rebateModal.title') }}</h2>
          <p class="text-xs text-[var(--ink-3)] mt-0.5">{{ t('dash.about.rebateModal.desc') }}</p>
        </div>
      </div>
    </template>

    <div class="flex items-center justify-between gap-2 pb-3 border-b" style="border-color: var(--line-1)">
      <div class="flex items-center gap-1.5 text-xs" style="color: var(--ink-2)">
        <Globe class="h-3.5 w-3.5 text-[var(--ds-color-brand)]" aria-hidden="true" />
        <span>{{ t('dash.about.rebateModal.mirrorLabel') }}</span>
      </div>
      <div class="inline-flex rounded-lg border p-0.5" style="border-color: var(--line-2); background: var(--surface-2)">
        <button
          type="button"
          class="h-7 px-2.5 rounded-md text-xs font-medium cursor-pointer transition-colors"
          :class="mirror === 'cn' ? 'bg-[var(--surface-1)] text-[var(--ds-color-brand)] font-semibold' : 'text-[var(--ink-2)] hover:text-[var(--ink-1)]'"
          @click="mirror = 'cn'"
        >
          {{ t('dash.about.rebateModal.mirrorCn') }}
        </button>
        <button
          type="button"
          class="h-7 px-2.5 rounded-md text-xs font-medium cursor-pointer transition-colors"
          :class="mirror === 'global' ? 'bg-[var(--surface-1)] text-[var(--ds-color-brand)] font-semibold' : 'text-[var(--ink-2)] hover:text-[var(--ink-1)]'"
          @click="mirror = 'global'"
        >
          {{ t('dash.about.rebateModal.mirrorGlobal') }}
        </button>
      </div>
    </div>

    <div class="mt-3 divide-y divide-[var(--line-1)]">
      <div
        v-for="ch in allChannels"
        :key="ch.key"
        class="py-3 first:pt-0 last:pb-0 flex flex-col gap-2.5"
      >
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="text-sm font-bold font-mono" style="color: var(--ink-1)">{{ ch.name }}</span>
            <span
              class="rounded px-2 py-0.5 text-3xs font-mono"
              :class="ch.isApiSupported
                ? 'bg-[var(--astra-brand-bg)] text-[var(--ds-color-brand)] font-semibold'
                : 'bg-[var(--surface-2)] text-[var(--ink-3)]'"
            >
              {{ ch.isApiSupported ? t('dash.about.rebateModal.okxBadge') : (ch.siblingSiteUrl ? t('dash.about.rebateModal.siblingBadge') : t('dash.about.rebateModal.partnerBadge')) }}
            </span>
          </div>
          <span
            v-if="ch.rebate"
            class="px-1.5 py-0.5 text-xs font-mono font-bold text-[var(--ink-strong)]"
          >
            {{ ch.rebate }} {{ t('dash.about.rebateModal.rebateRateSuffix') }}
          </span>
        </div>

        <p class="text-xs leading-relaxed" style="color: var(--ink-3)">
          {{ ch.isApiSupported ? t('dash.about.rebateModal.okxOldUserNote') : (ch.siblingSiteUrl ? t('dash.about.rebateModal.siblingNote') : t('dash.about.rebateModal.partnerNote')) }}
        </p>

        <div class="flex items-center justify-between gap-2 pt-1 flex-wrap">
          <div
            v-if="ch.code"
            class="flex items-center gap-2 rounded-xs px-2.5 py-1 bg-[var(--surface-2)]"
          >
            <span class="text-3xs" style="color: var(--ink-3)">{{ t('dash.about.rebateModal.codeLabel') }}</span>
            <span class="num text-xs font-bold font-mono" style="color: var(--ink-1)">{{ ch.code }}</span>
            <CopyButton :text="ch.code" />
          </div>
          <div class="flex items-center gap-1.5 ml-auto">
            <a
              v-if="ch.siblingSiteUrl"
              :href="ch.siblingSiteUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="btn btn-sm btn-quiet inline-flex items-center gap-1"
              @click="trackEvent('crosslink_click', { target: `astraquant_${ch.key}`, placement: 'rebate_modal' })"
            >
              <span>{{ t('dash.about.rebateModal.openSibling') }}</span>
              <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
              <ExternalLink class="h-3.5 w-3.5" aria-hidden="true" />
            </a>
            <CopyButton :text="publicHref(ch.href, 'rebate_modal_invite')" />
            <a
              :href="publicHref(ch.href, 'rebate_modal_invite')"
              @click.capture="externalClick('rebate_modal_invite')"
              target="_blank"
              rel="noopener noreferrer"
              class="btn btn-sm inline-flex items-center gap-1.5"
              :class="ch.isApiSupported ? 'btn-primary' : 'btn-quiet'"
              @click="trackEvent('rebate_click', { exchange: ch.key, placement: 'rebate_modal', mirror })"
            >
              <span>{{ t('dash.about.rebateModal.openAccount') }}</span>
              <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
              <ExternalLink class="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          </div>
        </div>
      </div>
    </div>

    <div class="mt-3 border-t border-[var(--line-1)] pt-3 flex items-start gap-2 text-xs text-[var(--ink-2)] leading-relaxed">
      <ShieldCheck class="h-4 w-4 shrink-0 mt-0.5 text-[var(--ink-3)]" aria-hidden="true" />
      <span>{{
        isOkxEdition
          ? t('dash.about.rebateModal.compatibilityNotice')
          : t('dash.about.rebateModal.venueNotice', undefined, { venue: editionState.display_name })
      }}</span>
    </div>

    <div v-if="!editionState.strict_promo_mode" class="mt-3 pt-2.5 border-t flex items-center justify-between" style="border-color: var(--line-1)">
      <a
        :href="publicHref(rebatesFooterHref, 'rebate_modal_rebates')"
        @click.capture="externalClick('rebate_modal_rebates')"
        target="_blank"
        rel="noopener noreferrer"
        class="link text-xs inline-flex items-center gap-1.5"
        @click="trackEvent('crosslink_click', { target: 'skillhub_rebates', placement: 'rebate_modal' })"
      >
        <span>{{ t('dash.about.rebateModal.footerLink') }}</span>
        <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
        <ExternalLink class="h-3.5 w-3.5" aria-hidden="true" />
      </a>
    </div>
  </BaseDialog>
</template>
