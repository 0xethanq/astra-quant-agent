import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decisionSummary } from '../src/utils/decisionSummary.ts';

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
