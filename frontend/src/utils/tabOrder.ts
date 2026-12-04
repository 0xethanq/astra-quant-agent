/**
 * 清除容器及其后代中的正数 tabIndex（防止第三方库设置的 tabIndex="1" 抢在 SkipLink 之前聚焦）。
 */

interface TabIndexHost {
  tabIndex: number;
  querySelectorAll: (selector: string) => ArrayLike<{ tabIndex: number }>;
}

/**
 * 把根元素及其后代里的**正数** `tabIndex` 改成 `-1`（从 Tab 顺序里摘掉）。
 * @returns 实际改动的元素个数（便于调用方/测试断言"确实动过手"）。
 */
export function demotePositiveTabIndex(root: TabIndexHost | null | undefined): number {
  if (!root) return 0;
  let changed = 0;
  if (root.tabIndex > 0) {
    root.tabIndex = -1;
    changed += 1;
  }
  const nodes = root.querySelectorAll('[tabindex]');
  for (let i = 0; i < nodes.length; i += 1) {
    const el = nodes[i];
    if (el.tabIndex > 0) {
      el.tabIndex = -1;
      changed += 1;
    }
  }
  return changed;
}
