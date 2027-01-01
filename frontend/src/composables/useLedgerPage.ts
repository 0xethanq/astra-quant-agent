import { computed, ref, shallowRef } from 'vue';

export type LedgerFilter = {
  mode: 'current' | 'all' | 'live' | 'demo';
  status: 'all' | 'closed' | 'holding';
  side: 'all' | 'long' | 'short';
  result: 'all' | 'win' | 'loss' | 'scratch';
  inst: string;
  page: number;
  all_time: number;
};
type Summary = {
  closed_count: number; wins: number; losses: number; scratch: number;
  net_pnl: number; unrealized: number; fees: number; funding_fee: number;
  income: number; expense: number; profit_factor: number | null;
};
type ReviewRow = { regime: string; exit: string; source: string; venue: string; mode: string; symbol: string; side: string; net: string; fees: string | null; wins: number; trades: number };
type Snapshot = {
  revision: string; generation: string; health: string; updated_at: string; timezone: string;
  trades: Record<string, any>[]; total: number; scope_total: number; holding_count: number; page: number;
  mode: string; instruments: string[]; unlabeled: number; summary: Summary;
  era_reset_time: string; prior_era_summary: Summary; all_time_summary: Summary;
  reviews: { excluded: number; periods: Record<string, { start: string; rows: ReviewRow[] }> };
};

function query(filter: LedgerFilter) {
  return new URLSearchParams(Object.entries(filter).map(([key, value]) => [key, String(value)]));
}

// Keep only the default first page in memory. Never persist trading records to browser storage.
let previous: Snapshot | undefined;
export function useLedgerPage() {
  const initial: LedgerFilter = { mode: 'current', status: 'closed', side: 'all', result: 'all', inst: 'all', page: 1, all_time: 0 };
  const committed = shallowRef(initial);
  const snapshot = shallowRef(previous);
  const loading = ref(false);
  const failed = ref(false);
  const errorStatus = ref<number | null>(null);
  const cached = ref(!!previous);
  const exporting = ref(false);
  let active: AbortController | undefined;
  let download: AbortController | undefined;

  async function load(selection?: LedgerFilter) {
    if (active && !selection) return;
    const filter = selection ?? committed.value;
    const params = query(filter);
    const key = params.toString();
    const same = key === query(committed.value).toString();
    active?.abort();
    const controller = new AbortController();
    active = controller;
    loading.value = true;
    if (same && snapshot.value) params.set('revision', snapshot.value.revision);
    try {
      const res = await fetch('/api/v1/public/ledger?' + params, {
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30_000)]), cache: 'no-store',
      });
      if (!res.ok) {
        errorStatus.value = res.status;
        throw new Error(`HTTP ${res.status}`);
      }
      const data = await res.json();
      if (controller.signal.aborted) return;
      if (data.unchanged) {
        if (!same || !snapshot.value || data.revision !== snapshot.value.revision) throw new Error('revision mismatch');
      } else {
        if (!Array.isArray(data.trades) || !data.revision || !data.generation || !data.reviews?.periods ||
            !Number.isFinite(data.summary?.net_pnl) || !Number.isInteger(data.total) || data.total < 0 ||
            !Number.isInteger(data.page) || data.page < 1 ||
            data.trades.length !== Math.min(20, Math.max(0, data.total - (data.page - 1) * 20))) {
          errorStatus.value = null;
          throw new Error('incomplete ledger page');
        }
        committed.value = { ...filter, page: data.page };
        snapshot.value = data;
        if (key === query(initial).toString()) previous = data;
      }
      failed.value = false;
      errorStatus.value = null;
      cached.value = false;
    } catch {
      if (!controller.signal.aborted) failed.value = true;
    } finally {
      if (controller === active) {
        loading.value = false;
        active = undefined;
      }
    }
  }

  const canExport = computed(() => !loading.value && !failed.value && !cached.value && !exporting.value &&
    snapshot.value?.health === 'ok' && snapshot.value.total > 0);
  async function exportRows() {
    const page = snapshot.value;
    if (!canExport.value || !page) return;
    const params = query(committed.value);
    params.delete('page');
    download = new AbortController();
    exporting.value = true;
    try {
      const res = await fetch('/api/v1/public/ledger?' + params, {
        signal: AbortSignal.any([download.signal, AbortSignal.timeout(30_000)]), cache: 'no-store',
      });
      const data = res.ok ? await res.json() : null;
      if (download.signal.aborted) return;
      if (snapshot.value !== page || data?.health !== 'ok' || data.mode !== page.mode ||
          data.generation !== page.generation || data.updated_at !== page.updated_at || data.era_reset_time !== page.era_reset_time ||
          !Array.isArray(data.trades) || data.trades.length !== page.total ||
          data.summary?.net_pnl !== page.summary.net_pnl) throw new Error('ledger changed');
      return data.trades;
    } catch (error) {
      if (!download.signal.aborted) throw error;
    } finally {
      exporting.value = false;
      download = undefined;
    }
  }

  function dispose() {
    active?.abort();
    active = undefined;
    loading.value = false;
    cached.value = !!snapshot.value;
    download?.abort();
  }
  return { committed, snapshot, loading, failed, errorStatus, cached, canExport, load, exportRows, dispose };
}
