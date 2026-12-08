/**
 * EditionSwitcher、三端专版互切与 TradeSkill 深度链接契约测试。
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

const readSrc = (rel) => readFileSync(path.join(SRC, rel), 'utf8');

test('EditionSwitcher.vue 满足可访问菜单、焦点接管与安全外链契约', () => {
  const sfc = readSrc('components/dashboard/EditionSwitcher.vue');
  assert.match(sfc, /usePopoverFocus\(/, 'EditionSwitcher 必须接入 usePopoverFocus');
  assert.match(sfc, /aria-haspopup="menu"/, 'EditionSwitcher 触发按钮必须声明 aria-haspopup="menu"');
  assert.match(sfc, /:aria-expanded="open"/, 'EditionSwitcher 触发按钮必须绑定 :aria-expanded="open"');
  assert.match(sfc, /:aria-controls="open \? panelId : undefined"/, 'panelId 未打开时不得输出悬空 aria-controls');
  assert.match(sfc, /role="menu"/, '浮层必须声明 role="menu"');
  assert.match(sfc, /tabindex="-1"/, '浮层必须声明 tabindex="-1" 以便聚焦');
  assert.match(sfc, /e\.key === 'Escape'/, 'EditionSwitcher 必须支持 Escape 关闭');
  assert.match(sfc, /editionState\.strict_promo_mode \? \[\]/, 'strict_promo_mode 时必须清空 sibling_editions');
  assert.match(sfc, /rel="noopener noreferrer"/, '外链必须带 rel="noopener noreferrer"');
  assert.match(sfc, /common\.opensInNewTab/, '外链必须提供读屏新标签页提示');
});

test('edition.ts 暴露 rebates_url 与 sibling_editions 并在 strict_promo_mode 下清空姊妹端', () => {
  const ts = readSrc('config/edition.ts');
  assert.match(ts, /export interface SiblingEditionItem/, 'edition.ts 应导出 SiblingEditionItem 接口');
  assert.match(ts, /rebates_url:\s*string;/, 'EditionState 应包含 rebates_url');
  assert.match(ts, /sibling_editions:\s*SiblingEditionItem\[\];/, 'EditionState 应包含 sibling_editions');
  for (const venue of ['okx', 'gate', 'binance']) {
    assert.ok(
      ts.includes(`https://tradeskill.si/rebates.html?venue=${venue}`),
      `EDITION_DEFAULTS.${venue} 应包含专属返佣计算器深链`,
    );
  }
  assert.match(
    ts,
    /editionState\.sibling_editions\s*=\s*editionState\.strict_promo_mode\s*\?\s*\[\]/,
    'applyEditionPayload 必须在 strict_promo_mode 为真时清空 sibling_editions',
  );
});

test('TopBar 与 AdminLayout 挂载 EditionSwitcher，各入口接线 TradeSkill 教程与返佣计算器', () => {
  const topBar = readSrc('components/dashboard/TopBar.vue');
  const switcher = readSrc('components/dashboard/EditionSwitcher.vue');
  const adminLayout = readSrc('layouts/AdminLayout.vue');
  const firstRun = readSrc('components/dashboard/FirstRunGuide.vue');
  const aboutModal = readSrc('components/dashboard/AboutModal.vue');
  const rebateModal = readSrc('components/dashboard/RebateModal.vue');
  const docsView = readSrc('views/docs/DocsView.vue');

  assert.match(topBar, /<EditionSwitcher\b/, 'TopBar 必须渲染 EditionSwitcher');
  assert.match(adminLayout, /<EditionSwitcher\b/, 'AdminLayout 必须渲染 EditionSwitcher');
  assert.match(switcher, /editionState\.tradeskill_url/, 'EditionSwitcher 应接线 tradeskill_url');
  assert.match(switcher, /editionState\.docs_guide_url/, 'EditionSwitcher 应接线 docs_guide_url');
  assert.match(adminLayout, /editionState\.docs_guide_url/, 'AdminLayout 侧栏应接线 docs_guide_url');
  assert.match(firstRun, /editionState\.docs_guide_url/, 'FirstRunGuide 应接线 docs_guide_url');
  assert.match(aboutModal, /editionState\.docs_guide_url/, 'AboutModal 应接线 docs_guide_url');
  assert.match(aboutModal, /sibling_editions/, 'AboutModal 应渲染 sibling_editions');
  assert.match(rebateModal, /editionState\.rebates_url/, 'RebateModal 底部 CTA 应优先使用 rebates_url');
  assert.match(docsView, /editionState\.docs_guide_url/, 'DocsView 应接线 docs_guide_url');
});
