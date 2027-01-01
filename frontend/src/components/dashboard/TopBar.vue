<script setup lang="ts">
/** 工作台顶部导航栏：品牌标识、主工作台标签切换、运行状态与全局设置入口 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useLocalStorage } from '../../composables/useLocalStorage';
import { Activity, ArrowUpCircle, ChevronsLeft, ChevronsRight, Eye } from 'lucide-vue-next';
import { Manual, ConsoleWindow } from '../base/navigationIcons';
import { publicTabs } from '../../config/nav';
import { prefetchRoute } from '../../router/prefetch';
import { useAuthStore } from '../../stores/auth';
import { useI18n } from '../../composables/useI18n';
import { useUi } from '../../composables/useUi';
import { useUpdateNotice } from '../../composables/useUpdateNotice';
import WorkspaceSearch from '../base/WorkspaceSearch.vue';
import DataStatus from './DataStatus.vue';
import EditionSwitcher from './EditionSwitcher.vue';
import SettingsPopover from './SettingsPopover.vue';

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const { t } = useI18n();
const { peekOpen, trajectoryOpen } = useUi();
const { updateAvailable, latestVersion } = useUpdateNotice();

const activeTabKey = computed(() => (route.meta?.tab as string) || 'home');
const showAdminUpdatePill = computed(() => auth.isAuthenticated && updateAvailable.value);

const compact = useLocalStorage('astra.desk.compact', false);
const pageTitle = computed(() => activeTabKey.value === 'home'
  ? 'nav.workspace.desk'
  : publicTabs.find(tab => tab.key === activeTabKey.value)?.labelKey);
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
  <aside id="desk-navigation" class="desk-rail hidden md:flex" :class="{ compact }">
    <RouterLink to="/" class="rail-brand hover:opacity-85 transition-opacity" :aria-label="t('brand.name')">
      <img src="/favicon.svg" alt="" class="size-8 shrink-0" />
      <span class="rail-label">Astra<span class="text-[var(--ds-color-brand)]">Quant</span></span>
    </RouterLink>
    <nav class="overflow-x-auto" aria-label="Main Navigation">
      <button
        v-for="tab in publicTabs"
        :key="tab.key"
        type="button"
        class="rail-link"
        :class="activeTabKey === tab.key
          ? 'text-[var(--ink-strong)] font-semibold'
          : 'text-[var(--ink-2)] hover:bg-[var(--surface-2)]'"
        :title="t(tab.labelKey)"
        :aria-label="t(tab.labelKey)"
        :aria-current="activeTabKey === tab.key ? 'page' : undefined"
        @pointerenter="prefetchRoute(tab.path)"
        @focus="prefetchRoute(tab.path)"
        @click="go(tab.path)"
      >
        <component :is="tab.icon" :size="19" :stroke-width="1.8" aria-hidden="true" />
        <span class="rail-label">{{ t(tab.labelKey) }}</span>
      </button>
    </nav>
    <div class="mt-auto pt-5">
      <RouterLink v-for="link in [{ path: '/docs', icon: Manual, key: 'docs' }, { path: '/admin', icon: ConsoleWindow, key: 'console' }]"
        :key="link.key" :to="link.path" class="rail-link" :title="t(`nav.actions.${link.key}`)" :aria-label="t(`nav.actions.${link.key}`)"
        @pointerenter="prefetchRoute(link.path)" @focus="prefetchRoute(link.path)">
        <component :is="link.icon" :size="19" :stroke-width="1.8" aria-hidden="true" />
        <span class="rail-label">{{ t(`nav.actions.${link.key}`) }}</span>
      </RouterLink>
      <button type="button" class="rail-link rail-toggle" :aria-expanded="!compact" aria-controls="desk-navigation"
        :aria-label="t(compact ? 'dash.shell.nav.expand' : 'dash.shell.nav.collapse')"
        :title="t(compact ? 'dash.shell.nav.expand' : 'dash.shell.nav.collapse')" @click="compact = !compact">
        <component :is="compact ? ChevronsRight : ChevronsLeft" :size="19" :stroke-width="1.8" aria-hidden="true" />
        <span class="rail-label">{{ t(compact ? 'dash.shell.nav.expand' : 'dash.shell.nav.collapse') }}</span>
      </button>
    </div>
  </aside>
  <header
    class="sticky top-0 z-[var(--z-header)] aq-topbar min-h-14 w-full min-w-0"
    :class="{ 'is-scrolled': scrolled }"
  >
    <div class="mx-auto flex h-14 md:h-16 w-full max-w-[1600px] items-center justify-between gap-2 px-3 sm:px-6 2xl:px-8">
      <div class="desk-identity flex flex-1 items-center gap-1.5 sm:gap-2 md:gap-4 min-w-0">
        <RouterLink to="/" class="flex items-center gap-1.5 sm:gap-2 md:hidden shrink-0 hover:opacity-85 transition-opacity" :aria-label="t('brand.name')">
          <img src="/favicon.svg" alt="" class="size-7 shrink-0" />
          <span class="desk-wordmark font-bold tracking-tight text-sm sm:text-base">Astra<span class="text-[var(--ds-color-brand)]">Quant</span></span>
        </RouterLink>
        <span v-if="pageTitle && (activeTabKey === 'home' || scrolled)" class="hidden md:block text-base font-semibold tracking-tight truncate">
          {{ t(pageTitle) }}
        </span>
        <EditionSwitcher compact />
      </div>

      <!-- 右侧：当前提示词 · 轨迹（移动端收进设置弹层防顶栏拥挤）/ 管理员更新提醒 · 后台管理 · 设置弹层 -->
      <div class="flex items-center gap-1 sm:gap-2.5 shrink-0">
        <div class="flex items-center gap-0.5">
          <!-- 仅对已登录管理员显示更新提醒，避免未登录游客误跳登录页 -->
          <button
            v-if="showAdminUpdatePill"
            type="button"
            class="inline-flex h-8 items-center gap-1.5 rounded-lg border-0 px-2 sm:px-2.5 text-3xs font-semibold cursor-pointer transition-colors bg-[var(--warn-bg)] text-[var(--warn)] hover:bg-[var(--surface-2)]"
            :aria-label="t('dash.shell.updateTooltip', undefined, { version: latestVersion })"
            :title="t('dash.shell.updateTooltip', undefined, { version: latestVersion })"
            @click="router.push('/admin/system/version')"
          >
            <ArrowUpCircle class="h-3.5 w-3.5" />
            <span class="hidden sm:inline">{{ t('dash.shell.updateAvailable') }}</span>
            <span class="hidden sm:inline num text-4xs font-mono">v{{ latestVersion }}</span>
          </button>

          <!-- 当前提示词透视入口（桌面/平板直出，手机窄屏收进设置菜单） -->
          <button
            type="button"
            class="hidden sm:inline-flex h-8 items-center justify-center gap-1.5 rounded-lg border-0 px-2.5 text-3xs font-medium cursor-pointer transition-colors bg-transparent hover:bg-[var(--surface-2)] text-[var(--ink-2)] hover:text-[var(--ink-strong)]"
            :title="t('nav.actions.promptPeek')"
            :aria-label="t('nav.actions.promptPeek')"
            @click="peekOpen = true"
          >
            <Eye class="h-3.5 w-3.5 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="hidden lg:inline">{{ t('nav.actions.promptPeek') }}</span>
          </button>

          <!-- 运行记录与决策轨迹入口（桌面/平板直出，手机窄屏收进设置菜单） -->
          <button
            type="button"
            class="hidden sm:inline-flex h-8 items-center justify-center gap-1.5 rounded-lg border-0 px-2.5 text-3xs font-medium cursor-pointer transition-colors bg-transparent hover:bg-[var(--surface-2)] text-[var(--ink-2)] hover:text-[var(--ink-strong)]"
            :title="t('dash.shell.trajectoryBtn')"
            :aria-label="t('dash.shell.trajectoryBtn')"
            @click="trajectoryOpen = true"
          >
            <Activity class="h-3.5 w-3.5 text-[var(--ink-3)]" aria-hidden="true" />
            <span class="hidden lg:inline">{{ t('dash.shell.trajectoryBtn') }}</span>
          </button>
        </div>

        <RouterLink
          to="/admin"
          class="inline-flex md:hidden h-8 shrink-0 items-center justify-center gap-1 rounded-full border border-[var(--line-2)] px-2.5 text-3xs font-medium whitespace-nowrap no-underline transition-colors bg-[var(--surface-2)] text-[var(--ink-strong)] hover:border-[var(--line-1)] hover:bg-[var(--surface-3)]"
          :title="t('nav.actions.console')"
          :aria-label="t('nav.actions.console')"
        >
          <ConsoleWindow :size="14" :stroke-width="1.8" aria-hidden="true" />
          <span class="max-[340px]:hidden" :class="{ 'max-[400px]:hidden': showAdminUpdatePill }">{{ t('nav.actions.console') }}</span>
        </RouterLink>

        <WorkspaceSearch />
        <SettingsPopover />
      </div>
    </div>

    <!-- 全宽三级熔断警示横幅（仅熔断触发时展示，不挤压顶栏导航） -->
    <DataStatus mode="banner" />
  </header>
</template>

<style scoped>
.desk-identity { container-type: inline-size; }
@container (max-width: 240px) {
  .desk-wordmark { display: none; }
}
.desk-rail {
  position: sticky;
  top: 0;
  grid-row: 1 / 3;
  flex-direction: column;
  width: 184px;
  transition: width var(--dur-base) var(--ease-out);
  overflow-x: hidden;
  height: 100dvh;
  overflow-y: auto;
  padding: 0 12px 16px;
  background: var(--surface-sidebar);
  border-right: 1px solid var(--ds-color-border-subtle);
}
.rail-brand, .rail-link {
  display: flex;
  align-items: center;
  gap: 12px;
  padding-inline: 12px;
  text-decoration: none;
  white-space: nowrap;
}
.rail-brand {
  min-height: 64px;
  margin-bottom: 16px;
  font-size: var(--text-lg);
  font-weight: 700;
  letter-spacing: -.04em;
  gap: 8px;
  color: var(--ink-strong);
}
.rail-link {
  position: relative;
  width: 100%;
  min-height: 40px;
  margin-block: 4px;
  border: 1px solid transparent;
  border-radius: var(--r-card);
  cursor: pointer;
  color: var(--ink-2);
  font-size: var(--text-sm);
  transition: color var(--dur-fast) var(--ease-out), background-color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
}
.rail-link :deep(svg) { flex-shrink: 0; }
.rail-link:hover { background: var(--surface-2); color: var(--ink-strong); }
.rail-link[aria-current] {
  color: var(--ink-strong);
  background: var(--ds-color-bg-selected);
}
.rail-link[aria-current] :deep(svg) { color: var(--ds-color-brand); }
@media (min-width: 1024px) {
  .desk-rail:not(.compact) .rail-link[aria-current]::after {
    content: '';
    position: absolute;
    right: var(--ds-space-3);
    width: 10px;
    height: 12px;
    background: var(--ds-color-spark);
    clip-path: polygon(50% 0, 64% 36%, 100% 50%, 64% 64%, 50% 100%, 36% 64%, 0 50%, 36% 36%);
  }
  .desk-rail:not(.compact) .rail-link[aria-current] { padding-right: var(--ds-space-5); }
}
.rail-toggle { margin-top: 16px; }
.compact { width: 68px; }
.compact .rail-label { display: none; }
.compact .rail-brand, .compact .rail-link { justify-content: center; padding: 0; }
@media (max-width: 1023px) {
  .desk-rail { width: 68px; }
  .rail-label, .rail-toggle { display: none; }
  .rail-brand, .rail-link { justify-content: center; padding: 0; }
}
</style>
