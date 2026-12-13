/** Language-agnostic helpers for ledger exit reasons, strategies, sides, and durations. */

export function normalizeSideCode(rowOrDir: any): 'long' | 'short' | 'flat' {
  if (rowOrDir && typeof rowOrDir === 'object') {
    const code = String(rowOrDir.side_code || '').trim().toLowerCase();
    if (code === 'long' || code === 'short' || code === 'flat') return code;
    return normalizeSideCode(rowOrDir.side || rowOrDir.posSide || rowOrDir.direction || '');
  }
  const d = String(rowOrDir || '').trim().toUpperCase();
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
    case 'external':
      return { key: 'dash.ledger.exitReasons.external' };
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
  if (code === 'trend_short') return { key: 'dash.ledger.strategy.trendShort' };
  if (code === 'resistance_short') return { key: 'dash.ledger.strategy.resistanceShort' };
  if (code === 'reversal') return { key: 'dash.ledger.strategy.reversal' };
  if (code === 'momentum') return { key: 'dash.ledger.strategy.momentum' };

  const raw = String(row?.strategy || '').trim();
  if (/顺势做多/.test(raw)) return { key: 'dash.ledger.strategy.trendLong' };
  if (/顺势做空/.test(raw)) return { key: 'dash.ledger.strategy.trendShort' };
  if (/阻力高空/.test(raw)) return { key: 'dash.ledger.strategy.resistanceShort' };
  if (raw) return { key: '', raw };
  if (code) return { key: '', raw: code };
  return { key: 'dash.ledger.strategy.momentum' };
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

function toFiniteNonNegativeSeconds(raw: unknown): number | null {
  if (raw === null || raw === undefined || typeof raw === 'boolean') return null;
  if (typeof raw === 'string' && !raw.trim()) return null;
  const n = typeof raw === 'number' ? raw : Number(raw);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

/** Resolve ledger holding/closed duration seconds without shifting or dropping live positions. */
export function resolveDurationSeconds(
  row: any,
  opts?: { nowMs?: number; parseTime?: (v: any) => Date },
): number | null {
  if (!row || typeof row !== 'object') return null;
  const parseTime = opts?.parseTime;
  const isHolding = String(row.status || '').trim().toLowerCase() === 'holding';
  if (isHolding) {
    if (parseTime && row.open_time != null && String(row.open_time).trim() !== '') {
      const opened = parseTime(row.open_time);
      const nowMs = opts?.nowMs ?? Date.now();
      if (opened instanceof Date && Number.isFinite(opened.getTime()) && Number.isFinite(nowMs)) {
        return Math.max(0, Math.round((nowMs - opened.getTime()) / 1000));
      }
    }
    return toFiniteNonNegativeSeconds(row.duration_seconds);
  }
  const stored = toFiniteNonNegativeSeconds(row.duration_seconds);
  if (stored !== null) return stored;
  if (parseTime && row.open_time && row.close_time) {
    const opened = parseTime(row.open_time);
    const closed = parseTime(row.close_time);
    if (
      opened instanceof Date
      && closed instanceof Date
      && Number.isFinite(opened.getTime())
      && Number.isFinite(closed.getTime())
    ) {
      return Math.max(0, Math.round((closed.getTime() - opened.getTime()) / 1000));
    }
  }
  return null;
}

/** Format ledger row duration using top-level `timeUnits.{d,h,m,s}` locale keys. */
export function formatLedgerDuration(
  row: any,
  t: (key: string) => string,
  opts?: { nowMs?: number; parseTime?: (v: any) => Date },
): string {
  if (!row) return '--';
  const parts = splitDurationSeconds(resolveDurationSeconds(row, opts));
  if (parts) return parts.map((p) => `${p.n}${t(`timeUnits.${p.unit}`)}`).join(' ');
  const fallback = typeof row.duration === 'string' ? row.duration.trim() : '';
  return fallback || '--';
}
