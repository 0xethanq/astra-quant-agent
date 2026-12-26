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
});

test('ledger scope and review stay together across delayed and failed requests', async () => {
  const { readFileSync } = await import('node:fs');
  const { runInNewContext } = await import('node:vm');
  const source = readFileSync(new URL('../src/views/dashboard/LedgerView.vue', import.meta.url), 'utf8');
  const loader = source.slice(source.indexOf('async function loadFullLedger'), source.indexOf('function toggleScope'));
  const pending = Promise.withResolvers();
  let requests = 0;
  const state = {
    allTimeScope: { value: false }, loadingFull: {}, fullTrades: {}, fullLoaded: {},
    reviews: { value: 'cycle' }, priorEra: {}, eraResetTime: {}, allTimeSummary: {},
    toast: { err() {}, ok() {} }, t: key => key, AbortSignal, parseTime,
    fetch: () => ++requests === 1 ? pending.promise : Promise.resolve({ ok: false }),
  };
  const load = runInNewContext(loader + '\nloadFullLedger', state);
  const first = load(true);
  await load(false);
  assert.equal(requests, 1);
  assert.equal(state.allTimeScope.value, false);
  assert.equal(state.reviews.value, 'cycle');
  pending.resolve({ ok: true, json: async () => ({ trades: [], reviews: 'all' }) });
  await first;
  assert.equal(state.allTimeScope.value, true);
  assert.equal(state.reviews.value, 'all');
  await load(false);
  assert.equal(requests, 2);
  assert.equal(state.allTimeScope.value, true);
  assert.equal(state.reviews.value, 'all');
  assert.equal(state.loadingFull.value, false);
});
