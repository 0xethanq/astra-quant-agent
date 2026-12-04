/**
 * 非模态气泡的焦点交接（打开时把焦点交给面板，关闭且焦点仍在面板内时交还触发器；面板需 tabindex="-1"）。
 */
import { nextTick, watch, type Ref } from 'vue';

export function usePopoverFocus(
  panel: Ref<HTMLElement | null>,
  trigger: Ref<HTMLElement | null>,
  isOpen: Ref<boolean>,
) {
  /** 焦点是否在面板里 —— 关闭时用它决定"该不该还"。 */
  function focusInside(): boolean {
    const p = panel.value;
    const a = document.activeElement;
    return !!p && !!a && p.contains(a);
  }

  watch(isOpen, async (open, wasOpen) => {
    if (open && !wasOpen) {
      await nextTick();
      panel.value?.focus?.();
    } else if (!open && wasOpen) {
      if (focusInside()) trigger.value?.focus?.();
    }
  });

  /** 组件卸载时兜底：面板没了，把焦点还给触发器（否则焦点掉到 body，Tab 从头开始）。 */
  function release() {
    if (focusInside()) trigger.value?.focus?.();
  }

  return { release };
}
