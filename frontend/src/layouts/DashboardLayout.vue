<script setup lang="ts">
import PublicIntro from '../components/dashboard/PublicIntro.vue';
/**
 * DashboardLayout.vue · AstraQuant 量化交易工作台骨架布局
 * 桌面端使用可收起的侧栏，移动端使用底部标签栏。
 */
import { computed, defineAsyncComponent, onMounted, onUnmounted, watch } from 'vue';
import { useRoute } from 'vue-router';
import { useRouteFocus } from '../composables/useRouteFocus';
import { useDashboardStore } from '../stores/dashboard';
import { useUi } from '../composables/useUi';
import FirstRunGuide from '../components/dashboard/FirstRunGuide.vue';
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
const store = useDashboardStore();
const { trajectoryOpen } = useUi();

const activeTab = computed(() => (route.meta?.tab as string) || 'home');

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
        <PublicIntro />

        <main
          id="main-content"
          tabindex="-1"
          class="flex-1 min-w-0 overflow-x-clip outline-none"
        >
          <div class="mx-auto w-full desk-content max-w-[1600px] px-4 sm:px-6 2xl:px-8 pt-3 sm:pt-5 md:pb-14">
            <!-- 陌生人的第一公里：只在读不到账户数据时出现，就绪即消失 -->
            <FirstRunGuide />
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

    <!-- 全局浮层组件 -->
    <TrajectoryPanel :open="trajectoryOpen" @close="trajectoryOpen = false" />
    <AboutModal />
    <RebateModal />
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
  margin-bottom: var(--ds-space-5);
  row-gap: var(--ds-space-3);
}
@media (max-width: 767px) {
  .desk-content { padding-bottom: calc(var(--ds-space-8) + var(--ds-space-4) + env(safe-area-inset-bottom)); }
  .desk-content :deep(.desk-heading) { margin-bottom: var(--ds-space-4); }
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
