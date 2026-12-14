/** Shared runtime log parser and severity helpers extracted from DecisionsPage.vue. */

export type LogSource = 'trader' | 'backend' | 'scheduler';

export interface LogEntry {
  key: number;
  time: string;
  level: string;
  msg: string;
  extra: string[];
  raw: string;
}

export interface IssueItem {
  key: string;
  source: LogSource;
  sourceName: string;
  time: string;
  level: string;
  msg: string;
  extra: string[];
  raw: string;
}

const ENTRY_START = /^(\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]|(INFO|WARNING|ERROR|CRITICAL|DEBUG)[:\s])/;
const TIME_RE = /^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*/;
const LEVEL_RE = /^(INFO|WARNING|ERROR|CRITICAL|DEBUG)\b[:\s]*/;

export const LEVEL_RANK: Record<string, number> = {
  DEBUG: 0,
  INFO: 1,
  WARNING: 2,
  ERROR: 3,
  CRITICAL: 4,
};

export function parseLogEntries(raw: string): LogEntry[] {
  const groups: string[][] = [];
  for (const line of raw.split('\n')) {
    if (groups.length === 0 || ENTRY_START.test(line)) groups.push([line]);
    else groups[groups.length - 1].push(line);
  }
  return groups.map((g, i) => {
    const head = g[0] ?? '';
    let rest = head;
    let time = '';
    let level = '';
    const tm = rest.match(TIME_RE);
    if (tm) {
      time = tm[1];
      rest = rest.slice(tm[0].length);
    }
    const lm = rest.match(LEVEL_RE);
    if (lm) {
      level = lm[1];
      rest = rest.slice(lm[0].length);
    }
    return {
      key: i,
      time,
      level,
      msg: rest.trim() || head.trim(),
      extra: g.slice(1).map((s) => s.trim()).filter(Boolean),
      raw: g.join('\n'),
    };
  });
}

export function logLevelTone(level: string): string {
  if (level === 'ERROR' || level === 'CRITICAL') return 'is-error';
  if (level === 'WARNING') return 'is-warn';
  if (level === 'DEBUG') return 'is-debug';
  return '';
}

export function extractCriticalIssues(raw: string, source: LogSource, sourceName: string): IssueItem[] {
  const collected: IssueItem[] = [];
  for (const e of parseLogEntries(raw)) {
    if (e.level === 'ERROR' || e.level === 'CRITICAL' || (LEVEL_RANK[e.level] ?? 0) >= 3) {
      collected.push({
        key: `${source}-${e.key}-${e.time}`,
        source,
        sourceName,
        time: e.time,
        level: e.level,
        msg: e.msg,
        extra: e.extra,
        raw: e.raw,
      });
    }
  }
  return collected;
}
