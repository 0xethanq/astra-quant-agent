import { computed, reactive } from 'vue';

export interface AdminShellContext {
  venue: string;
  environment: 'demo' | 'live' | string;
  account_scope: string;
  masked_account: string;
  venue_ready?: boolean;
  active_version_id: string | null;
  active_version_name: string;
  last_sync_at_ms: number;
}

function inferVenueReady(raw: Record<string, any> | null | undefined, scope: string): boolean {
  if (typeof raw?.venue_ready === 'boolean') return raw.venue_ready;
  const trimmed = scope.trim();
  if (!trimmed) return false;
  return !trimmed.endsWith('-not-configured');
}

const state = reactive<{
  context: AdminShellContext | null;
  tradingPaused: boolean | null;
  epoch: number;
}>({
  context: null,
  tradingPaused: null,
  epoch: 0,
});

export function useAdminContext() {
  function syncFromControlPlane(payload: Record<string, any> | null | undefined) {
    if (!payload || typeof payload !== 'object') return;
    if (typeof payload.trading_paused === 'boolean') {
      state.tradingPaused = payload.trading_paused;
    }
    const raw = payload.shell_context;
    const sw = payload.strategy_workbench;
    const nextScope = String(raw?.account_scope || sw?.account_scope || '');
    const nextActiveId = (raw?.active_version_id ?? sw?.active_version ?? null) as string | null;
    const prevScope = state.context?.account_scope || '';
    const prevActiveId = state.context?.active_version_id ?? null;

    if (raw && typeof raw === 'object') {
      state.context = {
        venue: String(raw.venue || '').toUpperCase(),
        environment: String(raw.environment || payload.environment || 'demo'),
        account_scope: nextScope,
        masked_account: String(raw.masked_account || nextScope),
        venue_ready: inferVenueReady(raw, nextScope),
        active_version_id: nextActiveId,
        active_version_name: String(raw.active_version_name || sw?.active_strategy?.name || ''),
        last_sync_at_ms: Number(raw.last_sync_at_ms || Date.now()),
      };
    } else if (nextScope) {
      const parts = nextScope.split(':');
      state.context = {
        venue: String(parts[0] || '').toUpperCase(),
        environment: String(payload.environment || parts[1] || 'demo'),
        account_scope: nextScope,
        masked_account: nextScope,
        venue_ready: inferVenueReady(null, nextScope),
        active_version_id: nextActiveId,
        active_version_name: String(sw?.active_strategy?.name || ''),
        last_sync_at_ms: Date.now(),
      };
    }

    if ((prevScope && nextScope && prevScope !== nextScope) || prevActiveId !== nextActiveId) {
      state.epoch += 1;
    }
  }

  function setVenueReady(ready: boolean) {
    if (state.context) {
      state.context = { ...state.context, venue_ready: ready };
    }
  }

  function bumpContextEpoch() {
    state.epoch += 1;
  }

  function isCurrentEpoch(capturedEpoch: number): boolean {
    return capturedEpoch === state.epoch;
  }

  return {
    shellContext: computed(() => state.context),
    tradingPaused: computed(() => state.tradingPaused),
    contextEpoch: computed(() => state.epoch),
    syncFromControlPlane,
    setVenueReady,
    bumpContextEpoch,
    isCurrentEpoch,
  };
}
