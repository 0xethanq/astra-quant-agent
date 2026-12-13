import test from 'node:test';
import assert from 'node:assert/strict';
import {
  fmtDate,
  fmtClock,
  fmtHM,
  fmtDateTime,
  parseTime,
  utcStrToBj,
  setDisplayTimeZone,
  getDisplayTimeZone,
  getDisplayTimeZoneMode,
  setServerBusinessTimeZone,
  getTzOffsetLabel,
  getTzBadgeLabel,
} from '../src/utils/format.ts';

test('all representations of an instant parse identically regardless of process timezone', () => {
  setDisplayTimeZone('Asia/Shanghai');
  const expectedEpoch = Date.UTC(2026, 8, 9, 23, 30, 13);
  for (const input of [
    expectedEpoch / 1000, expectedEpoch, '2026-09-09T23:30:13Z',
    '2026-09-09 23:30:13+00:00', '2026-09-09 23:30:13 UTC',
    '2026-09-10 07:30:13', '2026-09-10 07:30:13 (北京时间)',
    '2026-09-10 07:30:13 (BJT)',
  ]) {
    assert.equal(parseTime(input).getTime(), expectedEpoch);
    assert.equal(fmtDateTime(input), '2026-09-10 07:30:13');
    assert.equal(fmtHM(input), '07:30');
    assert.equal(fmtDate(input), '2026-09-10');
  }
  assert.equal(utcStrToBj('2026-09-09 23:30:13', true), '2026-09-10 07:30:13');
  assert.equal(utcStrToBj('2026-09-09T23:30:13Z'), '07:30:13');
  assert.equal(getTzOffsetLabel(expectedEpoch), '+08:00');
  setDisplayTimeZone('auto');
});

test('explicit UTC and US Eastern DST modes render accurately across process zones', () => {
  const summerUtc = '2026-09-09T23:30:13Z';
  const winterUtc = '2026-01-15T04:30:00Z';

  setDisplayTimeZone('UTC');
  assert.equal(fmtDateTime(summerUtc), '2026-09-09 23:30:13');
  assert.equal(getTzOffsetLabel(summerUtc), '+00:00');
  assert.equal(getTzBadgeLabel(summerUtc), 'UTC');

  setDisplayTimeZone('America/New_York');
  assert.equal(fmtDateTime(summerUtc), '2026-09-09 19:30:13');
  assert.equal(getTzOffsetLabel(summerUtc), '-04:00');
  assert.equal(fmtDateTime(winterUtc), '2026-01-14 23:30:00');
  assert.equal(getTzOffsetLabel(winterUtc), '-05:00');

  setServerBusinessTimeZone('Europe/London');
  setDisplayTimeZone('business');
  assert.equal(getDisplayTimeZone(), 'Europe/London');
  // Summer BST (+01:00)
  assert.equal(fmtDateTime(summerUtc), '2026-09-10 00:30:13');
  assert.equal(getTzOffsetLabel(summerUtc), '+01:00');

  setDisplayTimeZone('auto');
  assert.equal(getDisplayTimeZoneMode(), 'auto');
  const resolved = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  assert.equal(getDisplayTimeZone(), resolved);
});

test('per-call timezone override does not mutate active preference', () => {
  setDisplayTimeZone('UTC');
  assert.equal(fmtDateTime('2026-12-31T16:30:00Z', 'Asia/Shanghai'), '2027-01-01 00:30:00');
  assert.equal(fmtClock('2026-09-09T23:30:13Z'), '23:30:13');
  setDisplayTimeZone('auto');
});

test('relative age comparison against naive Beijing timestamp stays immune to timezone shift', () => {
  const realNow = Date.now;
  Date.now = () => Date.UTC(2026, 8, 9, 16, 5, 0); // 2026-09-10 00:05:00 +08:00
  try {
    const mins = Math.floor((Date.now() - parseTime('2026-09-10 00:00:00').getTime()) / 60000);
    assert.equal(mins, 5);
  } finally {
    Date.now = realNow;
  }
});

test('bare calendar dates stay unshifted, invalid timezone strings fall back, and edge instants parse cleanly', () => {
  setDisplayTimeZone('America/New_York');
  assert.equal(fmtDate('2026-09-14'), '2026-09-14');

  // @ts-expect-error deliberate empty/invalid mode guard check
  setDisplayTimeZone('');
  assert.ok(getDisplayTimeZone().length > 0);
  // @ts-expect-error deliberate invalid timezone string guard check
  setDisplayTimeZone('Invalid/Nowhere');
  assert.ok(getDisplayTimeZone().length > 0);

  const expectedUtc = Date.UTC(2026, 8, 14, 12, 0, 0);
  assert.equal(parseTime('2026-09-14 14:00:00 +02:00').getTime(), expectedUtc);
  assert.equal(parseTime('2026-09-14 12:00:00 utc').getTime(), expectedUtc);
  assert.equal(parseTime('2026-09-14 20:00:00 bjt').getTime(), expectedUtc);

  setDisplayTimeZone('auto');
});
