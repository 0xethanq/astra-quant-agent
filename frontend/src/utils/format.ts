/**
 * 数字/时间/价格格式化 —— 全站唯一实现
 * 原则：金融数字一律 tabular-nums；涨跌必带符号与方向箭头（不依赖颜色）。
 */

export function fmtNum(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '--';
  return Number(v).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/** 带符号数字（盈亏类）：+15.85 / -3.20 */
export function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '--';
  const n = Number(v);
  const s = fmtNum(Math.abs(n), digits);
  if (n > 0) return `+${s}`;
  if (n < 0) return `-${s}`;
  return s;
}

export function fmtUsdt(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '--';
  return `${fmtSigned(v, digits)} USDT`;
}

export function fmtPct(v: number | null | undefined, digits = 2, signed = true): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '--';
  const n = Number(v);
  return `${signed && n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
}

/** 价格自适应精度（>=1000 保留 2 位，小币 4~6 位；0 / null / NaN 统一返回 '--'） */
export function fmtPrice(v: number | string | null | undefined): string {
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return '--';
  const abs = Math.abs(n);
  const digits = abs >= 1000 ? 2 : abs >= 10 ? 3 : abs >= 1 ? 4 : abs >= 0.01 ? 5 : 6;
  return fmtNum(n, digits);
}

/** 大数缩写：1.2M / 345K */
export function fmtCompact(v: number | null | undefined, digits = 1): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return '--';
  const abs = Math.abs(n);
  if (abs >= 1e9) return `${(n / 1e9).toFixed(digits)}B`;
  if (abs >= 1e6) return `${(n / 1e6).toFixed(digits)}M`;
  if (abs >= 1e3) return `${(n / 1e3).toFixed(digits)}K`;
  return fmtNum(n, abs >= 100 ? 0 : 2);
}

/** 涨跌方向语义类（配合 .up/.down 与 ▲▼） */
export function dirClass(v: number | null | undefined): string {
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return '';
  return n > 0 ? 'up' : 'down';
}

export function arrow(v: number | null | undefined): string {
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return '—';
  return n > 0 ? '▲' : '▼';
}

/* —— 时间与可配展示时区 —— */

/** Legacy fixed-zone constant retained for explicit reference/compatibility. */
export const DISPLAY_TIME_ZONE = 'Asia/Shanghai';
export const TIMEZONE_STORAGE_KEY = 'astra_tz_mode';
export type TimeZoneMode = 'auto' | 'business' | string;
export const COMMON_TIMEZONES = [
  'UTC',
  'America/New_York',
  'America/Chicago',
  'America/Los_Angeles',
  'Europe/London',
  'Europe/Berlin',
  'Asia/Tokyo',
  'Asia/Singapore',
  'Asia/Shanghai',
  'Australia/Sydney',
] as const;

export type TimeInput = Date | string | number | null | undefined;

function normalizeIntlTimeZone(tz: string): string {
  const clean = String(tz || '').trim();
  const m = /^(?:UTC|GMT)([+-])(\d{1,2}):(\d{2})$/i.exec(clean);
  if (m) {
    const h = Number(m[2]);
    const mins = Number(m[3]);
    if (h === 0 && mins === 0) return 'UTC';
    return `${m[1]}${String(h).padStart(2, '0')}:${m[3]}`;
  }
  return clean;
}

function readStoredTzMode(): TimeZoneMode {
  try {
    if (typeof localStorage !== 'undefined') {
      const saved = (localStorage.getItem(TIMEZONE_STORAGE_KEY) || '').trim();
      if (saved === 'auto' || saved === 'business' || isValidTimeZone(saved)) return saved;
    }
  } catch { /* ignore storage errors */ }
  return 'auto';
}

let _tzMode: TimeZoneMode = readStoredTzMode();
let _serverBusinessTz = 'UTC';
const _tzListeners = new Set<() => void>();

function notifyTzListeners(): void {
  for (const fn of _tzListeners) {
    try { fn(); } catch { /* ignore */ }
  }
}

export function isValidTimeZone(tz: string): boolean {
  if (!tz || typeof tz !== 'string') return false;
  try {
    new Intl.DateTimeFormat('en-GB', { timeZone: normalizeIntlTimeZone(tz) });
    return true;
  } catch {
    return false;
  }
}

export function getSystemTimeZone(): string {
  try {
    const z = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (z && isValidTimeZone(z)) return z;
  } catch { /* ignore */ }
  return 'UTC';
}

export function getDisplayTimeZoneMode(): TimeZoneMode {
  return _tzMode;
}

export function getServerBusinessTimeZone(): string {
  return _serverBusinessTz;
}

export function setServerBusinessTimeZone(tz: string | null | undefined): void {
  const clean = typeof tz === 'string' ? tz.trim() : '';
  if (!clean || !isValidTimeZone(clean) || clean === _serverBusinessTz) return;
  _serverBusinessTz = clean;
  notifyTzListeners();
}

export function resolveActiveTimeZone(override?: TimeZoneMode): string {
  const target = (override != null && override.trim() !== '' ? override : (_tzMode || 'auto')).trim();
  if (!target || target === 'auto') return getSystemTimeZone();
  if (target === 'business') return normalizeIntlTimeZone(_serverBusinessTz);
  if (isValidTimeZone(target)) return normalizeIntlTimeZone(target);
  return 'UTC';
}

export function getDisplayTimeZone(): string {
  return resolveActiveTimeZone();
}

export function setDisplayTimeZone(mode: TimeZoneMode): void {
  const raw = String(mode || 'auto').trim();
  const next: TimeZoneMode = (raw === 'auto' || raw === 'business' || isValidTimeZone(raw)) ? raw : 'auto';
  _tzMode = next;
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(TIMEZONE_STORAGE_KEY, next);
    }
  } catch { /* ignore */ }
  notifyTzListeners();
}

export function subscribeDisplayTimeZone(listener: () => void): () => void {
  _tzListeners.add(listener);
  return () => { _tzListeners.delete(listener); };
}

/** Legacy un-offset business strings are Beijing (+08:00) on read; explicitly UTC fields opt in.
 * Epoch values retain their instant (seconds and milliseconds are both accepted).
 * An existing Z/offset always wins: never append a second timezone or add 8h twice.
 */
export function parseTime(input: TimeInput, naiveZone: 'beijing' | 'utc' = 'beijing'): Date {
  if (input instanceof Date) return new Date(input.getTime());
  if (input === null || input === undefined || input === '') return new Date(NaN);
  if (typeof input === 'number' || /^-?\d+(?:\.\d+)?$/.test(String(input).trim())) {
    const n = Number(input);
    return new Date(Math.abs(n) < 1e11 ? n * 1000 : n);
  }
  const rawTrimmed = String(input).trim();
  if (
    /^[A-Za-z]{3},\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s+(?:GMT|UTC|[+-]\d{4})$/i.test(rawTrimmed)
  ) {
    return new Date(rawTrimmed);
  }
  let text = rawTrimmed
    .replace(/\s+(?:UTC|GMT)$/i, 'Z')
    .replace(/\s*(?:\(北京时间\)|北京时间|\(BJT\)|BJT)$/i, '+08:00')
    .replace(/\s+([+-]\d{2}:?\d{2}|Z)$/i, '$1')
    .replace(' ', 'T');
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) text += 'T00:00:00';
  const dateOnlyOffset = /^(\d{4}-\d{2}-\d{2})([+-]\d{2}:?\d{2}|Z)$/i.exec(text);
  if (dateOnlyOffset) {
    text = `${dateOnlyOffset[1]}T00:00:00${dateOnlyOffset[2]}`;
  }
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(text)) {
    text += naiveZone === 'utc' ? 'Z' : '+08:00';
  }
  // Reject ambiguous locale dates instead of silently using the browser timezone.
  if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)) return new Date(NaN);
  return new Date(text);
}

function dateTimeParts(input: TimeInput, tz?: string): Record<string, string> | null {
  const d = parseTime(input);
  if (Number.isNaN(d.getTime())) return null;
  const timeZone = resolveActiveTimeZone(tz);
  return Object.fromEntries(new Intl.DateTimeFormat('en-GB', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).formatToParts(d).map(p => [p.type, p.value]));
}

export function getTzOffsetLabel(input: TimeInput = new Date(), tz?: string): string {
  const d = parseTime(input);
  const validD = Number.isNaN(d.getTime()) ? new Date() : d;
  const p = dateTimeParts(validD, tz);
  if (!p) return '+00:00';
  const targetMs = Date.UTC(
    Number(p.year),
    Number(p.month) - 1,
    Number(p.day),
    Number(p.hour) % 24,
    Number(p.minute),
    Number(p.second),
  );
  const actualSecMs = Math.floor(validD.getTime() / 1000) * 1000;
  const diffMins = Math.round((targetMs - actualSecMs) / 60000);
  const sign = diffMins >= 0 ? '+' : '-';
  const absMins = Math.abs(diffMins);
  return `${sign}${String(Math.floor(absMins / 60)).padStart(2, '0')}:${String(absMins % 60).padStart(2, '0')}`;
}

export function getTzBadgeLabel(input: TimeInput = new Date(), tz?: string): string {
  const zone = resolveActiveTimeZone(tz);
  if (zone === 'UTC' || zone === 'Etc/UTC') return 'UTC';
  const off = getTzOffsetLabel(input, zone);
  const m = /^([+-])(\d{2}):(\d{2})$/.exec(off);
  if (!m) return `UTC${off}`;
  const h = Number(m[2]);
  const mins = Number(m[3]);
  return mins ? `UTC${m[1]}${h}:${m[3]}` : (h === 0 ? 'UTC' : `UTC${m[1]}${h}`);
}

export function fmtClock(input: TimeInput, tz?: string): string {
  const p = dateTimeParts(input, tz);
  return p ? `${p.hour}:${p.minute}:${p.second}` : '--';
}

export function fmtDate(input: TimeInput, tz?: string): string {
  if (typeof input === 'string') {
    const m = /^\s*(\d{4}-\d{2}-\d{2})\s*$/.exec(input);
    if (m) return m[1];
  }
  const p = dateTimeParts(input, tz);
  return p ? `${p.year}-${p.month}-${p.day}` : '--';
}

export function fmtDateTime(input: TimeInput, tz?: string): string {
  const p = dateTimeParts(input, tz);
  return p ? `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}` : '--';
}

export function fmtHM(input: TimeInput, tz?: string): string {
  const p = dateTimeParts(input, tz);
  return p ? `${p.hour}:${p.minute}` : '--';
}

/** 置信度转展示档位（文案由组件经 common.conf.<tier> 本地化） */
export function confTier(v: number | null | undefined): { tier: 'high' | 'mid' | 'low' } | null {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return null;
  if (n >= 80) return { tier: 'high' };
  if (n >= 65) return { tier: 'mid' };
  return { tier: 'low' };
}

/** 去掉文本前导装饰性 emoji 与技术后缀 */
export function cleanReason(v: string | null | undefined): string {
  if (!v) return '--'
  return v
    .replace(/^[\p{Extended_Pictographic}\uFE0F\u200D\s]+/u, '')
    .replace(/[\(（]未匹配平仓单[\)）]/g, '')
    .trim() || '--'
}

/** Explicitly UTC legacy feed fields; offset-aware inputs preserve their instant. */
export function utcStrToBj(v: TimeInput, withDate = false, tz?: string): string {
  const d = parseTime(v, 'utc');
  if (Number.isNaN(d.getTime())) return '--';
  return withDate ? fmtDateTime(d, tz) : fmtClock(d, tz);
}
