/**
 * Lightweight browser boot performance markers.
 * Exposes milestones in Chrome DevTools Performance (User Timings) and window.__ASTRA_PERF__.
 */

export type BootPerfStage =
  | 'i18n-ready'
  | 'app-mounted'
  | 'data-ready'
  | 'chart-ready';

interface AstraPerfSnapshot {
  marks: Partial<Record<BootPerfStage, number>>;
}

declare global {
  interface Window {
    __ASTRA_PERF__?: AstraPerfSnapshot;
  }
}

export function markBootStage(stage: BootPerfStage): void {
  if (typeof window === 'undefined' || typeof performance === 'undefined') return;
  const store: AstraPerfSnapshot = window.__ASTRA_PERF__ ?? (window.__ASTRA_PERF__ = { marks: {} });
  if (store.marks[stage] !== undefined) return;
  const now = Math.round(performance.now() * 10) / 10;
  store.marks[stage] = now;
  try {
    performance.mark(`astra:${stage}`);
  } catch {
    // ignore environments with restricted Performance API
  }
}
