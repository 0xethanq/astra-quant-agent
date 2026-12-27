/**
 * Lightweight hover/focus route chunk & locale prefetcher.
 * Respects Save-Data mode and deduplicates each path so repeated hovers are zero-cost.
 */
import { ensureLocaleNamespaces, requiredLocaleNamespacesForPath } from '../composables/useI18n';

const prefetchedPaths = new Set<string>();

const ROUTE_PREFETCHERS: Record<string, () => Promise<unknown>> = {
  '/': () => import('../views/dashboard/MatrixView.vue'),
  '/decisions': () => import('../views/dashboard/RadarView.vue'),
  '/news': () => import('../views/dashboard/NewsView.vue'),
  '/review': () => import('../views/dashboard/EvolutionView.vue'),
  '/ledger': () => import('../views/dashboard/LedgerView.vue'),
  '/docs': () => import('../views/docs/DocsView.vue'),
  '/admin': () => import('../layouts/AdminLayout.vue'),
};

export function prefetchRoute(path: string): void {
  const clean = (path || '/').replace(/\/+$/, '') || '/';
  if (prefetchedPaths.has(clean)) return;
  if (typeof navigator !== 'undefined' && (navigator as any).connection?.saveData) return;

  prefetchedPaths.add(clean);
  const loader = ROUTE_PREFETCHERS[clean];
  if (loader) {
    void loader().catch(() => {
      prefetchedPaths.delete(clean);
    });
  }
  void ensureLocaleNamespaces(requiredLocaleNamespacesForPath(clean)).catch(() => {
    // ignore transient prefetch failure; router guard will retry on actual navigation
  });
}
