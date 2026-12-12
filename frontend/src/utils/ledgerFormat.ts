/** Language-agnostic helpers for ledger exit reasons, strategies, sides, and durations. */

export function normalizeSideCode(rowOrDir: any): 'long' | 'short' | 'flat' {
  if (rowOrDir && typeof rowOrDir === 'object') {
    const code = String(rowOrDir.side_code || '').trim().toLowerCase();
    if (code === 'long' || code === 'short' || code === 'flat') return code;
    return normalizeSideCode(rowOrDir.side || rowOrDir.posSide || rowOrDir.direction || '');
  }
  const d = String(rowOrDir || '').toUpperCase();
  if (d.includes('LONG') || d === 'BUY' || d === 'B' || /多/.test(d)) return 'long';
  if (d.includes('SHORT') || d === 'SELL' || d === 'S' || /空/.test(d)) return 'short';
  return 'flat';
}

export function resolveExitReasonKey(row: any): { key: string; raw?: string } | null {
  if (!row) return null;
  const code = String(row.exit_reason_code || row.exit_cause || '').trim().toLowerCase();
  switch (code) {
    case 'time_stop':
      return { key: 'dash.ledger.exitReasons.timeout' };
    case 'ratchet_lock':
      return { key: 'dash.ledger.exitReasons.ratchetLock' };
    case 'momentum_tp':
      return { key: 'dash.ledger.exitReasons.momentumTp' };
    case 'scale_out':
    case 'scale_out_tp':
      return { key: 'dash.ledger.exitReasons.scaleOut' };
    case 'scale_out_sl':
    case 'hard_stop':
    case 'risk_sl':
    case 'cloud_sl':
    case 'sl':
      return { key: 'dash.ledger.exitReasons.sl' };
    case 'cloud_tp':
    case 'tp':
      return { key: 'dash.ledger.exitReasons.tp' };
    case 'trailing_breakeven':
    case 'breakeven':
      return { key: 'dash.ledger.exitReasons.be' };
    case 'ai_tp':
    case 'ai_close':
      return { key: 'dash.ledger.exitReasons.aiClose' };
    case 'liquidation':
      return { key: 'dash.ledger.exitReasons.liq' };
    case 'protection_fail':
      return { key: 'dash.ledger.exitReasons.protectionFail' };
    case 'inferred_tp':
      return { key: 'dash.ledger.exitReasons.inferredTp' };
    case 'inferred_sl':
      return { key: 'dash.ledger.exitReasons.inferredSl' };
    case 'manual':
      return { key: 'dash.ledger.exitReasons.manual' };
  }

  // Fallback for legacy pre-upgrade JSON rows stored without canonical codes
  const cause = String(row.exit_cause || '');
  if (/时间止损/.test(cause)) return { key: 'dash.ledger.exitReasons.timeout' };
  if (/阶梯锁利/.test(cause)) return { key: 'dash.ledger.exitReasons.ratchetLock' };
  if (/移动止盈/.test(cause)) return { key: 'dash.ledger.exitReasons.momentumTp' };
  if (/分批止盈/.test(cause)) return { key: 'dash.ledger.exitReasons.scaleOut' };
  if (/硬止损/.test(cause)) return { key: 'dash.ledger.exitReasons.sl' };
  if (/保本平仓/.test(cause)) return { key: 'dash.ledger.exitReasons.be' };
  if (/AI\s*主动/.test(cause)) return { key: 'dash.ledger.exitReasons.aiClose' };
  if (/保护失效/.test(cause)) return { key: 'dash.ledger.exitReasons.protectionFail' };

  const reason = String(row.exit_reason || '').trim();
  if (/止盈推定/.test(reason)) return { key: 'dash.ledger.exitReasons.inferredTp' };
  if (/止损推定/.test(reason)) return { key: 'dash.ledger.exitReasons.inferredSl' };
  if (/强平/.test(reason)) return { key: 'dash.ledger.exitReasons.liq' };
  if (/分批/.test(reason)) return { key: 'dash.ledger.exitReasons.scaleOut' };
  if (/保本/.test(reason)) return { key: 'dash.ledger.exitReasons.be' };
  if (/移动止盈/.test(reason)) return { key: 'dash.ledger.exitReasons.momentumTp' };
  if (/止损/.test(reason)) return { key: 'dash.ledger.exitReasons.sl' };
  if (/目标止盈|止盈达成/.test(reason)) return { key: 'dash.ledger.exitReasons.tp' };

  if (code === 'exchange_closed') {
    if (reason && reason !== '--') return { key: '', raw: reason };
    return {
      key: Number(row.net_pnl || 0) > 0
        ? 'dash.ledger.exitReasons.tp'
        : 'dash.ledger.exitReasons.sl',
    };
  }
  return reason ? { key: '', raw: reason } : null;
}

export function resolveStrategyKey(row: any): { key: string; raw?: string } {
  const code = String(row?.strategy_code || '').trim().toLowerCase();
  if (code === 'trend_long') return { key: 'dash.ledger.strategy.trendLong' };
  if (code === 'resistance_short') return { key: 'dash.ledger.strategy.resistanceShort' };
  if (code === 'reversal') return { key: 'dash.ledger.strategy.reversal' };
  if (code === 'momentum') return { key: 'dash.ledger.strategy.momentum' };

  const raw = String(row?.strategy || '').trim();
  if (/顺势做多/.test(raw)) return { key: 'dash.ledger.strategy.trendLong' };
  if (/阻力高空/.test(raw)) return { key: 'dash.ledger.strategy.resistanceShort' };
  return raw ? { key: '', raw } : { key: 'dash.ledger.strategy.momentum' };
}

export interface DurationPart {
  n: number;
  unit: 's' | 'm' | 'h' | 'd';
}

export function splitDurationSeconds(seconds: number | null | undefined): DurationPart[] | null {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return null;
  const total = Math.floor(seconds);
  if (total < 60) return [{ n: total, unit: 's' }];
  const mins = Math.floor(total / 60);
  if (mins < 60) return [{ n: mins, unit: 'm' }];
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  if (hrs < 24) return rem > 0 ? [{ n: hrs, unit: 'h' }, { n: rem, unit: 'm' }] : [{ n: hrs, unit: 'h' }];
  const days = Math.floor(hrs / 24);
  const remH = hrs % 24;
  return remH > 0 ? [{ n: days, unit: 'd' }, { n: remH, unit: 'h' }] : [{ n: days, unit: 'd' }];
}
