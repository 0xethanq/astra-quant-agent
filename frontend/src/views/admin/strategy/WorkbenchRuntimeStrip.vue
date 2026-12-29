<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';
import type { RuntimeDiagnosticsPayload } from './workbenchLogic';

defineProps<{
  runtimeDiag: RuntimeDiagnosticsPayload;
}>();

const { t } = useI18n();
</script>

<template>
  <details class="rt-box">
    <summary class="rt-summary">
      <span>{{ t('admin.strategy.runtimeConfirmTitle') }}</span>
      <span
        class="badge mono"
        :class="runtimeDiag.loaded_version_status === 'confirmed' ? 'badge-up' : (runtimeDiag.loaded_version_status === 'version_mismatch' ? 'badge-down' : 'badge-warn')"
      >
        {{ t(`admin.strategy.runtimeStatus.${runtimeDiag.loaded_version_status}`) }}
      </span>
      <span
        v-if="runtimeDiag.live_forward_ai_attribution && runtimeDiag.live_forward_ai_attribution.settled_tracks_count > 0"
        class="badge mono"
        :class="runtimeDiag.live_forward_ai_attribution.negative_ai_warning ? 'badge-down' : 'badge-accent'"
      >
        Live AI Net {{ runtimeDiag.live_forward_ai_attribution.net_ai_value_usdt }} U
      </span>
    </summary>
    <p class="rt-muted">{{ runtimeDiag.recovery_guidance }}</p>
    <div v-if="runtimeDiag.chains.length" class="rt-table-wrap">
      <table class="table mono num" :aria-label="t('admin.strategy.runtimeConfirmTitle')">
        <thead>
          <tr>
            <th scope="col">Cycle</th>
            <th scope="col">Version</th>
            <th scope="col">Symbol</th>
            <th scope="col">Action</th>
            <th scope="col">Stage</th>
            <th scope="col">Position</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="cyc in runtimeDiag.chains.slice(0, 5)" :key="cyc.cycle_id">
            <tr v-for="it in cyc.items.slice(0, 5)" :key="it.intent_id">
              <td>{{ cyc.cycle_id.slice(0, 12) }}</td>
              <td>{{ cyc.strategy_version_id.slice(0, 8) }}</td>
              <td>{{ it.inst_id || '—' }}</td>
              <td>{{ it.action || 'WAIT' }}</td>
              <td>{{ it.first_divergence_stage }}<span v-if="it.reject_code"> ({{ it.reject_code }})</span></td>
              <td>{{ it.position_uids.join(', ') || '—' }}</td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </details>
</template>

<style scoped>
.rt-box { grid-column: 1 / -1; }
.rt-summary { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; cursor: pointer; }
.rt-muted { margin: .4rem 0; font-size: var(--text-xs); color: var(--ds-color-text-description); }
.rt-table-wrap { overflow-x: auto; }
</style>
