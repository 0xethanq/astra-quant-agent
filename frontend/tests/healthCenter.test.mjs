import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { registerHooks, stripTypeScriptTypes } from 'node:module'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'

// Render the actual component and translations in Node. Replace only the polling boundary.
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith('.') && context.parentURL) {
      const ts = new URL(specifier + '.ts', context.parentURL)
      if (existsSync(ts)) return { url: ts.href, shortCircuit: true }
    }
    return next(specifier, context)
  },
  load(url, context, next) {
    if (url.endsWith('/HealthCenter.vue') || url.endsWith('/RiskIncidents.vue') || url.endsWith('/TradeArchive.vue') || url.endsWith('/FaultDrillPanel.vue')) {
      const { descriptor } = parse(readFileSync(new URL(url), 'utf8'), { filename: url.split('/').at(-1) })
      const { content } = compileScript(descriptor, { id: 'health', inlineTemplate: true })
      return { format: 'module', shortCircuit: true, source: stripTypeScriptTypes(content) }
    }
    if (url.endsWith('/useApi.ts')) {
      return { format: 'module', shortCircuit: true, source: `export function useApi() { return { api: async () => ({}) } }` }
    }
    if (url.endsWith('/useResource.ts')) {
      return { format: 'module', shortCircuit: true, source: `
        import { ref } from 'vue'
        export const data = ref(), error = ref()
        export let validate
        export function useResource(path, options) {
          validate = options.transform
          return { data, error, loading: ref(false), reload() {} }
        }` }
    }
    return next(url, context)
  },
})
const { default: HealthCenter } = await import('../src/views/admin/HealthCenter.vue')
const { ensureLocaleNamespaces, useI18n } = await import('../src/composables/useI18n.ts')
const resource = await import('../src/composables/useResource.ts')
await ensureLocaleNamespaces(['admin'])
const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:path(.*)', component: HealthCenter }] })
const render = () => renderToString(createSSRApp(HealthCenter).use(router))

test('health renders scoped alerts, missing evidence and costs in both locales', async () => {
  const checks = ['protection', 'risk', 'account', 'market', 'execution', 'system', 'ai', 'cost'].map(area =>
    ({ area, state: 'unknown', reason: 'missing', metrics: {} }))
  checks[0] = { area: 'protection', state: 'critical', reason: 'check_stops', metrics: { verified: null, gaps: 1 } }
  checks[1] = { area: 'risk', state: 'degraded', reason: 'market_slow', metrics: { risk_level: 'mild', entry_budget_pct: 50 } }
  checks[4] = { area: 'execution', state: 'degraded', reason: 'high_slippage', metrics: { uncertain: 0, orders: 2, filled: 2, rejected: 0, avg_slippage_bps: '28.50', avg_fill_wait_ms: 1500 } }
  checks[7] = { area: 'cost', state: 'healthy', reason: 'estimated', metrics: { usd: '0.003500', trade_fee_usd: '1.2500', funding_usd: '-0.1500' } }
  const snapshot = { generated_at_ms: Date.now(), venue: 'okx', environment: 'demo', state: 'critical', checks }
  resource.data.value = snapshot
  for (const locale of ['zh-CN', 'en-US']) {
    await useI18n().setLocale(locale)
    const html = await render()
    assert.match(html, locale === 'zh-CN' ? /需要人工干预/ : /Manual intervention needed/)
    assert.equal(html.match(/<article/g)?.length, 8)
    assert.match(html, /href="\/admin\/account\/emergency"/)
    assert.match(html, /href="\/admin\/system\/incidents"/)
    assert.match(html, /href="\/admin\/logs\/trades"/)
    assert.match(html, /28\.50 bps/)
    assert.match(html, /\$1\.2500/)
    assert.match(html, /-\$0\.1500/)
    assert.match(html, locale === 'zh-CN' ? /轻度 · 额度减半/ : /Mild · Half budget/)
    assert.match(html, /<dd>50%<\/dd>/)
    assert.match(html, /<dd>—<\/dd>/)
    assert.match(html, /\$0\.003500/)
    assert.doesNotMatch(html, /admin\.health\./)
  }
  assert.equal(resource.validate(snapshot), snapshot)
  assert.throws(() => resource.validate({ ...snapshot, checks: checks.slice(1) }))
  resource.error.value = 'untrusted detail'
  const failed = await render()
  assert.match(failed, /Status unknown/)
  assert.doesNotMatch(failed, /<article|untrusted detail/)
})

test('risk incidents show the timeline, blocked evidence, gaps and unavailable history in both locales', async () => {
  const { default: RiskIncidents } = await import('../src/views/admin/RiskIncidents.vue')
  const page = () => renderToString(createSSRApp(RiskIncidents).use(router))
  const now = Date.now()
  const snapshot = {
    venue: 'okx', environment: 'demo', latest_ms: now, selected: 1, next_before: 1,
    items: [{ id: 1, started_ms: now - 3600000, last_ms: now, recovered_ms: now, duration_ms: 3600000,
      has_gap: true, initial_reason: 'health_market', peak: 'severe', cycles: 3, blocked_count: 1 }],
    events: [
      { at_ms: now, transition: 'recovered', level: 'normal', reason: 'cycle_clean', budget_pct: 100, blocked: [] },
      { at_ms: now - 30000, transition: 'suspended', level: 'normal', reason: 'not_assessed', budget_pct: 100, blocked: [] },
      { at_ms: now - 60000, transition: 'escalated', level: 'severe', reason: 'health_protection', budget_pct: 0,
        blocked: [{ symbol: 'BTC-USDT-SWAP', action: 'SELL_SHORT', scale_in: true, reason: 'health_protection' }] },
    ],
  }
  resource.error.value = null
  resource.data.value = snapshot
  for (const locale of ['zh-CN', 'en-US']) {
    await useI18n().setLocale(locale)
    const html = await page()
    assert.match(html, locale === 'zh-CN' ? /风险升级/ : /Escalated/)
    assert.match(html, locale === 'zh-CN' ? /确认恢复/ : /Recovery confirmed/)
    assert.match(html, locale === 'zh-CN' ? /本轮未完成全部入场检查/ : /Entry checks incomplete this cycle/)
    assert.match(html, /data-level="unknown"/)
    assert.match(html, locale === 'zh-CN' ? /做空 · 加仓/ : /Short · Increase/)
    assert.match(html, /BTC-USDT-SWAP/)
    assert.match(html, /01:00:00/)
    assert.match(html, /45/)
    assert.doesNotMatch(html, /admin\.incidents\./)
  }
  assert.equal(resource.validate(snapshot), snapshot)
  assert.throws(() => resource.validate({ ...snapshot, selected: 2 }))
  resource.data.value = { ...snapshot, items: [], events: [], selected: null, latest_ms: null }
  assert.match(await page(), /No cycles recorded/)
  resource.error.value = 'private details'
  const failure = await page()
  assert.match(failure, /Cannot read incident history/)
  assert.doesNotMatch(failure, /private details|BTC-USDT-SWAP/)
})

test('trade archive renders execution quality, symbol breakdown and non-filled decisions in both locales', async () => {
  const { default: TradeArchive } = await import('../src/views/admin/TradeArchive.vue')
  const page = () => renderToString(createSSRApp(TradeArchive).use(router))
  const now = Date.now()
  const snapshot = {
    venue: 'okx', environment: 'demo', window: '7d', generated_ms: now, symbols: ['BTC-USDT-SWAP'],
    quality: {
      window: '7d',
      orders: { total: 4, filled: 3, partial: 0, canceled: 1, rejected: 0, uncertain: 0, fill_rate_pct: '75.00', protection_verified_pct: '100.00', protection_samples: 2 },
      slippage: { samples: 3, avg_bps: '12.50', p95_bps: '18.00', worst_bps: '18.00' },
      fill_wait: { samples: 3, avg_ms: 1200, p95_ms: 1800, max_ms: 1800 },
      costs: { closed_positions: 1, open_positions: 0, gross_pnl_usd: '12.0000', open_fee_usd: '0.4000', close_fee_usd: '0.6000', total_fee_usd: '1.0000', funding_fee_usd: '0.2000', net_pnl_usd: '11.2000', cost_drag_usd: '0.8000', cost_to_gross_pct: '6.67', fee_samples: 1, funding_samples: 1 },
      trade_quality: { mfe_samples: 1, avg_mfe_r: '2.50', avg_mae_r: '-0.30', avg_give_back_r: '0.50', avg_exit_efficiency_pct: '80.00' },
      by_symbol: [{ symbol: 'BTC-USDT-SWAP', orders: 4, filled: 3, avg_slippage_bps: '12.50', avg_fill_wait_ms: 1200, total_fee_usd: '1.0000', funding_usd: '0.2000', net_pnl_usd: '11.2000' }],
    },
    items: [{ position_uid: 'pos-1', inst_id: 'BTC-USDT-SWAP', pos_side: 'long', state: 'closed', open_ts_ms: now - 3600000, close_ts_ms: now, duration_ms: 3600000, net_pnl: '11.2000', total_fee: '1.0000', entry_slippage_bps: '12.50', entry_wait_ms: 1200 }],
    next_before: null,
    non_filled: [{ cycle_id: 'cyc-1', intent_id: 'int-2', as_of_ms: now - 1000, inst_id: 'SOL-USDT-SWAP', action: 'SELL_SHORT', outcome: 'blocked', reject_stage: 'gate', reject_code: 'health_quote', reject_detail: 'stale' }],
  }
  resource.error.value = null
  resource.data.value = snapshot
  for (const locale of ['zh-CN', 'en-US']) {
    await useI18n().setLocale(locale)
    const html = await page()
    assert.match(html, locale === 'zh-CN' ? /交易档案与执行质量/ : /Trade archive &amp; execution/)
    assert.match(html, /12\.50 bps/)
    assert.match(html, /75\.00%/)
    assert.match(html, /SOL-USDT-SWAP/)
    assert.doesNotMatch(html, /admin\.trades\./)
  }
  assert.equal(resource.validate(snapshot), snapshot)
  assert.throws(() => resource.validate({ items: [] }))
  resource.error.value = 'secret failure'
  const failed = await page()
  assert.match(failed, /Cannot read trade archive/)
  assert.doesNotMatch(failed, /secret failure|BTC-USDT-SWAP/)
})

test('fault drill panel renders all scenarios, pass state and error state in both locales', async () => {
  const { default: FaultDrillPanel } = await import('../src/views/admin/FaultDrillPanel.vue')
  const page = () => renderToString(createSSRApp(FaultDrillPanel, { canRun: true }).use(router))
  const now = Date.now()
  const scenarios = [
    { id: 'ambiguous_order_receipt_loss', category: 'execution', invariant: 'no dupes' },
    { id: 'corrupt_database_fail_closed', category: 'storage', invariant: 'unknown on corrupt' },
  ]
  const snapshot = {
    scenarios,
    latest: {
      offline_isolated: true, live_state_touched: false, finished_at_ms: now, duration_ms: 42,
      total: 2, passed: 2, failed: 0, status: 'passed',
      results: scenarios.map(s => ({ ...s, passed: true, duration_ms: 21 })),
    },
  }
  resource.error.value = null
  resource.data.value = snapshot
  for (const locale of ['zh-CN', 'en-US']) {
    await useI18n().setLocale(locale)
    const html = await page()
    assert.match(html, locale === 'zh-CN' ? /故障注入与灾备恢复演练/ : /Fault injection &amp; recovery drills/)
    assert.match(html, locale === 'zh-CN' ? /全部通过/ : /All passed/)
    assert.doesNotMatch(html, /admin\.drills\./)
  }
  resource.error.value = 'private stack'
  const failed = await page()
  assert.match(failed, /Cannot read or run drills/)
  assert.doesNotMatch(failed, /private stack/)
})
