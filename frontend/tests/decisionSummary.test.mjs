import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { decisionSummary } from '../src/utils/decisionSummary.ts';
import { zhRadar } from '../src/locales/zh/dash/radar.ts';
import { enRadar } from '../src/locales/en/dash/radar.ts';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.resolve(HERE, '../src');

test('risk vetoes take precedence over a directional model suggestion', () => {
  assert.deepEqual(decisionSummary({
    decision: { action: 'BUY_LONG', gate_blocked: true, gate_reason: 'Exposure', model_reason: 'Momentum' },
  }), { status: 'blocked', reason: 'Exposure' });
  assert.equal(decisionSummary({ gate_blocked: true, action: 'WAIT' }).status, 'blocked');
});

test('missing and omitted decisions never count as deliberate waits', () => {
  assert.equal(decisionSummary({}).status, 'unknown');
  assert.equal(decisionSummary({ action: 'WAIT', decision_source: 'omitted' }).status, 'omitted');
  assert.equal(decisionSummary({ action: 'WAIT' }).status, 'wait');
  assert.equal(decisionSummary({ action: 'SELL_SHORT' }).status, 'short');
  assert.equal(decisionSummary({ decision: { action: 'BUY_LONG' } }).status, 'long');
});

test('RadarDrawer distinguishes omitted decisions and hides leverage/quotes on flat waits', () => {
  const drawer = readFileSync(path.join(SRC, 'components/dashboard/RadarDrawer.vue'), 'utf8');
  assert.match(drawer, /isOmittedOpp/);
  assert.match(drawer, /dash\.radar\.sourceOmitted/);
  assert.match(drawer, /dash\.radar\.omittedFallbackReason/);
  assert.match(drawer, /dash\.radar\.omittedSummary/);
  assert.match(drawer, /v-if="isActionableOpp\(o\) && \(o\.suggested_leverage \|\| o\.leverage\)"/);
  assert.match(drawer, /v-if="hasQuotePrices\(o\)/);
  for (const key of ['sourceOmitted', 'sourceGateBlocked', 'omittedFallbackReason', 'omittedSummary']) {
    assert.ok(zhRadar[key], `zhRadar missing ${key}`);
    assert.ok(enRadar[key], `enRadar missing ${key}`);
  }
});
