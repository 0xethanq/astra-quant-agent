<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';
import type { EffectiveSettingsPayload } from './workbenchLogic';

defineProps<{
  versionId: string;
  effectiveSettings: EffectiveSettingsPayload | null;
  loading: boolean;
}>();

const emit = defineEmits<{ (e: 'load'): void }>();
const { t } = useI18n();
</script>

<template>
  <details class="eff-box">
    <summary>{{ t('admin.strategy.effectiveSettingsTitle') }} · {{ versionId.slice(0, 8) }}</summary>
    <div class="eff-actions">
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="emit('load')">
        {{ t('admin.strategy.effectiveSettingsLoad') }}
      </button>
    </div>
    <div v-if="effectiveSettings" class="eff-table-wrap">
      <p class="eff-muted mono">
        cadence={{ effectiveSettings.execution_profile.cadence_minutes }}m ·
        entry={{ effectiveSettings.execution_profile.entry_policy }} ·
        exit={{ effectiveSettings.execution_profile.exit_policy }} ·
        veto={{ effectiveSettings.execution_profile.veto_mode }} ·
        handoff={{ effectiveSettings.execution_profile.position_handoff }}
      </p>
      <table class="table mono num" :aria-label="t('admin.strategy.effectiveSettingsTitle')">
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
          <tr v-for="row in effectiveSettings.risk_rows" :key="row.key">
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
    </div>
  </details>
</template>

<style scoped>
.eff-box { grid-column: 1 / -1; }
.eff-actions { display: flex; flex-wrap: wrap; gap: .5rem; margin: .45rem 0; }
.eff-table-wrap { overflow-x: auto; }
.eff-muted { margin: 0 0 .4rem; font-size: var(--text-xs); color: var(--ds-color-text-description); }
</style>
