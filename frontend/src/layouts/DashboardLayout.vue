<script setup lang="ts">
import PublicIntro from '../components/dashboard/PublicIntro.vue';
import PublicFooter from '../components/dashboard/PublicFooter.vue';
/**
 * DashboardLayout.vue · AstraQuant 量化交易工作台骨架布局
 * 桌面端使用顶部一体化导航栏；移动端以顶部精简控制条 + 底部 Tab 栏承载主导航，消除双菜单冗余。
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

const activeTab = computed(() => (route.meta?.tab as string) || 'trading');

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
    <div class="flex-1 flex flex-col min-w-0 w-full">
      <!-- 顶栏一体化导航条 -->
      <TopBar />
      <PublicIntro />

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
      <PublicFooter />

      <!-- 移动端底部导航栏 -->
      <MobileTabBar class="md:hidden" />
    </div>

    <!-- 全局浮层组件 -->
    <TrajectoryPanel :open="trajectoryOpen" @close="trajectoryOpen = false" />
    <AboutModal />
    <RebateModal />
  </div>
</template>
