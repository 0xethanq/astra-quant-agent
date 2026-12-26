/** 模态焦点管理（Escape 关层、Tab 焦点环绕、滚动锁定与焦点归还；模块级 stack 处理嵌套层） */
import { nextTick, type Ref } from 'vue';

/** 可聚焦元素判据（三处统一）：可见性用 `offsetParent` 过滤隐藏项。 */
const FOCUSABLE_SELECTOR =
  'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';

/** 过滤可见且真正可 Tab 聚焦的元素（排除 tabindex="-1" 的漫游节点） */
export function tabbableOf<T extends { tabIndex: number; offsetParent: unknown }>(els: T[]): T[] {
  return els.filter((el) => el.offsetParent !== null && el.tabIndex >= 0);
}

/** 模块级栈：嵌套模态只有最上层响应 Escape。 */
const stack: symbol[] = [];

/** 滚动锁引用计数：嵌套模态存在时避免内层关闭提前解锁底层滚动 */
let scrollLockDepth = 0;
let originalBodyOverflow: string | null = null;

export function lockBodyScroll() {
  if (typeof document === 'undefined') return;
  if (scrollLockDepth === 0) {
    originalBodyOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
  }
  scrollLockDepth += 1;
}

export function unlockBodyScroll() {
  if (typeof document === 'undefined') return;
  scrollLockDepth = Math.max(0, scrollLockDepth - 1);
  if (scrollLockDepth === 0) {
    document.body.style.overflow = originalBodyOverflow ?? '';
    originalBodyOverflow = null;
  }
}

/** 供测试读取当前锁定深度 */
export function getScrollLockDepth() {
  return scrollLockDepth;
}

export function useModalFocus(
  panel: Ref<HTMLElement | null>,
  onClose: () => void,
  options: {
    lockScroll?: boolean;
    /** 打开时的初始焦点元素，默认回落至面板容器 */
    initialFocus?: () => HTMLElement | null | undefined;
  } = {},
) {
  const lockScroll = options.lockScroll !== false;
  const initialFocus = options.initialFocus;
  let lastFocused: Element | null = null;
  let token: symbol | null = null;

  function focusables(): HTMLElement[] {
    if (!panel.value) return [];
    return tabbableOf(Array.from(panel.value.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)));
  }

  function onKeydown(e: KeyboardEvent) {
    if (stack[stack.length - 1] !== token) return;
    if (e.key === 'Escape') {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key !== 'Tab') return;
    const els = focusables();
    if (!els.length) return;
    // 焦点已不在面板里（例如刚点了面板内的纯文本）→ 拉回来，别漏到背景页
    if (!panel.value || !panel.value.contains(document.activeElement)) {
      e.preventDefault();
      (els[0] || panel.value)?.focus?.();
      return;
    }
    // 焦点停在面板容器上（打开时的默认落点）：正向 Tab 交给浏览器进第一个可聚焦项，
    // 反向 Tab 必须拦住，否则会退到遮罩后面的背景页
    if (document.activeElement === panel.value) {
      if (e.shiftKey) {
        e.preventDefault();
        els[els.length - 1].focus();
      }
      return;
    }
    const first = els[0];
    const last = els[els.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  function attach() {
    token = Symbol('modal');
    stack.push(token);
    document.addEventListener('keydown', onKeydown, true);
  }

  function detach() {
    document.removeEventListener('keydown', onKeydown, true);
    if (token) {
      const i = stack.indexOf(token);
      if (i >= 0) stack.splice(i, 1);
      token = null;
    }
  }

  let isScrollLocked = false;

  function applyScrollLock() {
    if (lockScroll && !isScrollLocked) {
      lockBodyScroll();
      isScrollLocked = true;
    }
  }

  function removeScrollLock() {
    if (isScrollLocked) {
      unlockBodyScroll();
      isScrollLocked = false;
    }
  }

  /**
   * 跟随 `open` 状态调用：打开时记住原焦点、锁滚动、挂监听并把焦点落到 **`initialFocus()`
   * 指定的元素，未指定则落到面板容器**（`tabindex="-1"` + `outline-none`）；
   * 关闭时解锁、摘监听、把焦点还给触发元素。
   */
  async function sync(open: boolean) {
    if (open) {
      lastFocused = document.activeElement;
      applyScrollLock();
      attach();
      await nextTick();
      if (!token || stack[stack.length - 1] !== token) return;
      (initialFocus?.() || panel.value)?.focus?.();
      return;
    }
    removeScrollLock();
    detach();
    (lastFocused as HTMLElement | null)?.focus?.();
  }

  /** 组件卸载兜底：解开滚动锁与监听（避免留下"页面永远滚不动"）。 */
  function release() {
    removeScrollLock();
    detach();
  }

  return { sync, release };
}
