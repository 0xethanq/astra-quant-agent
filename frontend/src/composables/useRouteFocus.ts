/**
 * 路由切换后将焦点交至主内容区（仅监听 fullPath 变化且不带 immediate，避免首屏加载抢走 SkipLink 焦点）。
 */
import { nextTick, watch } from 'vue';
import { useRoute } from 'vue-router';

export function useRouteFocus(containerId = 'main-content') {
  const route = useRoute();
  watch(
    () => route.fullPath,
    () => {
      nextTick(() => {
        const el = document.getElementById(containerId);
        // 不 preventScroll：切页本来就该回到内容顶部（路由 scrollBehavior 也是 top:0）
        el?.focus();
      });
    },
  );
}
