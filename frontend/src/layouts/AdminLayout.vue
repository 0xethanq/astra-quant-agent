<script setup lang="ts">
/** 后台控制台主布局外壳（左侧导航栏、顶部状态工具栏与沉浸工作区容器） */
import { useModalFocus } from '../composables/useModalFocus';
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import {
  ChevronsLeft,
  ChevronsRight,
  Search,
  Menu,
  X,
  LogOut,
  ArrowLeft,
  Settings2,
  Sun,
  Moon,
  ArrowUpCircle,
  PauseCircle,
  Activity,
  Languages,
  Github,
  Cpu,
  ExternalLink,
} from 'lucide-vue-next';
import { useAuthStore } from '../stores/auth';
import { useI18n } from '../composables/useI18n';
import { setServerBusinessTimeZone } from '../utils/format';
import { useTheme } from '../composables/useTheme';
import { useLocalStorage } from '../composables/useLocalStorage';
import { useUpdateNotice } from '../composables/useUpdateNotice';
import { useAdminContext } from '../composables/useAdminContext';
import { useApi } from '../composables/useApi';
import { useTimezone } from '../composables/useTimezone';
import { fmtDateTime } from '../utils/format';
import { useRouteFocus } from '../composables/useRouteFocus';
import { adminGroups } from '../config/nav';
import { editionState } from '../config/edition';
import { APP_VERSION, OFFICIAL_REPO, SKILLHUB_SITE } from '../config/version';
import BaseDialog from '../components/base/BaseDialog.vue';
import BeijingClock from '../components/base/BeijingClock.vue';
import EditionSwitcher from '../components/dashboard/EditionSwitcher.vue';
import WorkspaceSearch from '../components/base/WorkspaceSearch.vue';
import SkipLink from '../components/base/SkipLink.vue';

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();
const { t, toggleLocale } = useI18n();
const { theme, toggleTheme } = useTheme();
const { updateAvailable, latestVersion } = useUpdateNotice();
const { shellContext, syncFromControlPlane } = useAdminContext();
const { activeTz } = useTimezone();
const { api } = useApi();
useRouteFocus();

const collapsed = useLocalStorage('astra_admin_sidebar', false);
const drawerOpen = ref(false);
const drawerPanel = ref<HTMLElement | null>(null);
const { sync: syncDrawerFocus, release: releaseDrawerFocus } = useModalFocus(
  drawerPanel,
  () => { drawerOpen.value = false; },
);
watch(drawerOpen, syncDrawerFocus);
function closeDesktopDrawer() {
  if (window.innerWidth >= 768) drawerOpen.value = false;
}

const settingsOpen = ref(false);
const tradingPaused = ref<boolean | null>(null);
const pendingProposalsCount = ref(0);
const stageRef = ref<HTMLElement | null>(null);
const adminScrolled = ref(false);

function syncAdminScroll() {
  adminScrolled.value = !isImmersiveAgent.value && (stageRef.value?.scrollTop || 0) > 0;
}

const currentKey = computed(() => (route.meta?.navKey as string) || (route.name as string) || 'admin-agent');
const isImmersiveAgent = computed(() => route.name === 'admin-agent');
const currentMeta = computed(() => {
  for (const g of adminGroups) {
    const hit = g.items.find((i) => i.key === currentKey.value);
    if (hit) return hit;
  }
  return null;
});

const operatorInitial = computed(() => (auth.user?.username || 'A').slice(0, 1).toUpperCase());
const strictPromo = computed(() => editionState.strict_promo_mode);
const repoHref = computed(() => editionState.repo_url || OFFICIAL_REPO);
const venueNotReady = computed(() => shellContext.value?.venue_ready === false);
const shellContextTitle = computed(() => {
  const ctx = shellContext.value;
  if (!ctx) return '';
  const sync = ctx.last_sync_at_ms ? fmtDateTime(ctx.last_sync_at_ms, activeTz.value).slice(-8) : '';
  return [ctx.venue, ctx.masked_account, ctx.active_version_name, sync].filter(Boolean).join(' · ');
});
const skillsGuideHref = computed(() => editionState.docs_guide_url || editionState.tradeskill_url || SKILLHUB_SITE);

function go(path: string) {
  drawerOpen.value = false;
  if (route.path !== path) router.push(path);
}

const utilityLinks = [
  { key: 'nav.actions.settings', icon: Settings2, run: () => { drawerOpen.value = false; settingsOpen.value = true; } },
  { key: 'nav.actions.backToScreen', icon: ArrowLeft, run: () => go('/') },
];

function logout() {
  auth.logout();
  router.push('/admin/login');
}

async function refreshEngineBadge() {
  if (!auth.isAuthenticated) return;
  try {
    const data = await api('/api/v1/admin/control-plane/state');
    syncFromControlPlane(data);
    if (typeof data?.trading_paused === 'boolean') {
      tradingPaused.value = data.trading_paused;
    }
    if (typeof data?.timezone === 'string' && data.timezone.trim()) {
      setServerBusinessTimeZone(data.timezone);
    }
  } catch {
    // Non-blocking header indicator
  }
}

function onControlPlaneChanged(ev: Event) {
  const detail = (ev as CustomEvent)?.detail;
  if (detail && typeof detail.trading_paused === 'boolean') {
    tradingPaused.value = detail.trading_paused;
  } else {
    void refreshEngineBadge();
  }
}

async function refreshAgentPendingBadge() {
  if (!auth.isAuthenticated) return;
  try {
    const data = await api('/api/v1/admin/agent/pending-count');
    if (typeof data?.pending_proposals === 'number') {
      pendingProposalsCount.value = data.pending_proposals;
    }
  } catch {
    // Non-blocking badge
  }
}

function onAgentProposalsChanged() {
  void refreshAgentPendingBadge();
}

onMounted(() => {
  window.addEventListener('resize', closeDesktopDrawer);
  void refreshEngineBadge();
  void refreshAgentPendingBadge();
  window.addEventListener('astra:control-plane-changed', onControlPlaneChanged);
  window.addEventListener('astra:agent-proposals-changed', onAgentProposalsChanged);
});

onBeforeUnmount(() => {
  releaseDrawerFocus();
  window.removeEventListener('resize', closeDesktopDrawer);
  window.removeEventListener('astra:control-plane-changed', onControlPlaneChanged);
  window.removeEventListener('astra:agent-proposals-changed', onAgentProposalsChanged);
});

watch(() => route.path, () => {
  drawerOpen.value = false;
  settingsOpen.value = false;
  stageRef.value?.scrollTo({ top: 0 });
  adminScrolled.value = false;
});

watch(() => auth.isAuthenticated, (ok) => {
  if (!ok && route.path !== '/admin/login') {
    void router.replace('/admin/login');
  }
});
</script>

<template>
  <div class="wb">
    <SkipLink />

    <!-- ═══ 桌面侧边导航 ═══ -->
    <aside id="admin-desktop-sidebar" class="wb-rail" :class="{ 'is-collapsed': collapsed }">
      <div class="wb-brand">
        <img v-if="collapsed" src="/favicon.svg" class="wb-logo" alt="" />
        <div v-else class="wb-brand-text">
          <span class="wb-brand-name">Astra<span class="text-[var(--ds-color-brand)]">Quant</span></span>
          <span class="wb-version">{{ APP_VERSION }}</span>
        </div>
        <img v-if="!collapsed && !isImmersiveAgent" src="../assets/fay.svg" class="wb-fay" alt="" />
        <EditionSwitcher v-if="!collapsed" compact />
      </div>

      <nav class="wb-nav scroll-area">
        <WorkspaceSearch v-slot="{ show }" admin>
          <button type="button" class="wb-item" :title="t('nav.workspace.search')" @click="show">
            <Search :size="16" aria-hidden="true" />
            <span v-if="!collapsed">{{ t('nav.workspace.search') }}</span>
          </button>
        </WorkspaceSearch>
        <div v-for="g in adminGroups" :key="g.key" class="wb-group">
          <div v-if="!collapsed" class="wb-group-label">{{ t(g.labelKey) }}</div>
          <div v-else class="wb-group-sep" />
          <button
            v-for="item in g.items"
            :key="item.key"
            type="button"
            class="wb-item"
            :class="{ 'is-active': currentKey === item.key }"
            :title="collapsed ? t(item.labelKey) : undefined"
            :aria-current="currentKey === item.key ? 'page' : undefined"
            @click="go(item.path)"
          >
            <component :is="item.icon" :size="16" class="wb-item-icon" />
            <span v-if="!collapsed" class="wb-item-text">{{ t(item.labelKey) }}</span>
            <span
              v-if="!collapsed && item.key === 'admin-agent' && pendingProposalsCount > 0"
              class="wb-pending-badge mono num"
            >
              {{ pendingProposalsCount }}
            </span>
          </button>
        </div>
        <div class="wb-group mt-auto">
          <button v-for="link in utilityLinks" :key="link.key" type="button" class="wb-item"
            :title="t(link.key)" @click="link.run">
            <component :is="link.icon" :size="16" aria-hidden="true" />
            <span v-if="!collapsed">{{ t(link.key) }}</span>
            <ArrowUpCircle v-if="link.key === 'nav.actions.settings' && updateAvailable" :size="14"
              class="text-[var(--warn)]" :aria-label="t('dash.shell.updateAvailable')" />
          </button>
        </div>
      </nav>

      <div class="wb-rail-foot">
        <button type="button" class="wb-item"
          :title="t(collapsed ? 'admin.shell.expand' : 'admin.shell.collapse')"
          :aria-expanded="!collapsed" :aria-controls="'admin-desktop-sidebar'"
          @click="collapsed = !collapsed">
          <component :is="collapsed ? ChevronsRight : ChevronsLeft" :size="16" aria-hidden="true" />
          <span v-if="!collapsed">{{ t('admin.shell.collapse') }}</span>
        </button>

        <div v-if="auth.user && !collapsed" class="wb-user-card">
          <span class="wb-user-avatar mono">{{ operatorInitial }}</span>
          <div class="wb-user-meta">
            <span class="wb-user-name truncate">{{ auth.user.username }}</span>
            <span v-if="!auth.isSuperadmin" class="wb-user-role mono">
              {{ t('admin.shell.roleAdmin') }}
            </span>
          </div>
        </div>

        <a
          v-if="!strictPromo"
          :href="skillsGuideHref"
          target="_blank"
          rel="noopener noreferrer"
          class="wb-item no-underline"
          :title="collapsed ? t('dash.shell.nav.guideLink') : undefined"
        >
          <Cpu :size="16" class="wb-item-icon" aria-hidden="true" />
          <span v-if="!collapsed" class="wb-item-text flex-1">TradeSkill · {{ t('dash.shell.nav.guideLink') }}</span>
          <ExternalLink v-if="!collapsed" :size="13" class="wb-item-icon" aria-hidden="true" />
          <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
        </a>

        <a
          :href="repoHref"
          target="_blank"
          rel="noopener noreferrer"
          class="wb-item no-underline"
          :title="collapsed ? t('dash.about.repo.visit') : undefined"
        >
          <Github :size="16" class="wb-item-icon" aria-hidden="true" />
          <span v-if="!collapsed" class="wb-item-text flex-1">GitHub</span>
          <ExternalLink v-if="!collapsed" :size="13" class="wb-item-icon" aria-hidden="true" />
          <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
        </a>

        <button type="button" class="wb-item wb-item-danger" :title="t('nav.actions.logout')" @click="logout">
          <LogOut :size="16" class="wb-item-icon" />
          <span v-if="!collapsed" class="wb-item-text">{{ t('nav.actions.logout') }}</span>
        </button>
      </div>
    </aside>

    <!-- ═══ 主工位 ═══ -->
    <div class="wb-stage">
      <header class="wb-topbar aq-topbar" :class="{ 'is-scrolled': adminScrolled || isImmersiveAgent }">
        <button
          type="button"
          class="wb-icon-btn wb-burger"
          :title="drawerOpen ? t('admin.shell.collapse') : t('admin.shell.expand')"
          :aria-label="drawerOpen ? t('admin.shell.collapse') : t('admin.shell.expand')"
          :aria-expanded="drawerOpen"
          :aria-controls="drawerOpen ? 'admin-mobile-drawer' : undefined"
          @click="drawerOpen = !drawerOpen"
        >
          <Menu :size="16" />
        </button>

        <div v-show="isImmersiveAgent" id="agent-toolbar" class="min-w-max flex-1" />
        <h1 v-if="!isImmersiveAgent && currentMeta" class="min-w-0 truncate text-lg font-semibold tracking-tight">{{ t(currentMeta.labelKey) }}</h1>

        <div v-if="shellContext || tradingPaused !== null" class="wb-status-group">
          <span
            v-if="shellContext"
            class="badge mono shrink-0"
            :class="shellContext.environment === 'live' ? 'badge-warn' : 'badge-accent'"
            :title="shellContextTitle"
          >
            {{ shellContext.environment === 'live' ? 'LIVE' : 'DEMO' }}
          </span>

          <button
            v-if="venueNotReady"
            type="button"
            class="badge badge-down shrink-0 cursor-pointer wb-status-link"
            :title="t('admin.shell.configureExchange')"
            @click="router.push({ path: '/admin/account', hash: '#exchange-credentials' })"
          >
            <PauseCircle :size="13" aria-hidden="true" />
            <span>{{ t('admin.shell.accountNotConnected') }}</span>
          </button>

          <span
            v-if="tradingPaused !== null"
            role="status"
            class="badge shrink-0"
            :class="tradingPaused ? 'badge-warn' : (venueNotReady ? '' : 'badge-up')"
            :title="t('admin.shell.engineStatusTip')"
          >
            <PauseCircle v-if="tradingPaused" :size="13" aria-hidden="true" />
            <Activity v-else :size="13" aria-hidden="true" />
            <template v-if="venueNotReady">
              {{ tradingPaused ? t('admin.shell.switchOff') : t('admin.shell.switchOn') }}
            </template>
            <template v-else>
              {{ tradingPaused ? t('admin.shell.enginePaused') : t('admin.shell.engineRunning') }}
            </template>
          </span>
        </div>
        <div id="page-actions" />
      </header>

      <BaseDialog :open="settingsOpen" :title="t('nav.actions.settings')" size="sm" @close="settingsOpen = false">
        <div class="grid gap-3">
          <BeijingClock />
          <button type="button" class="btn btn-ghost" @click="settingsOpen = false; router.push('/admin/system/health')">
            <Activity :size="16" /> {{ t('admin.health.title') }}
          </button>
          <button type="button" class="btn btn-ghost" @click="toggleLocale">
            <Languages :size="16" /> {{ t('admin.shell.switchLanguage') }}
          </button>
          <button type="button" class="btn btn-ghost" @click="toggleTheme">
            <Sun v-if="theme === 'dark'" :size="16" /><Moon v-else :size="16" />
            {{ t('nav.actions.theme') }}
          </button>
          <button v-if="updateAvailable" type="button" class="btn btn-ghost"
            @click="settingsOpen = false; router.push('/admin/system/version')">
            <ArrowUpCircle :size="16" /> {{ t('dash.shell.updateAvailable') }} v{{ latestVersion }}
          </button>
        </div>
      </BaseDialog>

      <div
        ref="stageRef"
        class="wb-body"
        :class="{ 'scroll-area is-scrollable': !isImmersiveAgent }"
        @scroll.passive="syncAdminScroll"
      >
        <main
          id="main-content"
          tabindex="-1"
          class="wb-main outline-none"
          :class="{ 'is-immersive': isImmersiveAgent }"
        >
          <div class="wb-content">
            <router-view />
          </div>
        </main>
      </div>
    </div>

    <!-- ═══ 移动端抽屉 ═══ -->
    <div v-if="drawerOpen" class="wb-drawer-root">
      <div class="wb-scrim" @click="drawerOpen = false" />
      <aside id="admin-mobile-drawer" ref="drawerPanel" tabindex="-1" role="dialog" aria-modal="true" class="wb-drawer" :aria-label="t('admin.shell.brand')">
        <div class="wb-drawer-head">
          <div class="wb-brand-text">
            <span class="wb-brand-name">Astra<span class="text-[var(--ds-color-brand)]">Quant</span></span>
            <EditionSwitcher compact />
          </div>
          <img src="../assets/fay-inspect.svg" class="size-12 rounded-full" alt="" />
          <button
            type="button"
            class="wb-icon-btn"
            :title="t('common.close')"
            :aria-label="t('common.close')"
            @click="drawerOpen = false"
          >
            <X :size="15" />
          </button>
        </div>
        <nav class="wb-nav scroll-area">
          <WorkspaceSearch v-slot="{ show }" admin>
            <button type="button" class="wb-item" :title="t('nav.workspace.search')" @click="drawerOpen = false; show()">
              <Search :size="16" aria-hidden="true" />
              <span>{{ t('nav.workspace.search') }}</span>
            </button>
          </WorkspaceSearch>
          <div v-for="g in adminGroups" :key="g.key" class="wb-group">
            <div class="wb-group-label">{{ t(g.labelKey) }}</div>
            <button
              v-for="item in g.items"
              :key="item.key"
              type="button"
              class="wb-item"
              :class="{ 'is-active': currentKey === item.key }"
              :aria-current="currentKey === item.key ? 'page' : undefined"
              @click="go(item.path)"
            >
              <component :is="item.icon" :size="16" class="wb-item-icon" />
              <span class="wb-item-text">{{ t(item.labelKey) }}</span>
              <span
                v-if="item.key === 'admin-agent' && pendingProposalsCount > 0"
                class="wb-pending-badge mono num"
              >
                {{ pendingProposalsCount }}
              </span>
            </button>
          </div>
          <div class="wb-group mt-auto">
            <button v-for="link in utilityLinks" :key="link.key" type="button" class="wb-item"
              :title="t(link.key)" @click="link.run">
              <component :is="link.icon" :size="16" aria-hidden="true" />
              <span>{{ t(link.key) }}</span>
              <ArrowUpCircle v-if="link.key === 'nav.actions.settings' && updateAvailable" :size="14"
                class="text-[var(--warn)]" :aria-label="t('dash.shell.updateAvailable')" />
            </button>
          </div>
        </nav>
        <div class="wb-rail-foot">
          <button type="button" class="wb-item wb-item-danger" @click="logout">
            <LogOut :size="16" class="wb-item-icon" />
            <span class="wb-item-text">{{ t('nav.actions.logout') }}</span>
          </button>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.wb {
  position: fixed;
  inset: 0;
  display: flex;
  --h-topbar: 48px;
  height: 100svh;
  height: 100dvh;
  width: 100%;
  overflow: hidden;
  background-color: var(--ds-color-bg-page);
  color: var(--ds-color-text-secondary);
}

/* ══ 侧边导航 ══ */
.wb-rail {
  display: none;
  flex-direction: column;
  flex-shrink: 0;
  width: 244px;
  background-color: var(--surface-sidebar);
  border-right: 1px solid var(--ds-color-border-subtle);
  transition: width var(--dur-base) var(--ease-out);
}
.wb-rail.is-collapsed .wb-item {
  justify-content: center;
  padding-inline: 0;
}
.wb-rail.is-collapsed {
  width: 60px;
}
@media (min-width: 768px) {
  .wb-rail {
    display: flex;
  }
}
@media (min-width: 768px) and (max-width: 1023px) {
  .wb-rail:not(.is-collapsed) {
    width: 196px;
  }
}

.wb-brand {
  display: flex;
  gap: var(--ds-space-2);
  position: relative;
  flex-direction: column;
  align-items: flex-start;
  padding: var(--ds-space-3);
  margin: var(--ds-space-2) var(--ds-space-2) 0;
  background: #132647 url('../assets/polar-sky.svg') center / 100% 100% no-repeat;
  border-radius: var(--r-card);
  flex-shrink: 0;
}
.wb-brand .wb-brand-name { color: white; --ds-color-brand: #96d3ff; }
.wb-brand .wb-version { color: #d4e8ff; }
.wb-fay {
  position: absolute;
  bottom: 0;
  right: var(--sp-2);
  width: 36%;
  max-width: 84px;
  pointer-events: none;
}
.wb-rail.is-collapsed .wb-brand {
  align-items: center;
  padding-inline: 0;
  background: none;
}
.wb-logo {
  width: 28px;
  height: 28px;
  border-radius: var(--r-ctl);
  flex-shrink: 0;
}
.wb-brand-text {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  line-height: var(--leading-tight);
  gap: var(--sp-1);
  min-width: 0;
  flex: 1;
}
.wb-brand-name {
  font-size: var(--text-md);
  font-weight: 600;
  letter-spacing: var(--track-title);
  color: var(--ds-color-text-primary);
  white-space: nowrap;
}
.wb-version {
  font-family: var(--ds-font-mono);
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
  line-height: 16px;
}
.wb-nav {
  flex: 1;
  min-height: 0;
  padding: var(--ds-space-4) var(--ds-space-2);
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
  overscroll-behavior: contain;
}
.wb-group {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.wb-group-label {
  padding: 0 var(--ds-space-3) var(--sp-2);
  font-size: var(--text-4xs);
  font-weight: 600;
  letter-spacing: var(--track-label);
  color: var(--ds-color-text-placeholder);
}
.wb-group-sep {
  height: 1px;
  margin: var(--ds-space-2) var(--ds-space-2);
  background-color: var(--ds-color-border-default);
}

.wb-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  width: 100%;
  height: var(--h-lg);
  padding: 0 var(--ds-space-3);
  border: 1px solid transparent;
  border-radius: var(--r-ctl);
  background-color: transparent;
  color: var(--ds-color-text-description);
  font-family: inherit;
  font-size: var(--text-sm);
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  transition: background-color var(--dur-fast) var(--ease-out),
    color var(--dur-fast) var(--ease-out),
    border-color var(--dur-fast) var(--ease-out);
}
.wb-item:hover {
  background-color: var(--ds-color-bg-hover);
  color: var(--ds-color-text-primary);
}
.wb-item.is-active {
  background: var(--ds-color-bg-selected);
  color: var(--ds-color-text-primary);
  font-weight: 600;
}
.wb-item-icon {
  flex-shrink: 0;
  opacity: 0.72;
}
.wb-item.is-active .wb-item-icon {
  opacity: 1;
  color: var(--ds-color-brand);
}
.wb-item-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.wb-pending-badge {
  margin-left: auto;
  min-width: 18px;
  height: 18px;
  padding: 0 var(--sp-2);
  border-radius: var(--r-pill);
  background-color: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-4xs);
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.wb-item-danger:hover {
  background-color: var(--down-bg);
  color: var(--down);
}

.wb-rail-foot {
  max-height: 38%;
  overflow-y: auto;
  flex-shrink: 0;
  padding: var(--ds-space-3) var(--ds-space-2);
  border-top: 1px solid var(--ds-color-border-subtle);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.wb-user-card {
  display: flex;
  align-items: center;
  gap: var(--sp-5);
  padding: var(--ds-space-2) var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-1);
}
.wb-user-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: var(--r-pill);
  border: 1px solid var(--astra-brand-line);
  background-color: var(--astra-brand-bg);
  color: var(--ds-color-brand);
  font-size: var(--text-xs);
  font-weight: 600;
  flex-shrink: 0;
}
.wb-user-meta {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: var(--sp-1);
}
.wb-user-name {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
  line-height: 1.2;
}
.wb-user-role {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
  letter-spacing: 0.04em;
  line-height: 1.1;
}

.wb-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--h-md);
  height: var(--h-md);
  border: 1px solid transparent;
  border-radius: var(--r-ctl);
  background: transparent;
  color: var(--ds-color-text-description);
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color var(--dur-fast), color var(--dur-fast),
    border-color var(--dur-fast);
}
.wb-icon-btn:hover {
  background-color: var(--ds-btn-ghost-hover-bg);
  border-color: var(--ds-btn-ghost-hover-border);
  color: var(--ds-color-text-primary);
}

/* ══ 主工位 ══ */
.wb-stage {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}
.wb-body {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  overscroll-behavior: contain;
}
.wb-body.is-scrollable {
  overflow-y: auto;
}

.wb-topbar {
  position: relative;
  z-index: var(--z-header);
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  min-height: var(--h-topbar);
  flex-wrap: wrap;
  padding: max(var(--ds-space-2), env(safe-area-inset-top)) var(--ds-space-5) var(--ds-space-2);
  flex-shrink: 0;
}
#page-actions:empty { display: none; }
#page-actions {
  min-width: 0;
  max-width: 100%;
  margin-left: auto;
}
.wb-status-group {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
  margin-left: auto;
}
@media (min-width: 768px) {
  .wb-status-group + #page-actions { margin-left: 0; }
}
.wb-topbar h1 {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.wb-topbar h1::before {
  content: '';
  width: 14px;
  height: 16px;
  flex-shrink: 0;
  background: var(--ds-color-spark);
  clip-path: polygon(56% 0, 13% 54%, 45% 54%, 29% 100%, 92% 36%, 59% 36%, 78% 0);
}
.wb-status-link {
  border: 1px solid var(--down-line);
}
.wb-status-link:hover {
  filter: brightness(1.08);
}
@media (max-width: 767px) {
  .wb-topbar {
    flex-wrap: wrap;
    padding-inline: var(--ds-space-3);
  }
  .wb-status-group {
    order: 1;
    flex-basis: 100%;
    gap: var(--ds-space-1);
  }
  .wb-status-link svg { display: none; }
  .wb-burger {
    width: var(--h-lg);
    height: var(--h-lg);
  }
}
.wb-burger {
  display: inline-flex;
}
@media (min-width: 768px) {
  .wb-burger {
    display: none;
  }
}

/* 内容区 */
.wb-main {
  flex: 1 0 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: var(--ds-space-3) var(--ds-space-5) var(--ds-space-6);
}
@media (max-width: 767px) {
  .wb-main { padding: var(--ds-space-3); }
}
.wb-main.is-immersive {
  flex: 1 1 0;
  overflow: hidden;
  padding: 0;
}
.wb-content {
  flex: 1;
  min-height: 0;
  max-width: 1440px;
  min-width: 0;
  width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-5);
}
.wb-main.is-immersive .wb-content {
  max-width: 100%;
  gap: 0;
}

@media (prefers-reduced-motion: no-preference) {
  .wb-content > :deep(*) { animation: astra-fade-in var(--dur-base) var(--ease-out); }
  .wb-scrim { animation: astra-fade-in var(--dur-base) var(--ease-out); }
  .wb-drawer { animation: rail-in var(--dur-slow) var(--ease-out); }
}
@keyframes rail-in {
  from { transform: translateX(-100%); }
  to { transform: translateX(0); }
}

/* ══ 移动端抽屉 ══ */
.wb-drawer-root {
  position: fixed;
  inset: 0;
  z-index: var(--z-drawer);
  display: flex;
}
.wb-scrim {
  position: absolute;
  inset: 0;
  background-color: var(--overlay-scrim);
  backdrop-filter: blur(2px);
}
.wb-drawer {
  position: relative;
  display: flex;
  flex-direction: column;
  width: 268px;
  max-width: 82vw;
  background-color: var(--ds-color-bg-surface-1);
  border-right: 1px solid var(--ds-color-border-default);
}
.wb-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  min-height: var(--h-topbar);
  padding: max(var(--ds-space-2), env(safe-area-inset-top)) var(--ds-space-3) var(--ds-space-2);
  border-bottom: 1px solid var(--line-2);
  background: var(--ds-panel-image), var(--surface-1);
  flex-shrink: 0;
}
.wb-drawer .wb-brand-text { gap: var(--ds-space-2); }
.wb-drawer .wb-icon-btn {
  width: var(--h-lg);
  height: var(--h-lg);
}
.wb-drawer .wb-rail-foot {
  padding-bottom: max(var(--ds-space-3), env(safe-area-inset-bottom));
}
</style>
