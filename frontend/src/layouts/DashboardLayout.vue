<script setup lang="ts">
/**
 * DashboardLayout.vue · AstraQuant 量化交易工作台骨架布局
 * 采用侧边导航工作台架构、分层工作区设计、顶部控制条与全局决策轨迹/日志面板
 */
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useRouteFocus } from '../composables/useRouteFocus';
import { useDashboardStore } from '../stores/dashboard';
import { useI18n } from '../composables/useI18n';
import { APP_VERSION, OFFICIAL_REPO, SKILLHUB_SITE } from '../config/version';
import { useUi } from '../composables/useUi';
import { useLocalStorage } from '../composables/useLocalStorage';
import { publicTabs } from '../config/nav';
import { editionState } from '../config/edition';
import { trackEvent } from '../utils/analytics';
import FirstRunGuide from '../components/dashboard/FirstRunGuide.vue';
import {
  BookOpen,
  Cpu,
  ExternalLink,
  Github,
  X,
} from 'lucide-vue-next';

import TopBar from '../components/dashboard/TopBar.vue';
import MobileTabBar from '../components/dashboard/MobileTabBar.vue';
import MatrixView from '../views/dashboard/MatrixView.vue';

// 性能优化：非首屏工作台按需异步加载（代码分割），大幅减小初始首屏 Bundle 体积
const RadarView = defineAsyncComponent(() => import('../views/dashboard/RadarView.vue'));
const NewsView = defineAsyncComponent(() => import('../views/dashboard/NewsView.vue'));
const EvolutionView = defineAsyncComponent(() => import('../views/dashboard/EvolutionView.vue'));
const LedgerView = defineAsyncComponent(() => import('../views/dashboard/LedgerView.vue'));
import AboutModal from '../components/dashboard/AboutModal.vue';
import RebateModal from '../components/dashboard/RebateModal.vue';
import SkipLink from '../components/base/SkipLink.vue';
import TrajectoryPanel from '../components/dashboard/TrajectoryPanel.vue';

const route = useRoute();

useRouteFocus();
const router = useRouter();
const store = useDashboardStore();
const { t } = useI18n();
const { aboutOpen, trajectoryOpen } = useUi();

const sidebarCollapsed = useLocalStorage('astra_sidebar_collapsed', false);

// 窄屏导航抽屉响应监听
const NARROW_QUERY = '(max-width: 767px)';
const isNarrow = ref(false);
const mobileNavOpen = ref(false);
let _mq: MediaQueryList | null = null;

function _syncNarrow(e: MediaQueryList | MediaQueryListEvent) {
  isNarrow.value = e.matches;
  if (!e.matches) mobileNavOpen.value = false;  // 回到桌面端：抽屉态必须清掉
}

/** 顶栏按钮的唯一语义：切换「导航可见性」——桌面=折叠/展开，窄屏=开合抽屉。 */
function toggleNav() {
  if (isNarrow.value) mobileNavOpen.value = !mobileNavOpen.value;
  else sidebarCollapsed.value = !sidebarCollapsed.value;
}
/** 传给顶栏的「导航是否可见」，两套形态共用一个图标语义。 */
const navExpanded = computed(() =>
  isNarrow.value ? mobileNavOpen.value : !sidebarCollapsed.value);
/** 桌面端折叠态（窄屏抽屉永远是完整宽度，标签/分组必须照常显示）。 */
const navCompact = computed(() => !isNarrow.value && sidebarCollapsed.value);

const activeTab = computed(() => (route.meta?.tab as string) || 'trading');
const strictPromo = computed(() => editionState.strict_promo_mode);
const repoHref = computed(() => editionState.repo_url || OFFICIAL_REPO);
const skillsHref = computed(() => editionState.tradeskill_url || SKILLHUB_SITE);
const guideHref = computed(() => editionState.docs_guide_url || '');
const siblingEditions = computed(() =>
  strictPromo.value || editionState.sibling_editions.length <= 1 ? [] : editionState.sibling_editions,
);

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && mobileNavOpen.value) {
    mobileNavOpen.value = false;
  }
}

watch(mobileNavOpen, (open) => {
  if (typeof document !== 'undefined') {
    document.body.style.overflow = open ? 'hidden' : '';
  }
});

watch(activeTab, (v) => {
  store.activeTab = v as any;
  mobileNavOpen.value = false;   // 切页即收起窄屏抽屉
}, { immediate: true });

onMounted(() => {
  _mq = window.matchMedia(NARROW_QUERY);
  _syncNarrow(_mq);
  _mq.addEventListener('change', _syncNarrow);
  window.addEventListener('keydown', onKeydown);
  store.startPolling(3000);
});
onUnmounted(() => {
  _mq?.removeEventListener('change', _syncNarrow);
  window.removeEventListener('keydown', onKeydown);
  if (typeof document !== 'undefined') document.body.style.overflow = '';
  store.stopPolling();
});

function go(path: string) {
  mobileNavOpen.value = false;
  if (route.path !== path) router.push(path);
}
</script>

<template>
  <div
    class="flex flex-col min-h-screen w-full text-xs"
    style="color: var(--ink-1)"
  >
    <SkipLink />
    <!-- 移动端抽屉导航（严格遵循 tokens.css --z-drawer: 60，高于顶栏与底栏 --z-header: 40） -->
    <aside
      id="dashboard-sidebar"
      class="flex flex-col shrink-0 border-e transition-transform duration-200 ease-out z-[var(--z-drawer)] select-none fixed inset-y-0 left-0 w-[min(284px,82vw)] md:hidden"
      :class="mobileNavOpen ? 'translate-x-0' : '-translate-x-full'"
      :inert="!mobileNavOpen"
      :aria-hidden="!mobileNavOpen"
      style="background-color: var(--surface-sidebar); border-color: var(--line-2); box-shadow: var(--shadow-dialog)"
    >
      <!-- 品牌头部与右上角关闭按钮 -->
      <div
        class="flex h-14 items-center justify-between gap-2 px-4 shrink-0 border-b"
        style="border-color: var(--line-1)"
      >
        <RouterLink
          to="/"
          class="flex items-center gap-2 min-w-0 cursor-pointer no-underline transition-opacity hover:opacity-85"
          style="color: inherit"
          :aria-label="t('brand.name')"
          @click="mobileNavOpen = false"
        >
          <img src="/favicon.svg" alt="" class="h-7 w-7 shrink-0 rounded-lg" />
          <span v-if="!navCompact" class="font-bold tracking-[-0.03em] text-base text-[var(--ink-strong)] truncate">
            Astra<span class="text-[var(--ds-color-brand)]">Quant</span>
          </span>
          <span v-if="!navCompact" class="dsh-status-dot active shrink-0" :title="t('dash.shell.nav.liveDot')" />
        </RouterLink>

        <div class="flex items-center gap-1.5 shrink-0">
          <span
            class="rounded px-1.5 py-0.5 text-3xs font-mono font-medium border"
            style="background-color: var(--surface-2); border-color: var(--line-1); color: var(--ink-3)"
          >
            {{ APP_VERSION }}
          </span>
          <button
            type="button"
            class="btn btn-quiet btn-icon h-8 w-8 cursor-pointer"
            :title="t('dash.shell.nav.closeMobile')"
            :aria-label="t('dash.shell.nav.closeMobile')"
            :aria-expanded="navExpanded"
            :aria-controls="'dashboard-sidebar'"
            @click="toggleNav"
          >
            <X class="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>

      <!-- 工作台频道列表 -->
      <div class="flex-1 overflow-y-auto px-2 py-3 space-y-1">
        <div
          v-if="!navCompact"
          class="px-2 py-1 text-3xs font-semibold uppercase tracking-wider text-[var(--ink-3)]"
        >
          {{ t('dash.shell.nav.groupCore') }}
        </div>

        <button
          v-for="tab in publicTabs"
          :key="tab.key"
          type="button"
          class="w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-xs font-medium cursor-pointer transition-all relative overflow-hidden group"
          :class="
            activeTab === tab.key
              ? 'bg-[var(--surface-2)] text-[var(--ink-strong)] font-semibold border border-[var(--line-1)]'
              : 'text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-1)] border border-transparent'
          "
          :title="navCompact ? t(tab.labelKey) : undefined"
          :aria-current="activeTab === tab.key ? 'page' : undefined"
          @click="go(tab.path)"
        >
          <component
            :is="tab.icon"
            class="h-4 w-4 shrink-0 transition-colors"
            :class="activeTab === tab.key ? 'text-[var(--ds-color-brand)]' : 'opacity-70 group-hover:opacity-100'"
          />
          <span v-if="!navCompact" class="truncate">{{ t(tab.labelKey) }}</span>
        </button>

        <div class="my-2.5" />

        <div
          v-if="!navCompact"
          class="px-2 py-1 text-3xs font-semibold uppercase tracking-wider text-[var(--ink-3)]"
        >
          {{ t('dash.shell.nav.groupRef') }}
        </div>

        <button type="button"
          class="w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-xs font-medium text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-1)] border border-transparent cursor-pointer transition-all"
          :title="navCompact ? t('dash.shell.nav.docsTitle') : undefined"
          :aria-current="route.path === '/docs' ? 'page' : undefined"
          @click="go('/docs')"
        >
          <BookOpen class="h-4 w-4 shrink-0" />
          <span v-if="!navCompact">{{ t('dash.shell.nav.docs') }}</span>
        </button>

        <template v-if="!strictPromo">
          <a
            :href="skillsHref"
            target="_blank"
            rel="noopener noreferrer"
            class="w-full flex items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs font-medium text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-1)] border border-transparent no-underline transition-all"
            @click="mobileNavOpen = false; trackEvent('crosslink_click', { target: 'skillhub', placement: 'mobile_drawer' })"
          >
            <span class="flex items-center gap-2.5 min-w-0">
              <Cpu class="h-4 w-4 shrink-0 text-[var(--ds-color-brand)]" aria-hidden="true" />
              <span v-if="!navCompact" class="truncate">{{ t('dash.shell.nav.skills') }} · TradeSkill</span>
            </span>
            <ExternalLink v-if="!navCompact" class="h-3.5 w-3.5 shrink-0 opacity-60" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>

          <a
            v-if="guideHref"
            :href="guideHref"
            target="_blank"
            rel="noopener noreferrer"
            class="w-full flex items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs font-medium text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-1)] border border-transparent no-underline transition-all"
            @click="mobileNavOpen = false; trackEvent('crosslink_click', { target: 'tradeskill_guide', placement: 'mobile_drawer' })"
          >
            <span class="flex items-center gap-2.5 min-w-0">
              <BookOpen class="h-4 w-4 shrink-0 opacity-75" aria-hidden="true" />
              <span v-if="!navCompact" class="truncate">{{ t('dash.shell.nav.guideLink') }}</span>
            </span>
            <ExternalLink v-if="!navCompact" class="h-3.5 w-3.5 shrink-0 opacity-60" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </template>

        <template v-if="siblingEditions.length && !navCompact">
          <div class="my-2.5" />
          <div class="px-2 py-1 text-3xs font-semibold uppercase tracking-wider text-[var(--ink-3)]">
            {{ t('dash.shell.nav.editionsTitle') }}
          </div>
          <a
            v-for="item in siblingEditions"
            :key="item.venue"
            :href="item.site_url"
            target="_blank"
            rel="noopener noreferrer"
            class="w-full flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-xs no-underline transition-all"
            :class="item.current
              ? 'bg-[var(--surface-2)] text-[var(--ink-strong)] font-semibold border border-[var(--line-1)]'
              : 'text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-1)] border border-transparent'"
            @click="mobileNavOpen = false; trackEvent('crosslink_click', { target: `astraquant_${item.venue}`, placement: 'mobile_drawer' })"
          >
            <span class="truncate">{{ item.api_label }}</span>
            <span v-if="item.current" class="text-4xs font-mono text-[var(--ds-color-brand)]">
              {{ t('dash.shell.nav.editionCurrent') }}
            </span>
            <ExternalLink v-else class="h-3 w-3 shrink-0 opacity-60" aria-hidden="true" />
            <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
          </a>
        </template>
      </div>

      <!-- 侧边栏底栏：适配安全区，提供关于入口与开源仓库 -->
      <div
        class="px-3 pt-2.5 flex items-center justify-between gap-2 border-t shrink-0"
        style="background-color: var(--surface-sidebar); border-color: var(--line-1); padding-bottom: max(0.75rem, env(safe-area-inset-bottom))"
      >
        <button type="button"
          class="btn btn-quiet h-8 px-2.5 text-xs font-medium cursor-pointer"
          @click="mobileNavOpen = false; aboutOpen = true"
        >
          {{ t('dash.shell.nav.about') }}
        </button>

        <a
          :href="repoHref"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium text-[var(--ink-2)] hover:bg-[var(--surface-2)] hover:text-[var(--ink-strong)] no-underline transition-colors"
          :title="t('dash.about.repo.visit')"
          @click="mobileNavOpen = false; trackEvent('external_click', { target: 'github', placement: 'mobile_drawer' })"
        >
          <Github class="h-3.5 w-3.5" aria-hidden="true" />
          <span>GitHub</span>
          <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
        </a>
      </div>
    </aside>

    <!-- 窄屏抽屉遮罩：z-[var(--z-float)] (50) 压暗顶栏与底栏 (40)，低于抽屉 (60) -->
    <Transition name="fade">
      <div
        v-if="mobileNavOpen"
        class="fixed inset-0 z-[var(--z-float)] backdrop-blur-[2px] md:hidden"
        style="background-color: var(--overlay-scrim)"
        @click="mobileNavOpen = false"
      />
    </Transition>

    <!-- 一体化全宽工作区（无左侧栏割裂，图表与矩阵完全展开） -->
    <div class="flex-1 flex flex-col min-w-0 w-full">
      <!-- 顶栏一体化导航条 -->
      <TopBar
        :nav-expanded="mobileNavOpen"
        @toggle-sidebar="mobileNavOpen = !mobileNavOpen"
      />

      <!-- 主工作区：原生 window 文档滚动 + 居宽 1440px 留白画布 -->
      <main
        id="main-content"
        tabindex="-1"
        class="flex-1 min-w-0 overflow-x-clip outline-none"
      >
        <div class="mx-auto w-full max-w-[1440px] px-3.5 sm:px-8 pt-4 sm:pt-8 pb-24 md:pb-14">
          <!-- 陌生人的第一公里：只在读不到账户数据时出现，就绪即消失 -->
          <FirstRunGuide />
          <KeepAlive :max="5">
            <MatrixView v-if="activeTab === 'trading'" key="trading" />
            <RadarView v-else-if="activeTab === 'factors'" key="factors" />
            <NewsView v-else-if="activeTab === 'news'" key="news" />
            <EvolutionView v-else-if="activeTab === 'lab'" key="lab" />
            <LedgerView v-else-if="activeTab === 'history'" key="history" />
          </KeepAlive>
        </div>
      </main>

      <!-- 移动端底部导航栏 -->
      <MobileTabBar class="md:hidden" />
    </div>

    <!-- 全局浮层组件 -->
    <TrajectoryPanel :open="trajectoryOpen" @close="trajectoryOpen = false" />
    <AboutModal />
    <RebateModal />
  </div>
</template>
