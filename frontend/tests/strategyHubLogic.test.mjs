import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

test('StrategyCenterPage wires StrategyPackageImportModal and community hub link', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/StrategyCenterPage.vue'), 'utf8');
  assert.match(src, /StrategyPackageImportModal/);
  assert.match(src, /StrategyHubCatalogDrawer/);
  assert.match(src, /editionState\.strict_promo_mode/);
  assert.match(src, /extractSafeImportUrl/);
  assert.match(src, /route\.query\.import_url/);
  assert.match(src, /hubImportBtn/);
  assert.match(src, /hubCatalogBtn/);
});

test('StrategyWorkbenchTab integrates FactorComposerPanel and StrategyPackageExportModal', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  assert.match(src, /FactorComposerPanel/);
  assert.match(src, /StrategyPackageExportModal/);
  assert.match(src, /hubExportBtn/);
});

test('the retry button reopens the imported candidate only after a successful load', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  assert.match(src, /onMounted\(initializeWorkbench\)/);
  assert.match(src, /@click="initializeWorkbench"/);
  assert.ok(src.includes('workbenchImportMissing') && src.indexOf('workbenchImportMissing') < src.indexOf('state.value = wb'));
  const init = src.split('async function initializeWorkbench()')[1].split('onMounted(')[0];
  assert.match(init, /await perform\(load\);\s+if \(!mounted \|\| !state.value\) return;/);
  assert.match(init, /selected.value = props.importedVersion;\s+diffDrawerOpen.value = true;/);
});

test('strategyHubLogic exports pure rule and JSON parsing helpers', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/strategyHubLogic.ts'), 'utf8');
  assert.match(src, /export function buildRulesFromDraft/);
  assert.match(src, /export function serializeConditionRows/);
  assert.match(src, /export function parsePackageJsonText/);
});

test('zh and en strategy locales stay aligned for hub and factor keys', () => {
  const zh = readFileSync(path.join(SRC, 'locales/zh/admin/strategy.ts'), 'utf8');
  const en = readFileSync(path.join(SRC, 'locales/en/admin/strategy.ts'), 'utf8');
  for (const key of [
    'hubImportBtn',
    'hubExportBtn',
    'hubImportTitle',
    'hubExportTitle',
    'factorPanelTitle',
    'factorSaveBtn',
  ]) {
    assert.ok(zh.includes(`${key}:`), `zh locale missing ${key}`);
    assert.ok(en.includes(`${key}:`), `en locale missing ${key}`);
  }
});

test('favorite action is inside the loaded workbench beside the version review', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  const section = src.split('<section v-if="state"')[1].split('</section>')[0];
  assert.match(section, /toggleFavorite\(chosen.id\)/);
  assert.match(section, /chosen.source_meta.signature_status/);
});
