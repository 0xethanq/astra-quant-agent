<script setup lang="ts">
import { ref, watch } from 'vue';
import { useI18n } from '../../../composables/useI18n';
import type { StrategyVersion } from './workbenchLogic';

export interface CloneSubmitPayload {
  parent_version_id: string;
  name: string;
  hypothesis: string | null;
  cadence_minutes?: number;
  entry_policy?: string;
  exit_policy?: string;
  veto_mode?: string;
  position_handoff?: string;
}

const props = defineProps<{
  open: boolean;
  parent: StrategyVersion;
  busy: boolean;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'submit', payload: CloneSubmitPayload): void;
}>();

const { t } = useI18n();
const name = ref('');
const hypothesis = ref('');
const cadenceOverride = ref<string>('');
const entryOverride = ref<string>('');
const exitOverride = ref<string>('');
const vetoOverride = ref<string>('');
const handoffOverride = ref<string>('');

watch(
  [() => props.open, () => props.parent?.id],
  ([isOpen]) => {
    if (isOpen && props.parent) {
      name.value = `${props.parent.name.slice(0, 68)} · Copy`;
      hypothesis.value = props.parent.hypothesis || '';
      cadenceOverride.value = '';
      entryOverride.value = '';
      exitOverride.value = '';
      vetoOverride.value = '';
      handoffOverride.value = '';
    }
  },
  { immediate: true },
);

function onSubmit() {
  if (!name.value.trim()) return;
  const payload: CloneSubmitPayload = {
    parent_version_id: props.parent.id,
    name: name.value.trim(),
    hypothesis: hypothesis.value.trim() || null,
  };
  if (cadenceOverride.value) payload.cadence_minutes = Number(cadenceOverride.value);
  if (entryOverride.value) payload.entry_policy = entryOverride.value;
  if (exitOverride.value) payload.exit_policy = exitOverride.value;
  if (vetoOverride.value) payload.veto_mode = vetoOverride.value;
  if (handoffOverride.value) payload.position_handoff = handoffOverride.value;
  emit('submit', payload);
}
</script>

<template>
  <form v-if="open" class="clone-card" @submit.prevent="onSubmit">
    <div class="clone-wide">
      <strong>{{ t('admin.strategy.cloneVersionTitle') }} · {{ parent.name }}</strong>
      <p class="clone-muted">{{ t('admin.strategy.cloneVersionHint') }} {{ t('admin.strategy.cloneSingleFactorHint') }}</p>
    </div>

    <label class="clone-field">
      {{ t('admin.strategy.workbenchName') }}
      <input v-model="name" class="field" maxlength="80" required />
    </label>
    <label class="clone-field">
      {{ t('admin.strategy.workbenchHypothesis') }}
      <input v-model="hypothesis" class="field" maxlength="500" />
    </label>

    <label class="clone-field">
      {{ t('admin.strategy.cloneOverrideCadence') }}
      <select v-model="cadenceOverride" class="field" :aria-label="t('admin.strategy.cloneOverrideCadence')">
        <option value="">{{ t('admin.strategy.cloneKeepParent') }} ({{ parent.cadence_minutes }}m)</option>
        <option v-for="m in [15, 30, 60, 120, 240]" :key="m" :value="String(m)">{{ m }}m</option>
      </select>
    </label>
    <label class="clone-field">
      {{ t('admin.strategy.cloneOverrideEntry') }}
      <select v-model="entryOverride" class="field" :aria-label="t('admin.strategy.cloneOverrideEntry')">
        <option value="">{{ t('admin.strategy.cloneKeepParent') }} ({{ parent.entry_policy || 'original' }})</option>
        <option value="original">original</option>
        <option value="trend_guard_v1">trend_guard_v1</option>
        <option value="dual_enhanced_v1">dual_enhanced_v1</option>
      </select>
    </label>
    <label class="clone-field">
      {{ t('admin.strategy.cloneOverrideExit') }}
      <select v-model="exitOverride" class="field" :aria-label="t('admin.strategy.cloneOverrideExit')">
        <option value="">{{ t('admin.strategy.cloneKeepParent') }} ({{ parent.exit_policy }})</option>
        <option value="chandelier">chandelier</option>
        <option value="managed">managed</option>
      </select>
    </label>
    <label v-if="parent.mode === 'candidate_portfolio_v3'" class="clone-field">
      {{ t('admin.strategy.cloneOverrideVeto') }}
      <select v-model="vetoOverride" class="field" :aria-label="t('admin.strategy.cloneOverrideVeto')">
        <option value="">{{ t('admin.strategy.cloneKeepParent') }} ({{ parent.veto_mode || 'llm_veto' }})</option>
        <option value="llm_veto">llm_veto</option>
        <option value="council_veto">council_veto</option>
        <option value="deterministic">deterministic</option>
      </select>
    </label>
    <label class="clone-field">
      {{ t('admin.strategy.cloneOverrideHandoff') }}
      <select v-model="handoffOverride" class="field" :aria-label="t('admin.strategy.cloneOverrideHandoff')">
        <option value="">{{ t('admin.strategy.cloneKeepParent') }}</option>
        <option value="isolate_legacy">isolate_legacy</option>
        <option value="adopt_existing">adopt_existing</option>
      </select>
    </label>

    <div class="clone-actions clone-wide">
      <button type="submit" class="btn btn-primary btn-sm" :disabled="busy || !name.trim()">
        {{ t('admin.strategy.cloneVersionBtn') }}
      </button>
      <button type="button" class="btn btn-ghost btn-sm" @click="emit('close')">
        {{ t('common.cancel') }}
      </button>
    </div>
  </form>
</template>

<style scoped>
.clone-card {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr));
  gap: var(--ds-space-3);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}
.clone-wide { grid-column: 1 / -1; }
.clone-field { display: grid; gap: .3rem; font-size: .85rem; }
.clone-actions { display: flex; flex-wrap: wrap; gap: .5rem; }
.clone-muted { margin: .25rem 0 0; font-size: var(--text-xs); color: var(--ds-color-text-description); }
</style>
