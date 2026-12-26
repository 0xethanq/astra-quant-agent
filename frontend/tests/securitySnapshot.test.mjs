import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { isCompleteSnapshot } from '../src/views/admin/securityLogic.ts'

const empty = {
  environment: 'demo', captured_at_ms: 1700000000000,
  positions: [], orders: [], venue_errors: {},
}

test('完整空仓可以显示零，任一交易所取数失败时不能显示零或部分仓位', () => {
  for (const environment of ['demo', 'testnet', 'live']) {
    assert.equal(isCompleteSnapshot({ ...empty, environment }), true)
  }
  for (const venue of ['okx', 'gate', 'binance']) {
    for (const positions of [[], [{ instId: 'BTC-USDT-SWAP' }]]) {
      assert.equal(isCompleteSnapshot({ ...empty, positions, venue_errors: { [venue]: 'timeout' } }), false)
    }
  }
})

test('缺少快照字段或返回格式错误时不展示持仓和挂单', () => {
  for (const key of Object.keys(empty)) {
    const incomplete = { ...empty }
    delete incomplete[key]
    assert.equal(isCompleteSnapshot(incomplete), false, key)
  }
  for (const invalid of [null, {}, { ...empty, positions: {} }, { ...empty, orders: null },
    { ...empty, captured_at_ms: 0 }, { ...empty, environment: 'unknown' }, { ...empty, venue_errors: [] }]) {
    assert.equal(isCompleteSnapshot(invalid), false)
  }
})

test('只有当前刷新可以提交快照或错误，加载时旧数据不可操作', () => {
  const src = readFileSync(new URL('../src/views/admin/security/useSecurityAdmin.ts', import.meta.url), 'utf8')
  const load = src.split('async function loadPositions()')[1].split('async function saveManualClose')[0]
  assert.match(load, /const request = \+\+snapshotRequest;\s+snapshot.value = null;\s+closeModal.value = null;/)
  assert.match(load, /await api\(snapPath\);\s+if \(request !== snapshotRequest\) return;\s+if \(!isCompleteSnapshot\(d\)\)/)
  assert.match(load, /catch \(e: any\) \{\s+if \(request !== snapshotRequest\) return;/)
})

test('五分钟到期，拒绝明显来自未来的账户数据', async () => {
  const { snapshotLifetime } = await import('../src/views/admin/securityLogic.ts')
  assert.equal(snapshotLifetime({...empty, positions:[{close_token_expires_in:90}]}, empty.captured_at_ms+90000),0)
  assert.equal(snapshotLifetime(empty, empty.captured_at_ms+299999),1)
  assert.equal(snapshotLifetime(empty, empty.captured_at_ms+300000),0)
  assert.equal(snapshotLifetime(empty, empty.captured_at_ms-31000),0)
})
