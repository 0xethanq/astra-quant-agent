import test from 'node:test'
import assert from 'node:assert/strict'
import { dashboardNotice, lastAccountSuccess } from '../src/utils/dashboardHealth.ts'

const success = '2026-12-29T19:20:40+08:00'
const attempt = '2026-12-29T20:02:11+08:00'
const empty = { account: {}, timestamp: attempt, data_health: { status: 'NOT_READY' } }

test('only a missing configuration without an account snapshot needs onboarding', () => {
  assert.equal(dashboardNotice(null), null)
  assert.equal(dashboardNotice(empty), 'setup')
  assert.equal(lastAccountSuccess(empty), undefined)
  assert.equal(dashboardNotice({ ...empty, data_health: { status: 'OFFLINE' } }), 'offline')
})

test('credential loss keeps the last good snapshot and never reports the retry time', () => {
  const fallback = {
    account: { total_eq: 0 }, is_stale: true, timestamp: success,
    data_health: { status: 'NOT_READY', last_success_at: success, attempted_at: attempt },
  }
  assert.equal(dashboardNotice(fallback), 'credentials')
  assert.equal(lastAccountSuccess(fallback), success)
  assert.equal(dashboardNotice({ ...empty, is_stale: true }), 'credentials')
  assert.equal(dashboardNotice({ ...empty, data_health: fallback.data_health }), 'credentials')
  const legacy = { ...empty, account: fallback.account, timestamp: success }
  assert.equal(dashboardNotice(legacy), 'credentials')
  assert.equal(lastAccountSuccess(legacy), success)
})

test('stale and offline snapshots show one warning that clears on recovery', () => {
  const snapshot = { account: { total_eq: 0 }, timestamp: success }
  for (const status of ['STALE', 'offline']) {
    assert.equal(dashboardNotice({ ...snapshot, data_health: { status } }), 'stale')
  }
  assert.equal(dashboardNotice({ ...snapshot, is_stale: true }), 'stale')
  for (const status of ['LIVE', 'PARTIAL']) {
    assert.equal(dashboardNotice({ ...snapshot, data_health: { status } }), null)
  }
})
