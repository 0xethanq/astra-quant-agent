<script setup lang="ts">
import { ref } from 'vue';
import { useApi } from '../../../composables/useApi';
import { useToast } from '../../../composables/useToast';
import { useI18n } from '../../../composables/useI18n';
import { parseRiskOverridesInput, type StrategyVersion } from './workbenchLogic';

const props = defineProps<{ versions: StrategyVersion[]; busy: boolean }>();
const emit = defineEmits<{ saved: [id: string] }>();
const { api } = useApi();
const { t } = useI18n();
const toast = useToast();
const saving = ref(false);
const name = ref('');
const parentVersionId = ref('');
const hypothesis = ref('');
const cadence = ref(0);

const councilEnabled = ref(false);
const promptInstruction = ref('');
const draftRiskOverridesInput = ref('');

function prefill(draft: { name: string; parent: string; hypothesis: string }) {
  name.value = draft.name;
  parentVersionId.value = draft.parent;
  hypothesis.value = draft.hypothesis;
  document.getElementById('strategy-hypothesis')?.focus();
}
defineExpose({ prefill });

async function saveVersion() {
  if (props.busy || saving.value || !name.value.trim()) return;
  saving.value = true;
  try {
    const parsedRisk = parseRiskOverridesInput(draftRiskOverridesInput.value);
    const version = await api('/api/v1/admin/strategy-workbench/versions', {
      method: 'POST',
      body: JSON.stringify({
        name: name.value.trim(),
        mode: 'llm_portfolio_v2',
        schema_version: 'llm_portfolio_v2',
        prompt_instruction: promptInstruction.value.trim() || null,
        counter_4h_policy: 'llm_decides',
        council_enabled: councilEnabled.value,
        cadence_minutes: cadence.value || null,
        exit_policy: 'managed',
        parent_version_id: parentVersionId.value || null,
        hypothesis: hypothesis.value.trim() || null,
        ...(parsedRisk ? { risk_overrides: parsedRisk } : {}),
      }),
    }) as { id: string };
    emit('saved', version.id);
    name.value = '';
    hypothesis.value = '';
    promptInstruction.value = '';
    draftRiskOverridesInput.value = '';
    toast.ok(t('admin.strategy.workbenchSaved'));
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <form class="workshop-fields" @submit.prevent="saveVersion">
    <label class="workshop-field">
      {{ t('admin.strategy.workbenchName') }}
      <input v-model="name" class="field" maxlength="80" required />
    </label>
    <label class="workshop-field">
      {{ t('admin.strategy.workbenchParent') }}
      <select v-model="parentVersionId" class="field" :aria-label="t('admin.strategy.workbenchParent')">
        <option value="">{{ t('admin.strategy.workbenchParentNone') }}</option>
        <option v-for="v in versions" :key="v.id" :value="v.id">
          {{ v.name }} · {{ v.id.slice(0, 8) }}
        </option>
      </select>
    </label>
    <label class="workshop-field">
      {{ t('admin.strategy.workbenchSchedule') }}
      <select v-model.number="cadence" class="field" :aria-label="t('admin.strategy.workbenchSchedule')">
        <option :value="0">{{ t('admin.strategy.workbenchDefault') }}</option>
        <option v-for="minutes in [15, 30, 60, 120, 240]" :key="minutes" :value="minutes">
          {{ t('admin.strategy.workbenchCadence', undefined, { minutes }) }}
        </option>
      </select>
    </label>
    <label class="workshop-field workshop-wide">
      {{ t('admin.strategy.workbenchHypothesis') }}
      <input id="strategy-hypothesis" v-model="hypothesis" class="field" maxlength="500" :placeholder="t('admin.strategy.workbenchHypothesisPlaceholder')" />
    </label>
    <label class="workshop-field workshop-wide">
      {{ t('admin.strategy.workbenchPrompt') }}
      <textarea v-model="promptInstruction" class="field mono" rows="3" maxlength="4000" />
    </label>
    <label class="workshop-field workshop-wide">
      {{ t('admin.strategy.workbenchRiskOverridesJson') }}
      <textarea
        v-model="draftRiskOverridesInput"
        class="field mono"
        rows="2"
        autocomplete="off"
        spellcheck="false"
        :placeholder="t('admin.strategy.workbenchRiskOverridesHint')"
      />
    </label>
    <label class="workshop-wide">
      <input v-model="councilEnabled" type="checkbox" />
      {{ t('admin.strategy.workbenchCouncilEnable') }}
    </label>
    <div class="workshop-actions workshop-wide">
      <button type="submit" class="btn btn-primary" :disabled="busy || saving || !name.trim()">
        {{ t('admin.strategy.workbenchSave') }}
      </button>
    </div>
  </form>
</template>

<style scoped>
.workshop-fields { display:grid; gap:var(--ds-space-4); grid-template-columns:repeat(auto-fit,minmax(min(100%,200px),1fr)); }
.workshop-field { display:grid; min-width:0; gap:var(--ds-space-2); }
.workshop-wide { grid-column:1/-1; }
.field { min-width:0; width:100%; }
</style>
