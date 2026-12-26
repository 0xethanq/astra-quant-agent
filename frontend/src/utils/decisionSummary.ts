import type { InstrumentFactor } from '../types/dashboard';

export function decisionSummary(factor: InstrumentFactor) {
  const d = factor.decision;
  const action = d?.action ?? factor.action;
  const blocked = (d?.gate_blocked ?? factor.gate_blocked) === true;
  const omitted = (d?.decision_source ?? factor.decision_source) === 'omitted';
  const status = blocked ? 'blocked' : omitted ? 'omitted'
    : action === 'BUY_LONG' ? 'long' : action === 'SELL_SHORT' ? 'short'
    : action === 'WAIT' || action === 'HOLD' ? 'wait' : 'unknown';
  const reason = blocked ? d?.gate_reason || factor.gate_reason
    : omitted ? '' : d?.model_reason || factor.model_reason || d?.summary_reason || factor.reason;
  return { status, reason };
}
