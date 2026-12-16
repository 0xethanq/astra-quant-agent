<script setup lang="ts">
import { useI18n } from '../../composables/useI18n';
import { APP_VERSION, APP_RELEASE_STAGE, OFFICIAL_REPO } from '../../config/version';
import { trackEvent } from '../../utils/analytics';

const { t } = useI18n();
const stars = 434;
</script>

<template>
  <footer class="mx-auto flex w-full max-w-[1440px] flex-wrap items-center justify-between gap-3 px-4 pb-24 pt-4 text-xs leading-relaxed text-[var(--ink-2)] sm:px-8 md:pb-6">
    <div>
      <p>{{ t('dash.firstRun.public.risk') }}</p>
      <p>{{ t('dash.firstRun.public.attribution') }}</p>
    </div>
    <div class="flex items-center gap-3">
      <a class="badge" :href="OFFICIAL_REPO + '/releases'" target="_blank" rel="noopener noreferrer"
        @click="trackEvent('external_click', { target: 'releases', placement: 'footer' })">{{ APP_VERSION }} {{ APP_RELEASE_STAGE }}<span class="sr-only">{{ t('common.opensInNewTab') }}</span></a>
      <a class="underline" :href="OFFICIAL_REPO" target="_blank" rel="noopener noreferrer"
        @click="trackEvent('external_click', { target: 'github', placement: 'footer' })">GitHub · {{ stars }} ★<span class="sr-only">{{ t('common.opensInNewTab') }}</span></a>
    </div>
  </footer>
</template>
