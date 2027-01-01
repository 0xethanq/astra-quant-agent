<script setup lang="ts">
import PublicIntro from '../components/dashboard/PublicIntro.vue';
/**
 * DashboardLayout.vue · AstraQuant 量化交易工作台骨架布局
 * 桌面端使用可收起的侧栏，移动端使用底部标签栏。
 */
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { useRouteFocus } from '../composables/useRouteFocus';
import { useDashboardStore } from '../stores/dashboard';
import { useI18n } from '../composables/useI18n';
import { useTimezone } from '../composables/useTimezone';
import { fmtDateTime } from '../utils/format';
import { useUi } from '../composables/useUi';
import TopBar from '../components/dashboard/TopBar.vue';
import MobileTabBar from '../components/dashboard/MobileTabBar.vue';
import SkipLink from '../components/base/SkipLink.vue';

// 性能优化：所有工作台标签与全局浮层按需异步分包，避免非 K 线路由下载图表引擎及隐藏弹窗触发冗余请求
const MatrixView = defineAsyncComponent(() => import('../views/dashboard/MatrixView.vue'));
const RadarView = defineAsyncComponent(() => import('../views/dashboard/RadarView.vue'));
const NewsView = defineAsyncComponent(() => import('../views/dashboard/NewsView.vue'));
const EvolutionView = defineAsyncComponent(() => import('../views/dashboard/EvolutionView.vue'));
const LedgerView = defineAsyncComponent(() => import('../views/dashboard/LedgerView.vue'));
const FirstRunGuide = defineAsyncComponent(() => import('../components/dashboard/FirstRunGuide.vue'));
const TrajectoryPanel = defineAsyncComponent(() => import('../components/dashboard/TrajectoryPanel.vue'));
const AboutModal = defineAsyncComponent(() => import('../components/dashboard/AboutModal.vue'));
const RebateModal = defineAsyncComponent(() => import('../components/dashboard/RebateModal.vue'));

const route = useRoute();
useRouteFocus();
const store = useDashboardStore();
const { t } = useI18n();
const { activeTz } = useTimezone();
const { trajectoryOpen, aboutOpen, rebateOpen } = useUi();

const activeTab = computed(() => (route.meta?.tab as string) || 'home');
const notice = computed(() => store.isConnected ? store.notice : null);

// 浮层首次打开后再挂载并锁存，既消除首屏多余挂载与请求，又完整保留关闭过渡动画
const trajectoryMounted = ref(false);
const aboutMounted = ref(false);
const rebateMounted = ref(false);
watch(trajectoryOpen, (open) => { if (open) trajectoryMounted.value = true; }, { immediate: true });
watch(aboutOpen, (open) => { if (open) aboutMounted.value = true; }, { immediate: true });
watch(rebateOpen, (open) => { if (open) rebateMounted.value = true; }, { immediate: true });

watch(activeTab, (v) => {
  store.activeTab = v as any;
}, { immediate: true });

onMounted(() => {
  store.startPolling(3000);
});
onUnmounted(() => {
  store.stopPolling();
});
</script>

<template>
  <div
    class="flex flex-col min-h-screen w-full text-xs"
    style="color: var(--ink-1)"
  >
    <SkipLink />

    <!-- 一体化全宽工作区 -->
    <div class="desk-shell flex-1 min-w-0 w-full">
      <!-- 顶栏一体化导航条 -->
      <TopBar />
      <div class="min-w-0">
        <PublicIntro v-if="notice !== 'setup'" />

        <main
          id="main-content"
          tabindex="-1"
          class="flex-1 min-w-0 overflow-x-clip outline-none"
        >
          <div class="mx-auto w-full desk-content max-w-[1600px] px-4 sm:px-6 2xl:px-8 pt-3 sm:pt-5 md:pb-14">
            <FirstRunGuide v-if="notice === 'setup' && activeTab === 'home'" />
            <div
              v-else-if="notice === 'setup' && activeTab !== 'news'"
              role="status"
              class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
              style="border-color: var(--warn-line); background-color: var(--warn-bg); color: var(--warn)"
            >
              <span>{{ t('dash.firstRun.compactLead') }}</span>
              <RouterLink to="/admin/account#exchange-credentials" class="btn btn-ghost btn-sm">
                {{ t('dash.firstRun.ctaAccount') }}
              </RouterLink>
            </div>
            <div v-else-if="notice && notice !== 'setup'" role="status" class="mb-4 flex flex-wrap items-center gap-2 rounded-lg bg-[var(--warn-bg)] p-3 text-[var(--warn)]">
              <span v-if="notice === 'credentials'">{{ t('nav.workspace.credentialsUnavailable') }}</span>
              <span v-else-if="notice === 'offline'">{{ t('nav.workspace.accountOffline') }}</span>
              <span v-else>{{ t('nav.workspace.stale') }}</span>
              <span v-if="store.lastSuccessAt">
                {{ t('nav.workspace.lastSuccess', undefined, { time: fmtDateTime(store.lastSuccessAt, activeTz) }) }}
              </span>
              <RouterLink v-if="notice === 'credentials'" to="/admin/account#exchange-credentials" class="btn btn-quiet btn-sm">
                {{ t('nav.workspace.checkAccount') }}
              </RouterLink>
              <button type="button" class="btn btn-quiet btn-sm" :disabled="store.loading" @click="store.fetchDashboard()">
                {{ t('dash.firstRun.ctaRefresh') }}
              </button>
            </div>
            <KeepAlive :max="5">
              <MatrixView v-if="activeTab === 'home'" key="home" />
              <RadarView v-else-if="activeTab === 'decisions'" key="decisions" />
              <NewsView v-else-if="activeTab === 'news'" key="news" />
              <EvolutionView v-else-if="activeTab === 'review'" key="review" />
              <LedgerView v-else-if="activeTab === 'ledger'" key="ledger" />
            </KeepAlive>
          </div>
        </main>
      </div>

      <!-- 移动端底部导航栏 -->
      <MobileTabBar class="md:hidden" />
    </div>

    <!-- 全局浮层组件（首次打开后按需挂载） -->
    <TrajectoryPanel v-if="trajectoryMounted" :open="trajectoryOpen" @close="trajectoryOpen = false" />
    <AboutModal v-if="aboutMounted" />
    <RebateModal v-if="rebateMounted" />
  </div>
</template>

<style scoped>
.desk-content :deep(.desk-page) {
  min-width: 0;
}
@media (prefers-reduced-motion: no-preference) {
  .desk-content :deep(.desk-page) { animation: astra-fade-in var(--dur-base) var(--ease-out); }
}
.desk-content :deep(.desk-heading) {
  margin-block: var(--ds-space-3) var(--ds-space-4);
  row-gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.desk-content :deep(.desk-summary) {
  background: var(--ds-panel-image), var(--surface-1);
  border: 1px solid var(--line-1);
  border-radius: var(--r-card);
  padding: var(--ds-space-4);
}
.desk-content :deep(.desk-summary .stat-label) {
  justify-content: flex-start;
}
.desk-content :deep(.desk-summary .stat-label > span) {
  color: var(--ink-2);
}
@media (max-width: 767px) {
  .desk-content { padding-bottom: calc(var(--ds-space-8) + var(--ds-space-4) + env(safe-area-inset-bottom)); }
}

@media (min-width: 768px) {
  .desk-shell {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    grid-template-rows: auto 1fr;
    align-items: start;
  }
}
</style>
