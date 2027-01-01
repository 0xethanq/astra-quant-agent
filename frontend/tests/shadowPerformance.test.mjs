import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import { parse, compileScript } from '@vue/compiler-sfc';
import { createSSRApp } from 'vue';
import { renderToString } from 'vue/server-renderer';

registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith('.') && context.parentURL) {
      const ts = new URL(specifier + '.ts', context.parentURL);
      if (existsSync(ts)) return { url: ts.href, shortCircuit: true };
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (!url.endsWith('/ShadowPerformance.vue')) return next(url, context);
    const { descriptor } = parse(readFileSync(new URL(url), 'utf8'), { filename: 'ShadowPerformance.vue' });
    const { content } = compileScript(descriptor, { id: 'performance', inlineTemplate: true });
    return { format: 'module', shortCircuit: true, source: stripTypeScriptTypes(content) };
  },
});
const { default: Chart } = await import('../src/views/admin/strategy/ShadowPerformance.vue');
const { ensureLocaleNamespaces, useI18n } = await import('../src/composables/useI18n.ts');
await ensureLocaleNamespaces(['admin']);

test('shadow comparison renders matched curves, yesterday’s primary and empty states in both locales', async () => {
  const start = 1704124800000;
  const end = start + 3600000;
  const row = value => ({ curve: [[start, 0], [end, value]], return_pct: value, drawdown_pct: 1,
    divergences: 3, calls: 2, cost_usd: '0.08' });
  const report = { window: '7d', start_ms: start, end_ms: end, ranking: ['b'], rows: { primary: row(-1), b: { ...row(2), alpha_pct: 3, rank: 1 } } };
  const daily = { ...report, primary_id: 'a', day: '2024-01-01' };
  const names = { primary: 'Current', a: 'Previous', b: 'Candidate' };
  const render = input => renderToString(createSSRApp(Chart, { report: input, daily, names, busy: false, canPromote: true }));
  for (const locale of ['zh-CN', 'en-US']) {
    await useI18n().setLocale(locale);
    const html = await render(report);
    assert.equal(html.match(/<polyline/g)?.length, 2);
    assert.match(html, locale === 'zh-CN' ? /7 天/ : /7 days/);
    assert.match(html, /Previous/);
    assert.match(html, /#1 · Candidate/);
    assert.match(html, /\+3\.00 pp/);
    assert.match(html, /stroke-dasharray="8 8"/);
    assert.match(html, locale === 'zh-CN' ? /实际覆盖 1 小时 0 分钟/ : /Observed span · 1 h 0 min/);
    assert.match(html, locale === 'zh-CN' ? /设为主跑/ : /Set Primary/);
    assert.match(html, /\+2\.00%/);
    assert.match(html, /-1\.00%/);
    assert.match(html, /\$0\.08/);
    assert.doesNotMatch(html, /NaN|undefined|admin\.strategy\./);
    const observed = await render({ ...report, simulated_id: 'sim-mirror-a', rows: {
      primary: row(-1), b: { ...report.rows.b, observation_only: true, due: 3, successful: 2, events: 1 },
    } });
    assert.match(observed, locale === 'zh-CN' ? /观察中/ : /Observing/);
    assert.doesNotMatch(observed, /设为主跑|Set Primary|NaN|undefined|admin\.strategy\./);
    const empty = await render({ ...report, rows: {}, ranking: [], start_ms: null, end_ms: null });
    assert.doesNotMatch(empty, /<polyline/);
    assert.match(empty, locale === 'zh-CN' ? /共同采样点/ : /two shared observations/);
    assert.match(empty, /Previous/);
  }
});

test('overlapping curves can be isolated and the promotion action targets the selected shadow', async () => {
  await useI18n().setLocale('en-US');
  const row = { curve: [[1000, 0], [61000, 1]], return_pct: 1 };
  const report = { window: 'common', start_ms: 1000, end_ms: 61000, ranking: ['b'],
    rows: { primary: row, b: { ...row, rank: 1, cost_usd: '0', divergences: 0 } } };
  const events = [];
  const render = Chart.setup({ report, daily: { ranking: [] }, names: { primary: 'A', b: 'B' },
    canPromote: true, busy: false }, { emit: (...args) => events.push(args) });
  function nodes(vnode) {
    return [vnode, ...(Array.isArray(vnode.children) ? vnode.children.flatMap(nodes) : [])];
  }
  const elements = tag => nodes(render({}, [])).filter(node => node.type === tag);
  const legends = () => elements('button').filter(node => node.props.class.includes('perf-legend'));
  assert.equal(elements('polyline').length, 2);
  legends()[0].props.onClick();
  assert.equal(elements('polyline').length, 1);
  assert.equal(legends()[0].props['aria-pressed'], false);
  assert.equal(legends()[1].props.disabled, true);
  legends()[0].props.onClick();
  assert.equal(elements('polyline').length, 2);
  elements('button').find(node => node.children === 'Set Primary').props.onClick();
  assert.deepEqual(events, [['promote', 'b']]);
});

test('new primary keeps historical curves without a misleading rank or promotion', async () => {
  const shadow = { curve: [[1, 0], [2, 1]], return_pct: 1, rank: 1, alpha_pct: 5 };
  const report = { window: 'common', start_ms: 1, end_ms: 2, rows: { b: shadow, c: shadow }, ranking: ['b', 'c'] };
  await useI18n().setLocale('zh-CN');
  const props = { report, daily: { ranking: [], day: '2026-12-30' }, canPromote: true, busy: false,
    names: { b: '候选甲', c: '候选乙', primary: '新主跑' } };
  const html = await renderToString(createSSRApp(Chart, props));
  assert.equal(html.match(/<polyline/g)?.length, 2);
  assert.match(html, /历史收益对比/);
  assert.match(html, /正在建立对比基线/);
  assert.match(html, /2 条曲线重合/);
  assert.match(html, /昨日暂无可用数据/);
  assert.doesNotMatch(html, /perf-rank|#1 · |设为主跑|实时对比|相对主跑|NaN|undefined/);
  const paused = await renderToString(createSSRApp(Chart, { ...props, historical: true,
    report: { ...report, rows: { ...report.rows, primary: shadow } } }));
  assert.match(paused, /历史收益对比/);
  assert.doesNotMatch(paused, /正在建立对比基线|实时对比/);
});
