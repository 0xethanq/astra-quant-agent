<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { Plus, Trash2, Upload } from 'lucide-vue-next';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';
import {
  buildRulesFromDraft,
  deserializeConditions,
  formatRulesSummary,
  type BuiltinFeatureMeta,
  type DraftConditionRow,
  type PackageKind,
  type RuleOp,
  type StoredFactorItem,
  type StrategyRules,
} from './strategyHubLogic';

const props = defineProps<{
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'apply-rules', rules: StrategyRules): void;
  (e: 'export-item', payload: { kind: PackageKind; id: string; name: string }): void;
}>();

const { api } = useApi();
const { t, locale } = useI18n();
const toast = useToast();

const builtinFeatures = ref<BuiltinFeatureMeta[]>([]);
const items = ref<StoredFactorItem[]>([]);
const busy = ref(false);

const editorName = ref('');
const editorDesc = ref('');
const stopAtr = ref(2.5);
const trailAtr = ref(3.0);
const longRows = ref<DraftConditionRow[]>([
  { feature: 'ema21_4h', op: '>', valueType: 'feature', numericValue: '0', featureValue: 'ema55_4h' },
]);
const shortRows = ref<DraftConditionRow[]>([]);

const OPS: RuleOp[] = ['>', '>=', '<', '<='];

function featureLabel(feat: BuiltinFeatureMeta): string {
  return locale.value.startsWith('zh') ? `${feat.label_zh} (${feat.id})` : `${feat.label_en} (${feat.id})`;
}

async function loadFactors() {
  try {
    const res = await api('/api/v1/admin/strategy-hub/factors') as {
      builtin_features: BuiltinFeatureMeta[];
      items: StoredFactorItem[];
    };
    builtinFeatures.value = res.builtin_features || [];
    items.value = res.items || [];
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  }
}

function addCondition(side: 'long' | 'short') {
  const row: DraftConditionRow = {
    feature: 'rsi_4h',
    op: side === 'long' ? '<=' : '>=',
    valueType: 'number',
    numericValue: side === 'long' ? '45' : '55',
    featureValue: 'ema55_4h',
  };
  if (side === 'long') longRows.value.push(row);
  else shortRows.value.push(row);
}

function removeCondition(side: 'long' | 'short', idx: number) {
  if (side === 'long') longRows.value.splice(idx, 1);
  else shortRows.value.splice(idx, 1);
}

function loadItemIntoEditor(item: StoredFactorItem) {
  editorName.value = item.name;
  editorDesc.value = item.description || '';
  if (item.kind === 'factor_set' && item.payload?.rules) {
    const r = item.payload.rules as StrategyRules;
    longRows.value = deserializeConditions(r.long);
    shortRows.value = deserializeConditions(r.short);
    stopAtr.value = Number(r.stop_atr ?? 2.5);
    trailAtr.value = Number(r.trail_atr ?? 3.0);
  } else if (item.kind === 'factor' && Array.isArray(item.payload?.conditions)) {
    const rows = deserializeConditions(item.payload.conditions);
    if (item.payload.direction === 'short') {
      shortRows.value = [...shortRows.value, ...rows];
    } else {
      longRows.value = [...longRows.value, ...rows];
    }
  }
}

function applyItemToDraft(item: StoredFactorItem) {
  if (item.kind === 'factor_set' && item.payload?.rules) {
    emit('apply-rules', item.payload.rules as StrategyRules);
    toast.ok(t('admin.strategy.factorAppliedToast'));
    return;
  }
  loadItemIntoEditor(item);
  applyEditorToDraft();
}

function applyEditorToDraft() {
  const rules = buildRulesFromDraft(longRows.value, shortRows.value, stopAtr.value, trailAtr.value);
  if (!rules) return;
  emit('apply-rules', rules);
  toast.ok(t('admin.strategy.factorAppliedToast'));
}

async function saveFactorSet() {
  if (!props.isSuperadmin || !editorName.value.trim()) return;
  const rules = buildRulesFromDraft(longRows.value, shortRows.value, stopAtr.value, trailAtr.value);
  if (!rules) return;
  busy.value = true;
  try {
    await api('/api/v1/admin/strategy-hub/factors', {
      method: 'POST',
      body: JSON.stringify({
        kind: 'factor_set',
        payload: {
          name: editorName.value.trim(),
          description: editorDesc.value.trim(),
          rules,
        },
      }),
    });
    editorName.value = '';
    editorDesc.value = '';
    await loadFactors();
    toast.ok(t('admin.strategy.factorSavedToast'));
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    busy.value = false;
  }
}

async function removeItem(itemId: string) {
  if (!props.isSuperadmin) return;
  busy.value = true;
  try {
    await api(`/api/v1/admin/strategy-hub/factors/${encodeURIComponent(itemId)}`, { method: 'DELETE' });
    await loadFactors();
    toast.ok(t('admin.strategy.factorDeletedToast'));
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    busy.value = false;
  }
}

onMounted(loadFactors);

defineExpose({ reload: loadFactors });
</script>

<template>
  <section class="card factor-panel">
    <div>
      <h2>{{ t('admin.strategy.factorPanelTitle') }}</h2>
      <p class="factor-muted">{{ t('admin.strategy.factorPanelDesc') }}</p>
    </div>

    <div class="factor-section">
      <h3 class="factor-sub">{{ t('admin.strategy.factorSavedListTitle') }}</h3>
      <div v-if="items.length" class="factor-list">
        <div v-for="item in items" :key="item.id" class="factor-card">
          <div class="factor-card-main">
            <div class="factor-card-title">
              <strong>{{ item.name }}</strong>
              <span class="badge mono">{{ t(`admin.strategy.hubKind.${item.kind}`) }}</span>
              <span v-if="item.kind === 'factor_set' && item.payload?.rules" class="badge mono">
                {{ formatRulesSummary(item.payload.rules) }}
              </span>
            </div>
            <p v-if="item.description" class="factor-muted">{{ item.description }}</p>
          </div>
          <div class="factor-card-actions">
            <button type="button" class="btn btn-primary btn-sm" @click="applyItemToDraft(item)">
              {{ t('admin.strategy.factorApplyToDraft') }}
            </button>
            <button type="button" class="btn btn-ghost btn-sm" @click="loadItemIntoEditor(item)">
              {{ t('admin.strategy.factorLoadIntoEditor') }}
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              @click="emit('export-item', { kind: item.kind, id: item.id, name: item.name })"
            >
              <Upload :size="13" />
              <span>{{ t('admin.strategy.hubExportBtn') }}</span>
            </button>
            <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="removeItem(item.id)">
              <Trash2 :size="13" />
              <span>{{ t('admin.strategy.factorDeleteBtn') }}</span>
            </button>
          </div>
        </div>
      </div>
      <p v-else class="factor-muted">{{ t('admin.strategy.factorSavedEmpty') }}</p>
    </div>

    <div v-if="isSuperadmin" class="factor-section factor-editor">
      <h3 class="factor-sub">{{ t('admin.strategy.factorEditorTitle') }}</h3>
      <div class="factor-meta-row">
        <label class="factor-field">
          <span>{{ t('admin.strategy.factorNameLabel') }}</span>
          <input v-model="editorName" class="field" maxlength="80" placeholder="EMA21/55 Trend + RSI Reset" />
        </label>
        <label class="factor-field">
          <span>{{ t('admin.strategy.factorDescLabel') }}</span>
          <input v-model="editorDesc" class="field" maxlength="240" />
        </label>
        <label class="factor-field">
          <span>{{ t('admin.strategy.factorStopAtr') }}</span>
          <input v-model.number="stopAtr" type="number" step="0.1" min="1" max="5" class="field mono" />
        </label>
        <label class="factor-field">
          <span>{{ t('admin.strategy.factorTrailAtr') }}</span>
          <input v-model.number="trailAtr" type="number" step="0.1" min="1" max="6" class="field mono" />
        </label>
      </div>

      <div class="factor-side-grid">
        <div class="factor-side-box">
          <div class="factor-side-head">
            <strong>{{ t('admin.strategy.factorLongTitle') }}</strong>
            <button type="button" class="btn btn-ghost btn-sm" @click="addCondition('long')">
              <Plus :size="13" />
              <span>{{ t('admin.strategy.factorAddCondition') }}</span>
            </button>
          </div>
          <div v-for="(row, idx) in longRows" :key="`long-${idx}`" class="factor-cond-row">
            <select v-model="row.feature" class="field mono">
              <option v-for="feat in builtinFeatures" :key="feat.id" :value="feat.id">
                {{ featureLabel(feat) }}
              </option>
            </select>
            <select v-model="row.op" class="field mono factor-op">
              <option v-for="op in OPS" :key="op" :value="op">{{ op }}</option>
            </select>
            <select v-model="row.valueType" class="field factor-type">
              <option value="number">{{ t('admin.strategy.factorValTypeNum') }}</option>
              <option value="feature">{{ t('admin.strategy.factorValTypeFeat') }}</option>
            </select>
            <input v-if="row.valueType === 'number'" v-model="row.numericValue" type="number" step="any" class="field mono factor-val" />
            <select v-else v-model="row.featureValue" class="field mono factor-val">
              <option v-for="feat in builtinFeatures" :key="feat.id" :value="feat.id">
                {{ featureLabel(feat) }}
              </option>
            </select>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              :aria-label="t('admin.strategy.factorDeleteBtn')"
              @click="removeCondition('long', idx)"
            >
              <Trash2 :size="13" />
            </button>
          </div>
        </div>

        <div class="factor-side-box">
          <div class="factor-side-head">
            <strong>{{ t('admin.strategy.factorShortTitle') }}</strong>
            <button type="button" class="btn btn-ghost btn-sm" @click="addCondition('short')">
              <Plus :size="13" />
              <span>{{ t('admin.strategy.factorAddCondition') }}</span>
            </button>
          </div>
          <div v-for="(row, idx) in shortRows" :key="`short-${idx}`" class="factor-cond-row">
            <select v-model="row.feature" class="field mono">
              <option v-for="feat in builtinFeatures" :key="feat.id" :value="feat.id">
                {{ featureLabel(feat) }}
              </option>
            </select>
            <select v-model="row.op" class="field mono factor-op">
              <option v-for="op in OPS" :key="op" :value="op">{{ op }}</option>
            </select>
            <select v-model="row.valueType" class="field factor-type">
              <option value="number">{{ t('admin.strategy.factorValTypeNum') }}</option>
              <option value="feature">{{ t('admin.strategy.factorValTypeFeat') }}</option>
            </select>
            <input v-if="row.valueType === 'number'" v-model="row.numericValue" type="number" step="any" class="field mono factor-val" />
            <select v-else v-model="row.featureValue" class="field mono factor-val">
              <option v-for="feat in builtinFeatures" :key="feat.id" :value="feat.id">
                {{ featureLabel(feat) }}
              </option>
            </select>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              :aria-label="t('admin.strategy.factorDeleteBtn')"
              @click="removeCondition('short', idx)"
            >
              <Trash2 :size="13" />
            </button>
          </div>
        </div>
      </div>

      <div class="factor-card-actions">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="busy || !editorName.trim() || (!longRows.length && !shortRows.length)"
          @click="saveFactorSet"
        >
          {{ t('admin.strategy.factorSaveBtn') }}
        </button>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="!longRows.length && !shortRows.length"
          @click="applyEditorToDraft"
        >
          {{ t('admin.strategy.factorApplyToDraft') }}
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.factor-panel,
.factor-section,
.factor-list,
.factor-editor {
  display: grid;
  gap: var(--ds-space-3);
}
.factor-panel {
  padding: var(--ds-space-4);
}
.factor-sub {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: 600;
}
.factor-muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.factor-card {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}
.factor-card-main {
  display: grid;
  gap: 4px;
}
.factor-card-title,
.factor-card-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  align-items: center;
}
.factor-meta-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--ds-space-2);
}
.factor-field {
  display: grid;
  gap: 4px;
  font-size: var(--text-xs);
}
.factor-side-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
  gap: var(--ds-space-3);
}
.factor-side-box {
  display: grid;
  gap: var(--sp-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.factor-side-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
}
.factor-cond-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  align-items: center;
}
.factor-op {
  width: 72px;
}
.factor-type {
  width: 96px;
}
.factor-val {
  min-width: 120px;
  flex: 1;
}
</style>
