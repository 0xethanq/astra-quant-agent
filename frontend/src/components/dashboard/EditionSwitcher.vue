<script setup lang="ts">
import { usePublicLinks } from '../../composables/usePublicLinks';
/**
 * EditionSwitcher.vue · 交易所专版标识与姊妹终端轻量化切换浮层
 * - 当 backend 返回 sibling_editions (>1) 且非 strict_promo_mode 时，提供可键盘/弹窗切换的专版入口
 * - 纯单所精简部署下（sibling_editions <= 1）仅渲染不可交互的紧凑版本徽标，保持零跨所干扰
 */
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue';
import { BookOpen, Check, ChevronDown, Compass, Cpu, ExternalLink } from 'lucide-vue-next';
import { editionState } from '../../config/edition';
import { HUB_SITE, SKILLHUB_SITE } from '../../config/version';
import { usePopoverFocus } from '../../composables/usePopoverFocus';
import { useI18n } from '../../composables/useI18n';
import { trackEvent } from '../../utils/analytics';

defineProps<{
  compact?: boolean;
}>();

const { t } = useI18n();
const open = ref(false);
const trigger = ref<HTMLElement | null>(null);
const panel = ref<HTMLElement | null>(null);
const panelId = useId();

const { release: releasePopoverFocus } = usePopoverFocus(panel, trigger, open);

const siblings = computed(() =>
  editionState.strict_promo_mode ? [] : (editionState.sibling_editions || []),
);
const canSwitch = computed(() => siblings.value.length > 1);
const skillsHref = computed(() => editionState.tradeskill_url || SKILLHUB_SITE);
const guideHref = computed(() => editionState.docs_guide_url || '');

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function onDocDown(e: MouseEvent) {
  const el = e.target as Node;
  if (open.value && !trigger.value?.contains(el) && !panel.value?.contains(el)) {
    open.value = false;
  }
}

function onEsc(e: KeyboardEvent) {
  if (e.key === 'Escape' && open.value) {
    open.value = false;
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocDown);
  window.addEventListener('keydown', onEsc);
});

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocDown);
  window.removeEventListener('keydown', onEsc);
  releasePopoverFocus();
});
const { publicHref, externalClick } = usePublicLinks();
</script>

<template>
  <div class="relative inline-flex items-center shrink-0">
    <button
      v-if="canSwitch"
      ref="trigger"
      type="button"
      class="inline-flex min-h-[var(--h-sm)] h-7 items-center gap-1 rounded-full border px-2 sm:px-2.5 text-3xs sm:text-xs font-mono font-semibold cursor-pointer transition-colors"
      :class="[
        compact ? 'max-w-[116px]' : '',
        open
          ? 'bg-[var(--surface-2)] border-[var(--ds-color-border-strong)] text-[var(--ink-strong)]'
          : 'bg-[var(--surface-2)] border-[var(--line-2)] text-[var(--ink-2)] hover:border-[var(--line-1)] hover:text-[var(--ink-strong)]',
      ]"
      :aria-expanded="open"
      aria-haspopup="menu"
      :aria-controls="open ? panelId : undefined"
      :aria-label="`${editionState.api_label} · ${t('dash.shell.nav.editionSwitchAria')}`"
      :title="t('dash.shell.nav.editionSwitchAria')"
      @click="open = !open"
    >
      <span class="truncate">{{ editionState.api_label }}</span>
      <ChevronDown
        class="h-3 w-3 shrink-0 opacity-75 transition-transform duration-150"
        :class="open ? 'rotate-180' : ''"
        aria-hidden="true"
      />
    </button>

    <span
      v-else
      class="inline-flex h-7 items-center rounded-md border px-2 text-xs font-mono font-medium select-none"
      style="background-color: var(--surface-2); border-color: var(--line-2); color: var(--ink-3)"
    >
      {{ editionState.api_label }}
    </span>

    <Transition name="pop">
      <div
        v-if="open && canSwitch"
        :id="panelId"
        ref="panel"
        tabindex="-1"
        role="menu"
        :aria-label="t('dash.shell.nav.editionSwitchAria')"
        class="float-panel fixed end-3 top-14 sm:absolute sm:start-0 sm:end-auto sm:top-9 z-[70] w-64 max-w-[calc(100vw-24px)] p-2 outline-none"
      >
        <p class="form-label px-2 py-1">{{ t('dash.shell.nav.editionsTitle') }}</p>
        <div class="space-y-0.5">
          <a
            v-for="item in siblings"
            :key="item.venue"
            :href="item.site_url"
            target="_blank"
            rel="noopener noreferrer"
            role="menuitem"
            class="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs no-underline transition-colors hover:bg-[var(--surface-3)]"
            :class="item.current ? 'bg-[var(--surface-2)] text-[var(--ink-strong)] font-semibold' : 'text-[var(--ink-1)]'"
            @click="open = false; trackEvent('crosslink_click', { target: `astraquant_${item.venue}`, placement: 'edition_switcher' })"
          >
            <div class="min-w-0">
              <div class="flex items-center gap-1.5">
                <span class="truncate">{{ item.api_label }}</span>
                <span
                  v-if="item.current"
                  class="rounded px-1.5 py-0.5 text-4xs font-mono border border-[var(--astra-brand-line)] bg-[var(--astra-brand-bg)] text-[var(--ds-color-brand)]"
                >
                  {{ t('dash.shell.nav.editionCurrent') }}
                </span>
              </div>
              <span class="block font-mono text-3xs text-[var(--ink-3)] truncate">{{ hostOf(item.site_url) }}</span>
            </div>
            <Check v-if="item.current" class="h-3.5 w-3.5 shrink-0 text-[var(--ds-color-brand)]" aria-hidden="true" />
            <ExternalLink v-else class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </div>

        <div class="mt-2 border-t pt-1.5 space-y-0.5" style="border-color: var(--line-1)">
          <p class="form-label px-2 py-1">{{ t('dash.shell.nav.ecosystemTitle') }}</p>
          <a
            :href="HUB_SITE"
            target="_blank"
            rel="noopener noreferrer"
            role="menuitem"
            class="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs no-underline text-[var(--ink-1)] transition-colors hover:bg-[var(--surface-3)]"
            @click="open = false; trackEvent('crosslink_click', { target: 'astraquant_hub', placement: 'edition_switcher' })"
          >
            <span class="inline-flex items-center gap-1.5 min-w-0 truncate">
              <Compass class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
              <span class="truncate">{{ t('dash.shell.nav.hubLink') }}</span>
            </span>
            <ExternalLink class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
          <a
            :href="publicHref(skillsHref, 'edition_switcher_skills')"
            @click.capture="externalClick('edition_switcher_skills')"
            target="_blank"
            rel="noopener noreferrer"
            role="menuitem"
            class="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs no-underline text-[var(--ink-1)] transition-colors hover:bg-[var(--surface-3)]"
            @click="open = false; trackEvent('crosslink_click', { target: 'skillhub', placement: 'edition_switcher' })"
          >
            <span class="inline-flex items-center gap-1.5 min-w-0 truncate">
              <Cpu class="h-3.5 w-3.5 shrink-0 text-[var(--ds-color-brand)]" aria-hidden="true" />
              <span class="truncate">{{ t('dash.shell.nav.skills') }} · TradeSkill</span>
            </span>
            <ExternalLink class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
          <a
            v-if="guideHref"
            :href="publicHref(guideHref, 'edition_switcher_guide')"
            @click.capture="externalClick('edition_switcher_guide')"
            target="_blank"
            rel="noopener noreferrer"
            role="menuitem"
            class="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs no-underline text-[var(--ink-1)] transition-colors hover:bg-[var(--surface-3)]"
            @click="open = false; trackEvent('crosslink_click', { target: 'tradeskill_guide', placement: 'edition_switcher' })"
          >
            <span class="inline-flex items-center gap-1.5 min-w-0 truncate">
              <BookOpen class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
              <span class="truncate">{{ t('dash.shell.nav.guideLink') }}</span>
            </span>
            <ExternalLink class="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </div>
      </div>
    </Transition>
  </div>
</template>
