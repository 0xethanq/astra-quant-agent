/**
 * Strategy & Schedule Control Center (`/admin/strategy`) 契约测试。
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

function walkVue(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const p = path.join(dir, name);
    if (statSync(p).isDirectory()) walkVue(p, out);
    else if (name.endsWith('.vue')) out.push(p);
  }
  return out;
}

const STRATEGY_FILES = [
  'views/admin/StrategyCenterPage.vue',
  'views/admin/strategy/StrategyRunTab.vue',
  'views/admin/strategy/SwitchPrimaryModal.vue',
  'views/admin/strategy/StrategyFactorsTab.vue',
  'views/admin/strategy/StrategyPlazaTab.vue',
  'views/admin/strategy/StrategyRiskTab.vue',
  'views/admin/strategy/StrategyCouncilTab.vue',
  'views/admin/strategy/StrategyPromptTab.vue',
  'views/admin/strategy/StrategyEvolutionTab.vue',
  'views/admin/strategy/StrategyScheduleTab.vue',
];

function stripComments(text) {
  return text
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/(?<!:)\/\/[^\n]*/g, '');
}

test('router 与 nav 已注册 /admin/strategy 及 4 个任务视图与历史兼容路径', () => {
  const router = readFileSync(path.join(SRC, 'router', 'admin.ts'), 'utf8');
  const nav = readFileSync(path.join(SRC, 'config', 'nav.ts'), 'utf8');
  assert.match(router, /path:\s*['"]strategy['"]/);
  assert.match(router, /name:\s*['"]admin-strategy['"]/);
  for (const tab of ['suites', 'research', 'publish', 'settings', 'factors', 'plaza', 'risk', 'council', 'prompt', 'evolution', 'schedule']) {
    assert.match(router, new RegExp(`path:\\s*['"]strategy/${tab}['"]`), `router/admin.ts 缺少 /admin/strategy/${tab}`);
  }
  assert.match(nav, /path:\s*['"]\/admin\/strategy['"]/);

  const page = readFileSync(path.join(SRC, 'views/admin/StrategyCenterPage.vue'), 'utf8');
  for (const tab of ['overview', 'suites', 'research', 'settings', 'factors', 'risk', 'council', 'prompt', 'evolution', 'schedule']) {
    assert.ok(page.includes(`'${tab}'`), `StrategyCenterPage 缺少 ${tab} tab 定义`);
  }
  assert.match(page, /StrategyRunTab/, 'StrategyCenterPage 必须渲染 StrategyRunTab');
  assert.match(page, /publish:\s*\{\s*view:\s*'overview'/, 'StrategyCenterPage 必须保留 /publish 兼容映射');

  const runTab = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyRunTab.vue'), 'utf8');
  assert.match(runTab, /\/shadow\/portfolio\/toggle/, 'StrategyRunTab 缺少影子总开关调用');
  assert.match(runTab, /\/shadow\/portfolio/, 'StrategyRunTab 缺少多选影子组合同步');
  assert.match(runTab, /SwitchPrimaryModal/, 'StrategyRunTab 缺少主跑切换弹窗');
  assert.match(runTab, /\/starters\/install/, 'StrategyRunTab 缺少内置套件一键导入');
});

test('两个预设导入入口都绑定当前账户，多选保存绑定读取时的修订号', () => {
  for (const component of ['StrategyPlazaTab', 'StrategyRunTab']) {
    const src = readFileSync(path.join(SRC, 'views/admin/strategy', component + '.vue'), 'utf8');
    const body = src.split('/strategy-hub/starters/install')[1].split('}),')[0];
    assert.match(body, /account_scope:\s*(props\.state\?\.strategy_workbench|wb\.value)\?\.account_scope/);
    assert.match(body, /enable_shadow: enableShadow/);
    assert.match(body, /apply_advisory_risk: false/);
    if (component === 'StrategyPlazaTab') {
      assert.match(src, /inventory\.value = await api<WorkbenchPayload>/);
      assert.match(src, /defineExpose\(\{ loadInventory \}\)/);
      assert.match(src, /package_ids: \[pid\]/);
      assert.doesNotMatch(src, /strategy_workbench\?\.versions/);
    }
    if (component === 'StrategyRunTab') {
      assert.match(src, /selected_version_ids: nextIds,\s*expected_revision: portfolio\.value\?\.revision \?\? 0/);
    }
  }
});

test('StrategyCenterPage 与子标签均通过 useApi 访问后端且无硬编码中文', () => {
  const cjk = /[\u4e00-\u9fff]/;
  for (const rel of STRATEGY_FILES) {
    const raw = readFileSync(path.join(SRC, rel), 'utf8');
    assert.ok(raw.includes('useApi('), `${rel} 必须使用 useApi()`);
    const cleaned = stripComments(raw);
    assert.equal(cjk.test(cleaned), false, `${rel} 存在硬编码中文，请收口到 locales`);
  }
});

test('StrategyRiskTab 对 HIGH RISK 确认口令门控并绑定 .is-bad 与 :aria-invalid', () => {
  const risk = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyRiskTab.vue'), 'utf8');
  assert.ok(risk.includes('HIGH RISK'), 'StrategyRiskTab 必须校验 HIGH RISK 短语');
  assert.ok(risk.includes('is-bad'), 'StrategyRiskTab 确认框必须绑定 .is-bad 状态');
  assert.ok(risk.includes(':aria-invalid'), 'StrategyRiskTab 确认框必须绑定 :aria-invalid');
});

test('BaseTabs 无默认插槽，全站 .vue 不得出现 </BaseTabs> 包裹 tabpanel', () => {
  const offenders = [];
  for (const file of walkVue(SRC)) {
    const raw = stripComments(readFileSync(file, 'utf8'));
    if (raw.includes('</BaseTabs>')) {
      offenders.push(path.relative(SRC, file).replace(/\\/g, '/'));
    }
  }
  assert.deepEqual(offenders, [], `BaseTabs 不支持默认 slot，请改用自闭合标签并将 tabpanel 移到外部: ${offenders.join(', ')}`);
});

test('委员会整体和单席保存携带版本，演练保留结构化终审与上下文', () => {
  const council = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyCouncilTab.vue'), 'utf8');
  assert.equal(council.match(/expected_revision: revision.value/g)?.length, 2);
  assert.match(council, /councilState.active_strategy_enabled/);
  assert.match(council, /JSON.stringify\(value, null, 2\)/);
  assert.match(council, /res.market_context/);
  assert.doesNotMatch(council, /String\(res\??\.brain_output/);
  const drawer = readFileSync(path.join(SRC, 'components/dashboard/RadarDrawer.vue'), 'utf8');
  assert.match(drawer, /arbitrator \?\? transcript.value\?\.cio/);
  assert.doesNotMatch(drawer, /v3VetoReviews/);
  for (const mode of ['debate', 'cross_examination', 'standard']) assert.ok(drawer.includes(mode));
});

test('分享链接按版本定位，同一事件的后续澄清仍可查看', () => {
  const news = readFileSync(path.join(SRC, 'views/dashboard/NewsView.vue'), 'utf8');
  assert.match(news, /revision: String\(ev.revision\)/);
  assert.match(news, /params.set\('event_id', sharedId.value\)/);
  assert.match(news, /params.set\('revision', sharedRevision.value\)/);
  assert.match(news, /row.evidence_ref !== shared.evidence_ref/);
  assert.match(news, /expandedEventIds\[ev.evidence_ref\]/);
  assert.match(news, /latestForShared/);
  assert.match(news, /v-if="c.measured"/);
});
