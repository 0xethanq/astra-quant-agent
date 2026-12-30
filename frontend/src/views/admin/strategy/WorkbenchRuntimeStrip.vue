<script setup lang="ts">
import { computed } from 'vue';
import { useI18n } from '../../../composables/useI18n';
import type { RuntimeDiagnosticsPayload } from './workbenchLogic';

const props = defineProps<{
  runtimeDiag: RuntimeDiagnosticsPayload;
}>();

const { t } = useI18n();

const stageOrder = computed(() =>
  props.runtimeDiag.stage_taxonomy?.length
    ? props.runtimeDiag.stage_taxonomy
    : [
        'data_unavailable',
        'ai_fail_closed',
        'ai_wait',
        'geometry_invalid',
        'capital_guard_rejected',
        'execution_quote_rejected',
        'order_unfilled_or_ambiguous',
        'filled',
      ],
);

const stageCounts = computed(() => props.runtimeDiag.stage_counts || {});

function anomalyLabel(code: string) {
  const key = `admin.strategy.runtimeAnomaly.${code}`;
  const translated = t(key);
  return translated === key ? code : translated;
}
</script>

<template>
  <details class="rt-box">
    <summary class="rt-summary">
      <span class="rt-title">{{ t('admin.strategy.runtimeConfirmTitle') }}</span>
      <span
        class="badge"
        :class="runtimeDiag.loaded_version_status === 'confirmed' ? 'badge-up' : (runtimeDiag.loaded_version_status === 'version_mismatch' ? 'badge-down' : 'badge-warn')"
      >
        {{ t(`admin.strategy.runtimeStatus.${runtimeDiag.loaded_version_status}`) }}
      </span>
      <span
        v-if="runtimeDiag.live_forward_ai_attribution && runtimeDiag.live_forward_ai_attribution.settled_tracks_count > 0"
        class="badge mono"
        :class="runtimeDiag.live_forward_ai_attribution.negative_ai_warning ? 'badge-down' : 'badge-accent'"
      >
        {{ t('admin.strategy.runtimeLiveAiNet', undefined, { val: runtimeDiag.live_forward_ai_attribution.net_ai_value_usdt }) }}
      </span>
      <span
        v-for="code in (runtimeDiag.anomalies || [])"
        :key="code"
        class="badge badge-down"
        :title="code"
      >
        {{ anomalyLabel(code) }}
      </span>
    </summary>

    <p class="rt-muted">{{ runtimeDiag.recovery_guidance }}</p>

    <div class="rt-stages mono num" :aria-label="t('admin.strategy.diagStagesTitle')">
      <span
        v-for="st in stageOrder"
        :key="st"
        class="badge"
        :class="st === 'filled' ? 'badge-up' : ((st === 'ai_fail_closed' || st === 'data_unavailable') && (stageCounts[st] || 0) > 0 ? 'badge-down' : '')"
      >
        {{ t(`admin.strategy.diagStage.${st}`) }}: {{ stageCounts[st] ?? 0 }}
      </span>
    </div>

    <div v-if="runtimeDiag.chains.length" class="rt-table-wrap">
      <table class="table mono num" :aria-label="t('admin.strategy.runtimeConfirmTitle')">
        <thead>
          <tr>
            <th scope="col">Cycle</th>
            <th scope="col">Version</th>
            <th scope="col">Symbol</th>
            <th scope="col">Action</th>
            <th scope="col">{{ t('admin.strategy.diagFirstStageCol') }}</th>
            <th scope="col">Position UID</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="cyc in runtimeDiag.chains.slice(0, 6)" :key="cyc.cycle_id">
            <tr v-for="it in cyc.items.slice(0, 6)" :key="it.intent_id">
              <td>{{ cyc.cycle_id.slice(0, 12) }}</td>
              <td>{{ cyc.strategy_version_id.slice(0, 8) }}</td>
              <td>{{ it.inst_id || '—' }}</td>
              <td>{{ it.action || 'WAIT' }}</td>
              <td>
                {{ t(`admin.strategy.diagStage.${it.first_divergence_stage}`) }}
                <span v-if="it.reject_code"> ({{ it.reject_code }})</span>
              </td>
              <td>{{ it.position_uids.join(', ') || '—' }}</td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </details>
</template>

<style scoped>
.rt-box {
  grid-column: 1 / -1;
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  padding: .55rem .8rem;
  background: var(--surface-1);
}
.rt-summary { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; cursor: pointer; font-size: .85rem; }
.rt-title { font-weight: 500; }
.rt-muted { margin: .5rem 0 .4rem; font-size: var(--text-xs); color: var(--ds-color-text-description); }
.rt-stages { display: flex; flex-wrap: wrap; gap: .35rem; margin-bottom: .5rem; }
.rt-table-wrap { overflow-x: auto; }
</style>
