import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

test('StrategyCenterPage wires StrategyPackageImportModal, StrategyFactorsTab, and StrategyPlazaTab', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/StrategyCenterPage.vue'), 'utf8');
  assert.match(src, /StrategyPackageImportModal/);
  assert.match(src, /StrategyHubCatalogDrawer/);
  assert.match(src, /StrategyFactorsTab/);
  assert.match(src, /StrategyPlazaTab/);
  assert.match(src, /editionState\.strict_promo_mode/);
  assert.match(src, /extractSafeImportUrl/);
  assert.match(src, /route\.query\.import_url/);
  assert.match(src, /hubImportBtn/);
  assert.match(src, /hubCatalogBtn/);
});

test('StrategyFactorsTab and StrategyWorkbenchTab integrate FactorComposerPanel and StrategyPackageExportModal', () => {
  const factorsSrc = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyFactorsTab.vue'), 'utf8');
  const wbSrc = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  assert.match(factorsSrc, /FactorComposerPanel/);
  assert.match(factorsSrc, /StrategyPackageExportModal/);
  assert.match(wbSrc, /StrategyPackageExportModal/);
  assert.match(wbSrc, /hubExportBtn/);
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

test('community links preflight on first mount and replacement without importing', async () => {
  const { nextTick, reactive, watch } = await import('vue');
  const { runInNewContext } = await import('node:vm');
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyPackageImportModal.vue'), 'utf8');
  const setup = src.slice(src.indexOf('let inspectionId'), src.indexOf('const canImport'));
  const props = reactive({ open: true, initialUrl: 'https://example.org/one' });
  const remoteUrl = {};
  const inspected = [];
  const stop = runInNewContext(setup, {
    watch, props, remoteUrl, inspectFromUrl: () => inspected.push(remoteUrl.value),
    inspecting: {}, rawText: {}, origin: {}, parseError: {}, report: {}, nameOverride: {},
    applyAdvisoryRisk: {}, localizeSymbols: {}, importEmbeddedPrompt: {}, importEmbeddedCouncil: {},
  });
  props.initialUrl = 'https://example.org/two';
  await nextTick();
  props.open = false;
  props.initialUrl = 'https://example.org/closed';
  await nextTick();
  stop();
  assert.deepEqual(inspected, ['https://example.org/one', 'https://example.org/two']);
});

test('changing a suite clears opt-in risk and council choices before the next inspection', async () => {
  const { ref, watch } = await import('vue');
  const { runInNewContext } = await import('node:vm');
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyPackageImportModal.vue'), 'utf8');
  const rawText = ref('first');
  const applyAdvisoryRisk = ref(true);
  const importEmbeddedCouncil = ref(true);
  const stop = runInNewContext(src.slice(src.indexOf('watch(rawText'), src.indexOf('let inspectionId')), {
    watch, rawText, applyAdvisoryRisk, importEmbeddedCouncil,
  });
  rawText.value = 'second';
  assert.equal(applyAdvisoryRisk.value, false);
  assert.equal(importEmbeddedCouncil.value, false);
  stop();
});

test('changing an import option keeps the form mounted and requires successful reinspection', async () => {
  const { computed, ref } = await import('vue');
  const { runInNewContext } = await import('node:vm');
  const { stripTypeScriptTypes } = await import('node:module');
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyPackageImportModal.vue'), 'utf8');
  const guard = src.slice(src.indexOf('const canImport'), src.indexOf('watch(() => report.value'));
  const inspect = src.slice(src.indexOf('async function inspect()'), src.indexOf('function warningText'));
  const report = ref({ ok: true });
  const initial = report.value;
  const { promise, reject } = Promise.withResolvers();
  const form = runInNewContext(stripTypeScriptTypes(
    'let inspectionId = 0; ' + guard + inspect + '; ({ inspect, canImport })',
  ), {
    computed, report, inspecting: ref(false), importing: ref(false), props: { isSuperadmin: true },
    parseError: ref(''), rawText: ref('{}'), parsePackageJsonText: () => ({ ok: true, data: {} }),
    api: () => promise, currentOptions: () => ({}),
  });
  assert.equal(form.canImport.value, true);
  const pending = form.inspect();
  assert.equal(report.value, initial);
  assert.equal(form.canImport.value, false);
  reject(new Error('offline'));
  await pending;
  assert.equal(form.canImport.value, false);
  assert.ok(src.indexOf('class="hub-options"') < src.indexOf('class="hub-risk-box"'));
  assert.match(src, /<details :open="!report" class="hub-source">/);
});
