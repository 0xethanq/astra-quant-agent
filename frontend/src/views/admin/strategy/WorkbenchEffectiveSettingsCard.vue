<script setup lang="ts">
import { computed, ref } from 'vue';
import { useI18n } from '../../../composables/useI18n';
import type { EffectiveSettingsPayload } from './workbenchLogic';

const props = defineProps<{
  versionId: string;
  effectiveSettings: EffectiveSettingsPayload | null;
  loading: boolean;
}>();

const emit = defineEmits<{ (e: 'load'): void }>();
const { t } = useI18n();
const onlyDiffs = ref(false);

const filteredRows = computed(() => {
  const rows = props.effectiveSettings?.risk_rows || [];
  if (!onlyDiffs.value) return rows;
  return rows.filter(
    (r) => r.account_override !== null || r.suite_proposed !== null || r.source !== 'local_baseline',
  );
});

const enforcedRows = computed(() =>
  filteredRows.value.filter((r) => (r.enforcement || 'enforced') !== 'advisory'),
);
const advisoryRows = computed(() =>
  filteredRows.value.filter((r) => r.enforcement === 'advisory'),
);

function handoffText(mode?: string) {
  const code = String(mode || '').trim();
  if (!code) return '—';
  const key = `admin.strategy.handoffLabel.${code}`;
  const label = t(key);
  return label === key ? code : label;
}
</script>

<template>
  <details class="eff-box">
    <summary>{{ t('admin.strategy.effectiveSettingsTitle') }} · {{ versionId.slice(0, 8) }}</summary>
    <div class="eff-actions">
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="emit('load')">
        {{ t('admin.strategy.effectiveSettingsLoad') }}
      </button>
      <label v-if="effectiveSettings" class="eff-check">
        <input v-model="onlyDiffs" type="checkbox" />
        <span>{{ t('admin.strategy.effectiveOnlyDiffs') }}</span>
      </label>
      <template v-if="effectiveSettings?.summary">
        <span class="badge badge-up mono">
          {{ t('admin.strategy.effectiveEnforcedBadge', undefined, { count: effectiveSettings.summary.enforced_count }) }}
        </span>
        <span class="badge mono">
          {{ t('admin.strategy.effectiveAdvisoryBadge', undefined, { count: effectiveSettings.summary.advisory_count }) }}
        </span>
      </template>
    </div>
    <div v-if="effectiveSettings" class="eff-table-wrap">
      <p class="eff-muted">
        {{ t('admin.strategy.effectiveProfileSummary', undefined, {
          cadence: effectiveSettings.execution_profile.cadence_minutes,
          handoff: handoffText(effectiveSettings.execution_profile.position_handoff),
          routing: effectiveSettings.execution_profile.routing,
        }) }}
        <template v-if="effectiveSettings.execution_profile.council_enabled"> · {{ t('admin.strategy.effectiveCouncilOn') }}</template>
      </p>

      <h4 class="eff-subhead">{{ t('admin.strategy.effectiveEnforcedTitle') }}</h4>
      <table class="table mono num" :aria-label="t('admin.strategy.effectiveEnforcedTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.strategy.effectiveKeyCol') }}</th>
            <th scope="col">{{ t('admin.strategy.effectiveLocalCapCol') }}</th>
            <th scope="col">{{ t('admin.strategy.effectiveAcctOverrideCol') }}</th>
            <th scope="col">{{ t('admin.strategy.effectiveSuiteProposedCol') }}</th>
            <th scope="col">{{ t('admin.strategy.effectiveFinalCol') }}</th>
            <th scope="col">{{ t('admin.strategy.effectiveSourceCol') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in enforcedRows" :key="row.key">
            <td>{{ row.key }}</td>
            <td>{{ row.local_cap }}</td>
            <td>{{ row.account_override ?? '—' }}</td>
            <td>{{ row.suite_proposed ?? '—' }}</td>
            <td>
              <strong>{{ row.effective_value }}</strong>
              <small v-if="row.zero_semantics !== 'value'"> ({{ row.zero_semantics }})</small>
            </td>
            <td>{{ row.source }}</td>
          </tr>
          <tr v-if="!enforcedRows.length">
            <td colspan="6" class="eff-muted">{{ t('admin.strategy.effectiveNoDiffs') }}</td>
          </tr>
        </tbody>
      </table>

      <details v-if="advisoryRows.length" class="eff-advisory">
        <summary>{{ t('admin.strategy.effectiveAdvisoryTitle') }} ({{ advisoryRows.length }})</summary>
        <p class="eff-muted">{{ t('admin.strategy.riskAdvisoryDesc') }}</p>
        <table class="table mono num" :aria-label="t('admin.strategy.effectiveAdvisoryTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.effectiveKeyCol') }}</th>
              <th scope="col">{{ t('admin.strategy.effectiveLocalCapCol') }}</th>
              <th scope="col">{{ t('admin.strategy.effectiveAcctOverrideCol') }}</th>
              <th scope="col">{{ t('admin.strategy.effectiveSuiteProposedCol') }}</th>
              <th scope="col">{{ t('admin.strategy.effectiveFinalCol') }}</th>
              <th scope="col">{{ t('admin.strategy.effectiveSourceCol') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in advisoryRows" :key="row.key">
              <td>{{ row.key }}</td>
              <td>{{ row.local_cap }}</td>
              <td>{{ row.account_override ?? '—' }}</td>
              <td>{{ row.suite_proposed ?? '—' }}</td>
              <td>
                <strong>{{ row.effective_value }}</strong>
                <small v-if="row.zero_semantics !== 'value'"> ({{ row.zero_semantics }})</small>
              </td>
              <td>{{ row.source }}</td>
            </tr>
          </tbody>
        </table>
      </details>
    </div>
  </details>
</template>

<style scoped>
.eff-box {
  grid-column: 1 / -1;
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  padding: .55rem .8rem;
  background: var(--surface-1);
}
.eff-box > summary { cursor: pointer; font-size: .85rem; font-weight: 500; }
.eff-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; margin: .5rem 0 .45rem; }
.eff-check { display: inline-flex; align-items: center; gap: .3rem; font-size: var(--text-xs); }
.eff-table-wrap { overflow-x: auto; display: grid; gap: .55rem; }
.eff-subhead { margin: 0; font-size: var(--text-xs); font-weight: 600; color: var(--ds-color-text-primary); }
.eff-advisory { margin-top: .35rem; padding-top: .35rem; border-top: 1px dashed var(--ds-color-border-subtle); }
.eff-muted { margin: 0 0 .35rem; font-size: var(--text-xs); color: var(--ds-color-text-description); }
</style>
