<script setup lang="ts">
/** 工作台顶部导航栏：品牌标识、主工作台标签切换、运行状态与全局设置入口 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import {
  Activity,
  BookOpen,
  ArrowUpCircle,
  ExternalLink,
  Gift,
  Github,
  Menu,
} from 'lucide-vue-next';
import { publicTabs } from '../../config/nav';
import { editionState } from '../../config/edition';
import { SKILLHUB_SITE, OFFICIAL_REPO } from '../../config/version';
import { useI18n } from '../../composables/useI18n';
import { useUi } from '../../composables/useUi';
import { useUpdateNotice } from '../../composables/useUpdateNotice';
import { trackEvent } from '../../utils/analytics';
import DataStatus from './DataStatus.vue';
import EditionSwitcher from './EditionSwitcher.vue';
import SettingsPopover from './SettingsPopover.vue';

defineProps<{
  /** 移动端抽屉是否已打开 */
  navExpanded?: boolean;
}>();

const emit = defineEmits<{
  (e: 'toggleSidebar'): void;
}>();

const route = useRoute();
const router = useRouter();
const { t } = useI18n();
const { trajectoryOpen, rebateOpen } = useUi();
const { updateAvailable, behindCount } = useUpdateNotice();

const repoHref = computed(() => editionState.repo_url || OFFICIAL_REPO);
const skillsHref = computed(() => editionState.tradeskill_url || SKILLHUB_SITE);
const strictPromo = computed(() => editionState.strict_promo_mode);

const activeTabKey = computed(() => {
  const tabKey = (route.meta?.tab as string) || 'trading';
  return tabKey;
});

const scrolled = ref(false);
function onScroll() {
  scrolled.value = typeof window !== 'undefined' && window.scrollY > 0;
}

onMounted(() => {
  onScroll();
  window.addEventListener('scroll', onScroll, { passive: true });
});

onBeforeUnmount(() => {
  window.removeEventListener('scroll', onScroll);
});

function go(path: string) {
  router.push(path);
}
</script>

<template>
  <header
    class="sticky top-0 z-[var(--z-header)] aq-topbar min-h-14 sm:min-h-[72px] w-full shrink-0"
    :class="{ 'is-scrolled': scrolled }"
  >
    <div class="mx-auto flex h-14 sm:h-[72px] w-full max-w-[1440px] items-center justify-between gap-2 sm:gap-4 px-3 sm:px-8">
      <!-- 左侧：品牌 Logo 与字标 + 专版切换 + 下划线终端频道导航 -->
      <div class="flex items-center gap-2 sm:gap-4 xl:gap-7 min-w-0 flex-1 h-full">
        <div class="flex items-center gap-2 sm:gap-2.5 shrink-0">
          <button
            type="button"
            class="md:hidden inline-flex h-8 w-8 items-center justify-center rounded-lg border-0 text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-strong)] transition-colors cursor-pointer shrink-0"
            :aria-expanded="Boolean(navExpanded)"
            aria-controls="dashboard-sidebar"
            :aria-label="navExpanded ? t('dash.shell.nav.closeNav') : t('dash.shell.nav.openNav')"
            :title="navExpanded ? t('dash.shell.nav.closeNav') : t('dash.shell.nav.openNav')"
            @click="emit('toggleSidebar')"
          >
            <Menu class="h-4 w-4" aria-hidden="true" />
          </button>
          <!-- 品牌 Logo 与字标 -->
          <RouterLink
            to="/"
            class="flex items-center gap-2 sm:gap-2.5 cursor-pointer no-underline transition-opacity hover:opacity-85 shrink-0"
            style="color: inherit"
            :aria-label="t('brand.name')"
          >
            <img src="/favicon.svg" alt="" class="h-7 w-7 sm:h-9 sm:w-9 rounded-lg shrink-0" />
            <span class="font-bold tracking-[-0.03em] text-base sm:text-lg text-[var(--ink-strong)]">
              Astra<span class="text-[var(--ds-color-brand)]">Quant</span>
            </span>
          </RouterLink>
          <EditionSwitcher compact />
        </div>

        <!-- 桌面端全高下划线导航项（横向溢出安全裁切，避免窄桌面或超长英文标签与右侧控件重叠） -->
        <nav class="hidden md:flex items-center gap-0.5 xl:gap-1.5 min-w-0 h-full overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" aria-label="Main Navigation">
          <button
            v-for="tab in publicTabs"
            :key="tab.key"
            type="button"
            class="relative inline-flex items-center shrink-0 h-full px-2.5 xl:px-3 text-sm font-medium cursor-pointer transition-colors whitespace-nowrap"
            :class="activeTabKey === tab.key
              ? 'text-[var(--ink-strong)] font-semibold'
              : 'text-[var(--ink-3)] hover:text-[var(--ink-1)]'"
            :aria-current="activeTabKey === tab.key ? 'page' : undefined"
            @click="go(tab.path)"
          >
            <span>{{ t(tab.labelKey) }}</span>
            <span
              class="absolute inset-x-2.5 xl:inset-x-3 bottom-3 h-0.5 rounded-full bg-[var(--ds-color-brand)] transition-[transform,opacity] duration-150 origin-center"
              :class="activeTabKey === tab.key ? 'opacity-100 scale-x-100' : 'opacity-0 scale-x-0'"
              aria-hidden="true"
            />
          </button>

          <button
            type="button"
            class="relative inline-flex items-center gap-1.5 shrink-0 h-full px-2.5 xl:px-3 text-sm font-medium cursor-pointer transition-colors whitespace-nowrap"
            :class="route.path === '/docs'
              ? 'text-[var(--ink-strong)] font-semibold'
              : 'text-[var(--ink-3)] hover:text-[var(--ink-1)]'"
            :aria-current="route.path === '/docs' ? 'page' : undefined"
            @click="go('/docs')"
          >
            <BookOpen class="h-3.5 w-3.5 opacity-70" />
            <span>{{ t('dash.shell.nav.docs') }}</span>
            <span
              class="absolute inset-x-2.5 xl:inset-x-3 bottom-3 h-0.5 rounded-full bg-[var(--ds-color-brand)] transition-[transform,opacity] duration-150 origin-center"
              :class="route.path === '/docs' ? 'opacity-100 scale-x-100' : 'opacity-0 scale-x-0'"
              aria-hidden="true"
            />
          </button>

          <a
            v-if="!strictPromo"
            :href="skillsHref"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1 shrink-0 h-full px-2.5 xl:px-3 text-sm font-medium transition-colors whitespace-nowrap text-[var(--ink-3)] hover:text-[var(--ink-1)]"
            @click="trackEvent('crosslink_click', { target: 'skillhub', placement: 'dashboard_topbar' })"
          >
            <span>{{ t('dash.shell.nav.skills') }}</span>
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
            <ExternalLink class="h-3 w-3 opacity-60" aria-hidden="true" />
          </a>
        </nav>
      </div>

      <!-- 右侧：运行状态 · 主操作 · 工具图标三段分组，无分割线干扰 -->
      <div class="flex items-center gap-1 sm:gap-2.5 shrink-0">
        <DataStatus class="hidden xl:flex rounded-md bg-[var(--surface-2)]/70 px-2.5 h-8 whitespace-nowrap" />

        <div class="flex items-center gap-0.5">
          <button
            v-if="!strictPromo"
            type="button"
            class="inline-flex h-8 w-8 sm:w-auto items-center justify-center gap-1.5 rounded-lg border-0 px-0 sm:px-2.5 text-3xs font-medium cursor-pointer transition-colors bg-transparent text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-strong)]"
            :title="t('dash.about.rebateModal.title')"
            :aria-label="t('dash.about.rebateModal.title')"
            @click="rebateOpen = true; trackEvent('rebate_modal_open', { placement: 'dashboard_topbar' })"
          >
            <Gift class="h-3.5 w-3.5 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="hidden sm:inline">{{ t('dash.shell.rebateBtn') }}</span>
          </button>

          <!-- 远端新版本更新提醒 -->
          <button
            v-if="updateAvailable"
            type="button"
            class="inline-flex h-8 items-center gap-1.5 rounded-lg border-0 px-2 sm:px-2.5 text-3xs font-semibold cursor-pointer transition-colors bg-[var(--warn-bg)] text-[var(--warn)] hover:bg-[var(--surface-2)]"
            :title="t('dash.shell.updateTooltip', undefined, { n: behindCount })"
            @click="router.push('/admin/backup?tab=version')"
          >
            <ArrowUpCircle class="h-3.5 w-3.5" />
            <span class="hidden sm:inline">{{ t('dash.shell.updateAvailable') }}</span>
            <span class="num text-4xs font-mono">{{ behindCount }}</span>
          </button>

          <!-- 运行记录与决策轨迹入口 -->
          <button
            type="button"
            class="inline-flex h-8 w-8 sm:w-auto items-center justify-center gap-1.5 rounded-lg border-0 px-0 sm:px-2.5 text-3xs font-medium cursor-pointer transition-colors bg-transparent hover:bg-[var(--surface-2)] text-[var(--ink-2)] hover:text-[var(--ink-strong)]"
            :title="t('dash.shell.trajectoryBtn')"
            :aria-label="t('dash.shell.trajectoryBtn')"
            @click="trajectoryOpen = true"
          >
            <Activity class="h-3.5 w-3.5 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="hidden sm:inline">{{ t('dash.shell.trajectoryBtn') }}</span>
          </button>
        </div>

        <div class="flex items-center gap-0.5">
          <!-- 开源代码仓库（窄屏收容至侧边抽屉底栏，桌面保留顶栏直达） -->
          <a
            :href="repoHref"
            target="_blank"
            rel="noopener noreferrer"
            class="hidden sm:inline-flex h-8 w-8 items-center justify-center rounded-lg border-0 text-[var(--ink-3)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-strong)] transition-colors"
            :title="t('dash.about.repo.visit')"
            :aria-label="t('dash.about.repo.visit')"
            @click="trackEvent('external_click', { target: 'github', placement: 'dashboard_topbar' })"
          >
            <Github class="h-3.5 w-3.5" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>

          <!-- 偏好设置 -->
          <SettingsPopover />
        </div>
      </div>
    </div>

    <!-- 全宽三级熔断警示横幅（仅熔断触发时展示，不挤压顶栏导航） -->
    <DataStatus mode="banner" />
  </header>
</template>
