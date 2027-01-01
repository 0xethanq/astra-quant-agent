<script setup lang="ts">
import { usePublicLinks } from '../../composables/usePublicLinks';
import { computed, onMounted, ref } from 'vue';
import { KeyRound, BookOpen, Github, ExternalLink, RefreshCw, Sparkles } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { useReferralChannels } from '../../composables/useReferralChannels';
import { editionState } from '../../config/edition';
import { OFFICIAL_REPO } from '../../config/version';
import { trackEvent } from '../../utils/analytics';
import CopyButton from '../base/CopyButton.vue';
import QuickSetupModal from './QuickSetupModal.vue';

const store = useDashboardStore();
const { t, tm } = useI18n();
const { channels, load: loadChannels } = useReferralChannels();
const showWizard = ref(false);

onMounted(loadChannels);

const isOkxEdition = computed(() => editionState.venue === 'okx');
const repoHref = computed(() => editionState.repo_url || OFFICIAL_REPO);
const guideHref = computed(() => editionState.docs_guide_url || editionState.tradeskill_url || '');
const titleText = computed(() =>
  isOkxEdition.value
    ? t('dash.firstRun.title')
    : t('dash.firstRun.titleVenue', undefined, { venue: editionState.display_name }),
);
const disclosureText = computed(() =>
  isOkxEdition.value
    ? t('dash.firstRun.disclosure')
    : t('dash.firstRun.disclosureVenue', undefined, { venue: editionState.display_name }),
);

const steps = computed(() => {
  if (isOkxEdition.value) return tm('dash.firstRun.steps');
  const raw = tm('dash.firstRun.stepsNoPassphrase');
  const list = Array.isArray(raw) ? raw : [];
  return list.map((s) => String(s).replace(/\{venue\}/g, editionState.display_name));
});
const { publicHref, externalClick } = usePublicLinks();
</script>

<template>
  <section
    class="card-flat mb-3 border px-3.5 py-2.5"
    style="border-color: var(--warn-line); background-color: var(--warn-bg)"
    aria-labelledby="first-run-title"
  >
    <div class="flex flex-wrap items-center justify-between gap-2.5">
      <div class="min-w-0 flex-1 space-y-0.5">
        <header class="flex flex-wrap items-center gap-2">
          <KeyRound class="h-4 w-4 shrink-0" style="color: var(--warn)" aria-hidden="true" />
          <h2 id="first-run-title" class="section-title !mb-0 !text-sm" style="color: var(--ink-strong)">
            {{ titleText }}
          </h2>
          <span class="dsh-pill text-3xs" style="color: var(--warn); border-color: var(--warn-line)">
            {{ t('dash.firstRun.badge') }}
          </span>
        </header>
        <p class="text-xs leading-snug" style="color: var(--ink-2)">{{ t('dash.firstRun.compactLead') }}</p>
      </div>

      <div class="flex flex-wrap items-center gap-2 shrink-0">
        <button type="button" class="btn btn-primary btn-sm" @click="showWizard = true">
          <Sparkles class="h-3.5 w-3.5" aria-hidden="true" />
          <span>{{ t('dash.firstRun.wizardBtn') }}</span>
        </button>
        <RouterLink to="/admin/account#exchange-credentials" class="btn btn-ghost btn-sm">
          <KeyRound class="h-3.5 w-3.5" aria-hidden="true" />
          <span>{{ t('dash.firstRun.ctaAccount') }}</span>
        </RouterLink>
        <button type="button" class="btn btn-quiet btn-sm" @click="store.fetchDashboard?.()">
          <RefreshCw class="h-3.5 w-3.5" aria-hidden="true" />
          <span>{{ t('dash.firstRun.ctaRefresh') }}</span>
        </button>
      </div>
    </div>

    <details class="mt-2 border-t pt-2" style="border-color: var(--warn-line)">
      <summary class="cursor-pointer text-xs font-medium select-none" style="color: var(--ink-1)">
        {{ t('dash.firstRun.detailsToggle') }}
      </summary>

      <div class="mt-2.5 space-y-3">
        <ol class="space-y-1.5">
          <li
            v-for="(step, i) in steps"
            :key="i"
            class="flex gap-2 text-xs leading-body"
            style="color: var(--ink-2)"
          >
            <span class="num shrink-0 font-semibold" style="color: var(--warn)">{{ Number(i) + 1 }}.</span>
            <span>{{ step }}</span>
          </li>
        </ol>

        <!-- 第 1 步就要用到的开户入口：注册通道（后端出值，见 useReferralChannels） -->
        <div v-if="channels.length && !editionState.strict_promo_mode">
          <p class="t-label mb-1.5">{{ t('dash.firstRun.channelsTitle') }}</p>
          <div class="flex flex-wrap gap-2">
            <div
              v-for="ch in channels"
              :key="ch.key"
              class="inline-flex items-center gap-2 rounded-xs bg-[var(--surface-2)] px-2.5 py-1"
            >
              <span class="text-xs font-semibold" style="color: var(--ink-1)">{{ ch.name }}</span>
              <span v-if="ch.code" class="num text-3xs" style="color: var(--ink-3)">{{ ch.code }}</span>
              <a
                :href="publicHref(ch.invite_url, 'first_run_guide_invite')"
                @click.capture="externalClick('first_run_guide_invite')"
                target="_blank"
                rel="noopener noreferrer"
                class="btn btn-quiet btn-sm"
                :title="t('dash.firstRun.openChannel')"
                :aria-label="`${ch.name} · ${t('dash.firstRun.openChannel')}`"
              >
                <ExternalLink class="h-3.5 w-3.5" aria-hidden="true" />
                <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
              </a>
              <CopyButton :text="publicHref(ch.invite_url, 'first_run_guide_invite')" />
            </div>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <RouterLink to="/docs" class="btn btn-quiet btn-sm">
            <BookOpen class="h-3.5 w-3.5" aria-hidden="true" />
            {{ t('dash.firstRun.ctaDocs') }}
          </RouterLink>
          <a
            v-if="guideHref && !editionState.strict_promo_mode"
            :href="publicHref(guideHref, 'first_run_guide_guide')"
            @click.capture="externalClick('first_run_guide_guide')"
            target="_blank"
            rel="noopener noreferrer"
            class="btn btn-quiet btn-sm"
            @click="trackEvent('crosslink_click', { target: 'tradeskill_guide', placement: 'first_run_guide' })"
          >
            <ExternalLink class="h-3.5 w-3.5" aria-hidden="true" />
            <span>{{ t('dash.firstRun.ctaGuide') }}</span>
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
          <a
            :href="repoHref"
            target="_blank"
            rel="noopener noreferrer"
            class="btn btn-quiet btn-sm"
          >
            <Github class="h-3.5 w-3.5" aria-hidden="true" />
            {{ t('dash.firstRun.ctaRepo') }}
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </div>

        <p class="text-3xs leading-body" style="color: var(--ink-3)">
          {{ disclosureText }}
        </p>
      </div>
    </details>

    <!-- 开箱极速接入向导弹窗 -->
    <QuickSetupModal
      :open="showWizard"
      @close="showWizard = false"
      @saved="store.fetchDashboard?.()"
    />
  </section>
</template>
