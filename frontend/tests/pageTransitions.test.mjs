import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { useModalFocus, getScrollLockDepth } from '../src/composables/useModalFocus.ts'

const source = file => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')

test('嵌套弹窗只允许顶层处理 Tab 和 Escape，关闭后恢复原滚动状态', async () => {
  const listeners = new Set()
  const oldDocument = globalThis.document
  globalThis.document = {
    body: { style: { overflow: 'auto' } },
    addEventListener: (_, fn) => listeners.add(fn),
    removeEventListener: (_, fn) => listeners.delete(fn),
  }
  const events = []
  const modal = name => useModalFocus({ value: {
    contains: () => false,
    querySelectorAll: () => [{ tabIndex: 0, offsetParent: {}, focus: () => events.push(name) }],
  } }, () => events.push('close ' + name))
  const outer = modal('drawer')
  const inner = modal('search')
  const press = key => listeners.forEach(fn => fn({ key, preventDefault() {}, stopPropagation() {} }))
  try {
    await outer.sync(true)
    await inner.sync(true)
    press('Tab')
    press('Escape')
    assert.deepEqual(events, ['search', 'close search'])
    await inner.sync(false)
    assert.equal(document.body.style.overflow, 'hidden')
    press('Tab')
    assert.equal(events.at(-1), 'drawer')
    await outer.sync(false)
    assert.equal(document.body.style.overflow, 'auto')
    const opening = inner.sync(true)
    inner.release()
    await opening
    assert.equal(listeners.size, 0)
    assert.equal(getScrollLockDepth(), 0)
  } finally {
    inner.release()
    outer.release()
    if (oldDocument === undefined) delete globalThis.document
    else globalThis.document = oldDocument
  }
})

test('切换时间窗口、日志来源和模型供应商时丢弃迟到响应', () => {
  const news = source('views/dashboard/NewsView.vue')
  assert.match(news, /if \(pendingEvents !== ac\) return;\s+eventClusters.value =/)
  assert.match(news, /watch\(eventWindow, \(\) => \{\s+cancelEvents\(\);\s+eventClusters.value = \[\]/)
  assert.match(news, /onDeactivated\(\(\) => \{\s+isActive = false;\s+cancelEvents\(\)/)
  const logs = source('views/admin/DecisionsPage.vue')
  assert.equal(logs.match(/if \(request !== logRequest\) return/g)?.length, 2)
  assert.match(logs, /if \(request === logRequest\) logLoading.value = false/)
  assert.match(logs, /v-if="currentHubTab !== 'audit'"[^>]*@click="handleRefresh"/)
  const llm = source('composables/useLlmConfig.ts')
  assert.match(llm, /if \(request === remoteRequest\) remoteFetchResult.value = res/)
  assert.match(llm, /if \(request === remoteRequest\) fetchingRemote.value = false/)
})

test('关闭 QQ 弹窗和离开通知页都结束轮询，失效请求不得继续更新', () => {
  const page = source('views/admin/NotifyPage.vue')
  assert.equal(page.match(/@close="closeQqModal"/g)?.length, 2)
  assert.match(page, /onBeforeUnmount\(closeQqModal\)/)
  assert.match(page, /function closeQqModal\(\) \{\s+\+\+qqSession\s+clearTimeout\(qqTimer\)/)
  assert.match(page, /const r = await api\(`\$\{path\}[^\n]+\n\s+if \(session !== qqSession\) return/)
  assert.doesNotMatch(page, /setInterval\(async/)
})
