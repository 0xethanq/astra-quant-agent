<script setup lang="ts">
import { computed, ref } from 'vue';
import { Pause, Play, Radio, ShieldCheck } from 'lucide-vue-next';
import { useApi } from '../../composables/useApi';
import { useI18n } from '../../composables/useI18n';
import { useToast } from '../../composables/useToast';

const props = defineProps<{
  sharedSignal: Record<string, any> | null | undefined;
  guardrails?: Record<string, any> | null | undefined;
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
}>();

const { api } = useApi();
const { t } = useI18n();
const toast = useToast();
const saving = ref(false);

const role = computed(() => String(props.sharedSignal?.role || 'off').toLowerCase());
const active = computed(() => Boolean(props.sharedSignal?.active) && role.value !== 'off');
const isSubscriber = computed(() => role.value === 'subscriber');
const subscribers = computed<any[]>(() =>
  Array.isArray(props.sharedSignal?.subscribers) ? props.sharedSignal!.subscribers : [],
);
const syncTone = computed(() => {
  const s = String(props.sharedSignal?.sync_status || 'off');
  if (s === 'synced') return 'badge-up';
  if (s === 'paused') return 'badge-warn';
  if (s === 'stale') return 'badge-down';
  return '';
});
const hasGuardrails = computed(() => Boolean(props.guardrails));

function fmtAge(sec: unknown): string {
  const n = Number(sec);
  if (!Number.isFinite(n) || n < 0) return '--';
  if (n < 60) return `${Math.round(n)}s`;
  if (n < 3600) return `${Math.round(n / 60)}m`;
  return `${(n / 3600).toFixed(1)}h`;
}

async function patchControl(body: { paused?: boolean; fallback_override?: '' | 'skip' | 'local' }) {
  if (!props.isSuperadmin || saving.value) return;
  saving.value = true;
  try {
    await api('/api/v1/admin/control-plane/shared-signal', {
      method: 'PATCH',
      body: JSON.stringify(body),
    });
    toast.ok(t('admin.strategy.savedToast'));
    emit('refresh');
  } catch (e: any) {
    toast.err(t('admin.strategy.saveFailed', undefined, { msg: e?.message || 'error' }));
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <section v-if="active || hasGuardrails" class="card ss-card" :aria-label="t('admin.strategy.sharedBusTitle')">
    <div v-if="active" class="ss-head">
      <div class="ss-title-row">
        <Radio :size="15" class="ss-icon" />
        <strong class="ss-title">{{ t('admin.strategy.sharedBusTitle') }}</strong>
        <span class="badge mono">{{ role.toUpperCase() }}</span>
        <span class="badge mono" :class="syncTone">
          {{ t(`admin.strategy.sharedBusStatus.${sharedSignal?.sync_status || 'off'}`) }}
        </span>
        <span v-if="sharedSignal?.inflight" class="badge badge-accent mono">
          {{ t('admin.strategy.sharedBusInflight') }}
        </span>
      </div>

      <div v-if="isSubscriber" class="ss-controls">
        <label class="ss-field">
          <span class="ss-label">{{ t('admin.strategy.sharedBusFallback') }}</span>
          <select
            class="ss-select mono"
            :aria-label="t('admin.strategy.sharedBusFallback')"
            :value="sharedSignal?.fallback_override || ''"
            :disabled="!isSuperadmin || saving"
            @change="(ev: Event) => patchControl({ fallback_override: (ev.target as HTMLSelectElement).value as '' | 'skip' | 'local' })"
          >
            <option value="">{{ t('admin.strategy.sharedBusFallbackEnv', undefined, { mode: sharedSignal?.env_fallback || 'skip' }) }}</option>
            <option value="skip">skip</option>
            <option value="local">local</option>
          </select>
        </label>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="!isSuperadmin || saving"
          @click="patchControl({ paused: !sharedSignal?.paused })"
        >
          <Play v-if="sharedSignal?.paused" :size="13" />
          <Pause v-else :size="13" />
          <span>{{ sharedSignal?.paused ? t('admin.strategy.sharedBusResume') : t('admin.strategy.sharedBusPause') }}</span>
        </button>
      </div>
    </div>

    <div v-if="active" class="ss-metrics">
      <div class="ss-metric">
        <span class="ss-label">{{ t('admin.strategy.sharedBusSignalAge') }}</span>
        <strong class="mono">{{ fmtAge(sharedSignal?.signal_age_seconds) }}</strong>
      </div>
      <div class="ss-metric">
        <span class="ss-label">{{ t('admin.strategy.sharedBusPublisher') }}</span>
        <strong class="mono">{{ sharedSignal?.publisher_venue || '--' }}</strong>
      </div>
      <div class="ss-metric">
        <span class="ss-label">{{ t('admin.strategy.sharedBusFollowers') }}</span>
        <strong class="mono">{{ sharedSignal?.synced_subscriber_count ?? 0 }} / {{ sharedSignal?.subscriber_count ?? 0 }}</strong>
      </div>
      <div class="ss-metric">
        <span class="ss-label">{{ t('admin.strategy.sharedBusSavedUsd') }}</span>
        <strong class="mono is-up">${{ Number(sharedSignal?.total_estimated_saved_usd || 0).toFixed(4) }}</strong>
      </div>
    </div>

    <div v-if="active && subscribers.length" class="ss-table-wrap">
      <table class="table" :aria-label="t('admin.strategy.sharedBusTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.strategy.sharedBusColVenue') }}</th>
            <th scope="col">{{ t('admin.strategy.sharedBusColStatus') }}</th>
            <th scope="col">{{ t('admin.strategy.sharedBusColAge') }}</th>
            <th scope="col">{{ t('admin.strategy.sharedBusColLag') }}</th>
            <th scope="col">{{ t('admin.strategy.sharedBusColDrift') }}</th>
            <th scope="col">{{ t('admin.strategy.sharedBusColSaved') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="sub in subscribers" :key="sub.venue">
            <th scope="row" class="mono">{{ String(sub.venue || '').toUpperCase() }}</th>
            <td>
              <span
                class="badge mono"
                :class="sub.paused ? 'badge-warn' : (sub.stale ? 'badge-down' : 'badge-up')"
              >
                {{ sub.paused ? 'paused' : (sub.stale ? 'stale' : (sub.status || 'synced')) }}
              </span>
            </td>
            <td class="mono num">{{ fmtAge(sub.age_seconds) }}</td>
            <td class="mono num">{{ sub.lag_seconds != null ? `${Number(sub.lag_seconds).toFixed(1)}s` : '--' }}</td>
            <td class="mono num">{{ sub.drift_skips_total ?? 0 }}</td>
            <td class="mono num">${{ Number(sub.estimated_saved_usd_total || 0).toFixed(4) }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="hasGuardrails" class="ss-guardrails">
      <span class="ss-guard-title">
        <ShieldCheck :size="13" />
        {{ t('admin.strategy.guardrailsTitle') }}
      </span>
      <span class="badge mono" :class="guardrails?.smart_amend?.enabled ? 'badge-up' : ''">
        Smart Amend: {{ guardrails?.smart_amend?.enabled ? `ON (${guardrails?.smart_amend?.max_reprices ?? 2})` : 'OFF' }}
      </span>
      <span class="badge mono" :class="guardrails?.l2_liquidity_gate?.enabled ? 'badge-up' : ''">
        L2 Gate: {{ guardrails?.l2_liquidity_gate?.enabled ? `ON (≤${guardrails?.l2_liquidity_gate?.max_spread_bps ?? 12}bps)` : 'OFF' }}
      </span>
      <span
        class="badge mono"
        :class="guardrails?.ws_sidecar?.enabled ? (guardrails?.ws_sidecar?.healthy ? 'badge-up' : 'badge-warn') : ''"
      >
        WS Sidecar:
        {{
          guardrails?.ws_sidecar?.enabled
            ? (guardrails?.ws_sidecar?.age_seconds != null ? `ON (${fmtAge(guardrails?.ws_sidecar?.age_seconds)})` : 'ON (no snap)')
            : 'OFF'
        }}
      </span>
    </div>
  </section>
</template>

<style scoped>
.ss-card {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) var(--ds-space-4);
}
.ss-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-3);
}
.ss-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}
.ss-icon {
  color: var(--ds-color-brand);
}
.ss-title {
  font-size: var(--text-base);
}
.ss-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}
.ss-field {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.ss-label {
  font-size: var(--text-2xs);
  color: var(--ink-3);
}
.ss-select {
  height: 28px;
  padding: 0 8px;
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-subtle);
  background: var(--surface-2);
  color: var(--ink-1);
  font-size: var(--text-2xs);
}
.ss-select:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.ss-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: var(--ds-space-3);
}
.ss-metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ss-table-wrap {
  overflow-x: auto;
}
.ss-guardrails {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
  padding-top: var(--ds-space-2);
  border-top: 1px solid var(--ds-color-border-subtle);
}
.ss-guard-title {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: var(--text-2xs);
  color: var(--ink-3);
  margin-right: 4px;
}
.is-up {
  color: var(--up);
}
</style>
