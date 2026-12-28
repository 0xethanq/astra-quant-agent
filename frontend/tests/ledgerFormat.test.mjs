import test from 'node:test';
import assert from 'node:assert/strict';
import {
  normalizeSideCode,
  resolveExitReasonKey,
  resolveStrategyKey,
  splitDurationSeconds,
  resolveDurationSeconds,
  formatLedgerDuration,
} from '../src/utils/ledgerFormat.ts';
import { parseTime } from '../src/utils/format.ts';

test('normalizeSideCode trims whitespace and handles single-char and bilingual labels', () => {
  assert.equal(normalizeSideCode(' b '), 'long');
  assert.equal(normalizeSideCode(' s '), 'short');
  assert.equal(normalizeSideCode({ side_code: ' LONG ' }), 'long');
  assert.equal(normalizeSideCode({ side: ' 做空 ' }), 'short');
  assert.equal(normalizeSideCode('BUY'), 'long');
  assert.equal(normalizeSideCode('SELL'), 'short');
  assert.equal(normalizeSideCode('flat'), 'flat');
});

test('resolveExitReasonKey handles external code and preserves legacy fallbacks', () => {
  assert.deepEqual(resolveExitReasonKey({ exit_reason_code: 'external' }), {
    key: 'dash.ledger.exitReasons.external',
  });
  assert.deepEqual(resolveExitReasonKey({ exit_cause: 'ratchet_lock' }), {
    key: 'dash.ledger.exitReasons.ratchetLock',
  });
  assert.deepEqual(resolveExitReasonKey({ exit_reason: '止盈推定 (+4R)' }), {
    key: 'dash.ledger.exitReasons.inferredTp',
  });
  assert.deepEqual(
    resolveExitReasonKey({ exit_reason_code: 'exchange_closed', net_pnl: -5 }),
    { key: 'dash.ledger.exitReasons.sl' },
  );
});

test('resolveStrategyKey handles trend_short and preserves custom strategies', () => {
  assert.deepEqual(resolveStrategyKey({ strategy_code: 'trend_short' }), {
    key: 'dash.ledger.strategy.trendShort',
  });
  assert.deepEqual(resolveStrategyKey({ strategy: '顺势做空 (V2)' }), {
    key: 'dash.ledger.strategy.trendShort',
  });
  assert.deepEqual(resolveStrategyKey({ strategy_code: 'custom_grid_v2' }), {
    key: '',
    raw: 'custom_grid_v2',
  });
  assert.deepEqual(resolveStrategyKey({ strategy: 'Breakout Alpha' }), {
    key: '',
    raw: 'Breakout Alpha',
  });
});

test('resolveDurationSeconds computes live holding duration and rejects non-numeric placeholders', () => {
  const nowMs = Date.UTC(2026, 8, 14, 13, 30, 0);
  const holding = {
    status: 'holding',
    open_time: '2026-09-14T12:00:00Z',
    duration_seconds: 10,
  };
  assert.equal(resolveDurationSeconds(holding, { nowMs, parseTime }), 5400);

  const futureSkew = {
    status: 'holding',
    open_time: '2026-09-14T14:00:00Z',
  };
  assert.equal(resolveDurationSeconds(futureSkew, { nowMs, parseTime }), 0);

  assert.equal(resolveDurationSeconds({ status: 'closed', duration_seconds: '' }), null);
  assert.equal(resolveDurationSeconds({ status: 'closed', duration_seconds: true }), null);
  assert.equal(resolveDurationSeconds({ status: 'closed', duration_seconds: false }), null);

  assert.equal(
    resolveDurationSeconds(
      {
        status: 'closed',
        open_time: '2026-09-14T10:00:00Z',
        close_time: '2026-09-14T11:15:00Z',
      },
      { parseTime },
    ),
    4500,
  );
});

test('formatLedgerDuration resolves top-level timeUnits.* keys rather than common.timeUnits.*', () => {
  const seenKeys = [];
  const units = { d: 'd', h: 'h', m: 'm', s: 's' };
  const t = (key) => {
    seenKeys.push(key);
    assert.ok(!key.startsWith('common.timeUnits.'), `Unexpected nested key: ${key}`);
    const m = /^timeUnits\.([dhms])$/.exec(key);
    return m ? units[m[1]] : key;
  };

  assert.deepEqual(splitDurationSeconds(5400), [
    { n: 1, unit: 'h' },
    { n: 30, unit: 'm' },
  ]);
  const text = formatLedgerDuration(
    {
      status: 'holding',
      open_time: '2026-09-14T12:00:00Z',
    },
    t,
    { nowMs: Date.UTC(2026, 8, 14, 13, 30, 0), parseTime },
  );
  assert.equal(text, '1h 30m');
  assert.deepEqual(seenKeys, ['timeUnits.h', 'timeUnits.m']);
  assert.equal(formatLedgerDuration({ duration: '45分' }, t), '45分');
  assert.equal(formatLedgerDuration(null, t), '--');
  const guard = { idle_s: 30 };
  const trade = { profit_guard: guard, peak_to_exit_s: 1800 };
  assert.equal(formatLedgerDuration({ duration_seconds: trade.peak_to_exit_s }, t), '30m');
  assert.equal(formatLedgerDuration({ duration_seconds: guard.idle_s }, t), '30s');
  assert.equal(formatLedgerDuration({ duration_seconds: 0 }, t), '0s');
  assert.equal(formatLedgerDuration({ duration_seconds: undefined }, t), '--');
});

import { useLedgerPage } from '../src/composables/useLedgerPage.ts';

function ledgerData(revision, total = 61) {
  return {
    revision, generation: 'ledger-v1', total, page: 1, mode: 'demo', health: 'ok', updated_at: '2026-12-26T00:00:00Z',
    summary: { net_pnl: 40, closed_count: total }, reviews: { periods: { week: revision } },
    trades: Array.from({ length: Math.min(total, 20) }, () => ({ net_pnl: -1 })),
  };
}

test('ledger scope and review stay together across delayed and failed requests', async t => {
  const pending = Promise.withResolvers();
  let requests = 0;
  t.mock.method(globalThis, 'fetch', () => ++requests === 1 ? pending.promise : Promise.resolve({ ok: false }));
  const state = useLedgerPage();
  const first = state.load({ ...state.committed.value, all_time: 1 });
  await state.load();
  assert.equal(requests, 1);
  assert.equal(state.committed.value.all_time, 0);
  assert.equal(state.snapshot.value, undefined);
  assert.equal(state.canExport.value, false);
  pending.resolve({ ok: true, json: async () => ledgerData('all') });
  await first;
  assert.equal(state.committed.value.all_time, 1);
  assert.equal(state.snapshot.value.reviews.periods.week, 'all');
  assert.equal(state.snapshot.value.summary.net_pnl, 40);
  assert.equal(state.snapshot.value.trades.length, 20);
  await state.load({ ...state.committed.value, all_time: 0 });
  assert.equal(requests, 2);
  assert.equal(state.committed.value.all_time, 1);
  assert.equal(state.snapshot.value.reviews.periods.week, 'all');
  assert.equal(state.failed.value, true);
  assert.equal(state.canExport.value, false);
  assert.equal(state.loading.value, false);
});

test('ledger cache requires revalidation and export includes every filtered page', async t => {
  let data = ledgerData('one');
  const urls = [];
  t.mock.method(globalThis, 'fetch', async url => {
    urls.push(url);
    return { ok: true, json: async () => data };
  });
  const first = useLedgerPage();
  await first.load();
  const next = useLedgerPage();
  assert.equal(next.cached.value, true);
  assert.equal(next.canExport.value, false);
  data = { unchanged: true, revision: 'one' };
  await next.load();
  assert.match(urls.at(-1), /revision=one/);
  assert.equal(next.canExport.value, true);
  data = ledgerData('export');
  await assert.rejects(next.exportRows(), /ledger changed/);
  data.trades = Array(61).fill({ net_pnl: 1 });
  assert.equal((await next.exportRows()).length, 61);
  assert.doesNotMatch(urls.at(-1), /page=/);
  data = { ...ledgerData('new', 62), health: 'partial' };
  await next.load();
  assert.equal(next.snapshot.value.total, 62);
  assert.equal(next.canExport.value, false);
});

test('obsolete pages cannot replace the latest account selection', async t => {
  const pending = Promise.withResolvers();
  t.mock.method(globalThis, 'fetch', async url => url.includes('mode=live') ? pending.promise :
    { ok: true, json: async () => ledgerData('demo') });
  const state = useLedgerPage();
  const slow = state.load({ ...state.committed.value, mode: 'live' });
  await state.load({ ...state.committed.value, mode: 'demo' });
  pending.resolve({ ok: true, json: async () => ledgerData('live') });
  await slow;
  assert.equal(state.snapshot.value.revision, 'demo');
  assert.equal(state.committed.value.mode, 'demo');
});

test('returning to the committed filter cancels an in-flight account switch', async t => {
  const pending = Promise.withResolvers();
  t.mock.method(globalThis, 'fetch', async url => url.includes('mode=live') ? pending.promise :
    { ok: true, json: async () => ledgerData('current') });
  const state = useLedgerPage();
  const slow = state.load({ ...state.committed.value, mode: 'live' });
  await state.load({ ...state.committed.value, mode: 'current' });
  pending.resolve({ ok: true, json: async () => ledgerData('live') });
  await slow;
  assert.equal(state.snapshot.value.revision, 'current');
  assert.equal(state.committed.value.mode, 'current');
});

test('reactivating the ledger rechecks the cache even when an earlier request is pending', async t => {
  const delayed = Promise.withResolvers();
  let requests = 0;
  t.mock.method(globalThis, 'fetch', async () => ++requests === 1 ? delayed.promise :
    { ok: true, json: async () => ledgerData('reactivated', 63) });
  const state = useLedgerPage();
  const old = state.load();
  state.dispose();
  assert.equal(state.canExport.value, false);
  await state.load();
  delayed.resolve({ ok: true, json: async () => ledgerData('obsolete') });
  await old;
  assert.equal(requests, 2);
  assert.equal(state.snapshot.value.total, 63);
  assert.equal(state.snapshot.value.revision, 'reactivated');
});
