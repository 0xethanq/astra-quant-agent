import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'

const FRONTEND = path.resolve(import.meta.dirname, '..')
const SRC = path.join(FRONTEND, 'src')

test('i18n splits heavy admin/docs/public namespaces while keeping common sync', () => {
  const i18n = readFileSync(path.join(SRC, 'composables/useI18n.ts'), 'utf8')
  assert.match(i18n, /export async function ensureLocaleNamespaces/)
  assert.match(i18n, /export function requiredLocaleNamespacesForPath/)
  assert.doesNotMatch(i18n, /from ['"]\.\.\/locales\/(zh|en)\/index['"]/)
})

test('DashboardLayout, App, and MatrixView lazy-load heavy views and closed overlays', () => {
  const layout = readFileSync(path.join(SRC, 'layouts/DashboardLayout.vue'), 'utf8')
  assert.match(layout, /const MatrixView = defineAsyncComponent/)
  assert.match(layout, /const AboutModal = defineAsyncComponent/)
  assert.match(layout, /const RebateModal = defineAsyncComponent/)
  assert.match(layout, /const TrajectoryPanel = defineAsyncComponent/)
  assert.match(layout, /const FirstRunGuide = defineAsyncComponent/)
  assert.match(layout, /<AboutModal v-if="aboutMounted"/)
  assert.match(layout, /<RebateModal v-if="rebateMounted"/)

  const app = readFileSync(path.join(SRC, 'App.vue'), 'utf8')
  assert.match(app, /const PeekDrawer = defineAsyncComponent/)
  assert.match(app, /<PeekDrawer v-if="peekMounted"/)

  const matrix = readFileSync(path.join(SRC, 'views/dashboard/MatrixView.vue'), 'utf8')
  assert.match(matrix, /const FactorMatrix = defineAsyncComponent/)
  assert.match(matrix, /const RadarDrawer = defineAsyncComponent/)
  assert.match(matrix, /const DecisionSnapshot = defineAsyncComponent/)
})

test('ChartWorkstation and chartExtensions dynamically load klinecharts without static value import', () => {
  const chart = readFileSync(path.join(SRC, 'components/dashboard/ChartWorkstation.vue'), 'utf8')
  const ext = readFileSync(path.join(SRC, 'components/dashboard/chartExtensions.ts'), 'utf8')
  assert.match(ext, /import\('klinecharts'\)/)
  assert.doesNotMatch(ext, /^import\s+\{[^}]*\}\s+from\s+['"]klinecharts['"]/m)
  assert.doesNotMatch(chart, /^import\s+\{[^}]*\b(init|dispose)\b[^}]*\}\s+from\s+['"]klinecharts['"]/m)
})

test('BaseCollapse preserves v-show on controlled element while lazily mounting slot content', () => {
  const collapse = readFileSync(path.join(SRC, 'components/base/BaseCollapse.vue'), 'utf8')
  assert.match(collapse, /:id="contentId"\s+v-show="open"/)
  assert.match(collapse, /v-if="hasOpened"/)
})

test('boot.js prefetches public APIs and dashboard store supports ETag 304', () => {
  const boot = readFileSync(path.join(FRONTEND, 'public/boot.js'), 'utf8')
  assert.match(boot, /__ASTRA_PREFETCH__/)
  assert.match(boot, /\/api\/all/)
  assert.match(boot, /\/api\/v1\/system\/edition/)

  const store = readFileSync(path.join(SRC, 'stores/dashboard.ts'), 'utf8')
  assert.match(store, /If-None-Match/)
  assert.match(store, /resp\.status === 304/)
})

test('DocsView lazy-loads below-the-fold screenshots and reuses resolved image src on zoom', () => {
  const docs = readFileSync(path.join(SRC, 'views/docs/DocsView.vue'), 'utf8')
  const lazyMatches = docs.match(/loading="lazy"/g) || []
  assert.ok(lazyMatches.length >= 6, `expected >= 6 lazy screenshots in DocsView, found ${lazyMatches.length}`)
  assert.match(docs, /function openZoom\(/)
})
