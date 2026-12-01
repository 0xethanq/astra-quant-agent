/**
 * 零键盘依赖与精简顶栏守卫闸（按 2026-12-01 用户反馈更新）：
 *
 * 1. 全站不再在按钮/搜索框/关闭图标上渲染 `<kbd>` 快捷键徽标或 `(⌘J)` / `(Esc)` 文案提示；
 * 2. `DashboardLayout.vue` 与 `FactorMatrix.vue` 不再注册全局键盘快捷键监听；
 * 3. `TopBar.vue` 与 `SettingsPopover.vue` 工具图标尺寸统一（`h-3.5 w-3.5`）。
 *
 * 运行：`node --test tests/*.test.mjs`
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

test('FactorMatrix 与 DashboardLayout 不再绑定全局快捷键或显示 kbd 徽标', () => {
  const fm = readFileSync(path.join(SRC, 'components/dashboard/FactorMatrix.vue'), 'utf8');
  assert.equal(/<kbd\b/.test(fm), false, 'FactorMatrix 不应渲染 <kbd> 快捷键徽标');
  assert.equal(/useHotkeys\s*\(/.test(fm), false, 'FactorMatrix 不应注册键盘快捷键');

  const layout = readFileSync(path.join(SRC, 'layouts/DashboardLayout.vue'), 'utf8');
  assert.equal(/useHotkeys\s*\(/.test(layout), false, 'DashboardLayout 不应注册全局快捷键');
});

test('TopBar、TrajectoryPanel 与弹层关闭按钮不展示 ⌘J 或 (Esc) 键盘提示', () => {
  const topBar = readFileSync(path.join(SRC, 'components/dashboard/TopBar.vue'), 'utf8');
  assert.equal(/<kbd\b/.test(topBar), false, 'TopBar 不应渲染 <kbd> 快捷键徽标');
  assert.equal(/⌘J/.test(topBar), false, 'TopBar 不应出现 ⌘J 文案提示');

  const panel = readFileSync(path.join(SRC, 'components/dashboard/TrajectoryPanel.vue'), 'utf8');
  assert.equal(/<kbd\b/.test(panel), false, 'TrajectoryPanel 不应渲染 <kbd> 快捷键徽标');
  assert.equal(/\(Esc\)/.test(panel), false, 'TrajectoryPanel 关闭按钮不应带 (Esc) 文案');

  for (const file of ['components/base/BaseDialog.vue', 'components/base/BaseDrawer.vue', 'views/docs/DocsView.vue']) {
    const text = readFileSync(path.join(SRC, file), 'utf8');
    assert.equal(/\(Esc\)/.test(text), false, `${file} 关闭按钮不应带 (Esc) 键盘提示`);
  }
});

test('TopBar 与 SettingsPopover 工具图标尺寸一致', () => {
  const settings = readFileSync(path.join(SRC, 'components/dashboard/SettingsPopover.vue'), 'utf8');
  assert.match(settings, /<SlidersHorizontal[^>]*h-3\.5 w-3\.5/, 'SettingsPopover 图标应与 GitHub 统一为 h-3.5 w-3.5');
});
