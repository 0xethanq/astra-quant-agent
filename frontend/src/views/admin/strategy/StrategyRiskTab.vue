<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue';
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronUp, Loader2, Save, ShieldCheck, Sparkles } from 'lucide-vue-next';
import ConfidenceTierPreview from './ConfidenceTierPreview.vue';
import BaseSegmented from '../../../components/base/BaseSegmented.vue';
import BaseSwitch from '../../../components/base/BaseSwitch.vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';

const props = defineProps<{
  state: Record<string, any> | null;
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'refresh'): void;
}>();

const { api } = useApi();
const { t, isEn } = useI18n();
const toast = useToast();

const formValues = reactive<Record<string, number | boolean>>({});
const confirmPhrase = ref('');
const previewResult = ref<any>(null);
const previewError = ref('');
const previewing = ref(false);
const saving = ref(false);
const applyingSuiteId = ref('');
const pendingSuiteConfirm = ref<{
  id: string;
  name: string;
  phrase: string;
  items: Array<{ key: string; label: string; value: number; threshold: number }>;
} | null>(null);
const suiteConfirmPhrase = ref('');
const switchingOrderMode = ref(false);
const togglingScaleOut = ref(false);
const lastSnapshotHash = ref('');

let previewSequence = 0;
let previewTimer: ReturnType<typeof setTimeout> | null = null;

const riskState = computed(() => props.state?.risk || {});
const schema = computed(() => riskState.value?.schema || { groups: [], params: [], high_risk_phrase: 'HIGH RISK' });
const suites = computed<any[]>(() => riskState.value?.suites || []);
const activeSuiteId = computed(() => String(riskState.value?.active_suite_id || 'custom'));
const activeSuiteLabel = computed(() => {
  const hit = suites.value.find((s: any) => s.id === activeSuiteId.value);
  if (hit) return isEn.value ? (hit.label_en || hit.name || hit.id) : (hit.label || hit.name || hit.id);
  return activeSuiteId.value === 'custom' ? t('admin.strategy.riskSuiteCustom') : activeSuiteId.value;
});
const currentOrderMode = computed(() => String(riskState.value?.order_mode || 'limit'));

const orderModeOptions = computed(() => [
  { value: 'limit', label: t('admin.strategy.riskOrderLimit') },
  { value: 'market', label: t('admin.strategy.riskOrderMarket') },
  { value: 'smart', label: t('admin.strategy.riskOrderSmart') },
]);

const isScaleOutEnabled = computed(() => Boolean(formValues.ASTRA_SCALE_OUT_ENABLED ?? riskState.value?.values?.ASTRA_SCALE_OUT_ENABLED));
const changedValues = computed(() => Object.fromEntries(
  Object.entries(formValues).filter(([key, value]) => value !== riskState.value?.values?.[key]),
));

const activeAudit = computed(() => previewResult.value?.risk_audit || riskState.value?.risk_audit || {});
const isAiOnlyMode = computed(() => (
  schema.value?.execution_model === 'ai_only' || activeAudit.value?.execution_model === 'ai_only'
));
const macroEntryConfidence = computed(() => (
  previewResult.value?.valid ? previewResult.value.macro_counter_entry_confidence
    : riskState.value?.macro_counter_entry_confidence
));
const tierPlan = computed(() => previewResult.value?.confidence_tier_plan ?? riskState.value?.confidence_tier_plan ?? []);
const showAdvancedGroups = ref(false);
const showAdvisoryParams = ref(false);
const enforcedGroups = computed<any[]>(() => (
  (schema.value?.groups || []).filter((g: any) => groupedParams(g.id).length > 0)
));
const primaryGroups = computed<any[]>(() => {
  const all = enforcedGroups.value;
  return all.length > 1 ? all.slice(0, 1) : all;
});
const advancedGroups = computed<any[]>(() => {
  const all = enforcedGroups.value;
  return all.length > 1 ? all.slice(1) : [];
});
const advisoryParams = computed<any[]>(() => (
  (schema.value?.params || []).filter((p: any) => p.enforcement === 'advisory' && p.type !== 'bool')
));
const requiresHighRiskPhrase = computed(() => Boolean(previewResult.value?.high_risk));
const expectedPhrase = computed(() => String(previewResult.value?.high_risk_phrase || schema.value?.high_risk_phrase || 'HIGH RISK'));

const isPhraseInvalid = computed(() => {
  const v = confirmPhrase.value.trim();
  if (!v || !requiresHighRiskPhrase.value) return false;
  return v.toUpperCase() !== expectedPhrase.value.toUpperCase();
});

const isSuitePhraseInvalid = computed(() => {
  const pending = pendingSuiteConfirm.value;
  const v = suiteConfirmPhrase.value.trim();
  if (!pending || !v) return false;
  return v.toUpperCase() !== pending.phrase.toUpperCase();
});

const canConfirmSuite = computed(() => {
  const pending = pendingSuiteConfirm.value;
  if (!pending || !props.isSuperadmin || Boolean(applyingSuiteId.value)) return false;
  return suiteConfirmPhrase.value.trim().toUpperCase() === pending.phrase.toUpperCase();
});

function suiteIsHighRisk(suite: any): boolean {
  const vals = suite?.values || {};
  const params = schema.value?.params || [];
  return params.some((p: any) => {
    const threshold = p?.high_risk_at;
    if (threshold == null || vals[p.key] === undefined) return false;
    return Number(vals[p.key]) >= Number(threshold);
  });
}

function formatHighRiskVal(key: string, val: number): string {
  return key.includes('RATIO') ? `${Number((val * 100).toFixed(2))}%` : `${val}`;
}

const canSave = computed(() => {
  if (!props.isSuperadmin || saving.value || previewing.value || !Object.keys(changedValues.value).length) return false;
  if (previewError.value || !previewResult.value || previewResult.value.valid === false) return false;
  if (requiresHighRiskPhrase.value) {
    return confirmPhrase.value.trim().toUpperCase() === expectedPhrase.value.toUpperCase();
  }
  return true;
});

watch(
  () => riskState.value?.values,
  (vals) => {
    if (!vals || typeof vals !== 'object') return;
    for (const key of Object.keys(formValues)) delete formValues[key];
    for (const [k, v] of Object.entries(vals)) {
      formValues[k] = v as number | boolean;
    }
    previewSequence++;
    if (previewTimer) clearTimeout(previewTimer);
    previewing.value = false;
    previewResult.value = null;
    previewError.value = '';
    confirmPhrase.value = '';
  },
  { immediate: true },
);

function groupedParams(groupId: string): any[] {
  return (schema.value?.params || []).filter(
    (p: any) => p.group === groupId && p.type !== 'bool' && (!isAiOnlyMode.value || p.enforcement !== 'advisory'),
  );
}

function displayValue(param: any): number {
  const raw = Number(formValues[param.key] ?? 0);
  const scale = Number(param.display_scale || 1);
  return Number((raw * scale).toFixed(4));
}

function updateDisplayValue(param: any, rawInput: string) {
  const num = Number(rawInput);
  if (!Number.isFinite(num)) return;
  const scale = Number(param.display_scale || 1);
  formValues[param.key] = param.type === 'int' ? Math.round(num / scale) : Number((num / scale).toFixed(6));
  schedulePreview();
}

function schedulePreview() {
  if (previewTimer) clearTimeout(previewTimer);
  const sequence = ++previewSequence;
  previewError.value = '';
  previewing.value = true;
  previewTimer = setTimeout(() => {
    previewTimer = null;
    void runPreview(sequence);
  }, 260);
}

onBeforeUnmount(() => {
  if (previewTimer) {
    clearTimeout(previewTimer);
    previewTimer = null;
  }
});

async function runPreview(sequence: number) {
  try {
    const result = await api('/api/v1/admin/control-plane/risk/preview', {
      method: 'POST',
      body: JSON.stringify({ values: changedValues.value }),
    });
    if (sequence === previewSequence) {
      previewResult.value = result;
      previewError.value = '';
    }
  } catch (e: any) {
    if (sequence === previewSequence) {
      previewResult.value = null;
      previewError.value = e?.message || t('common.networkRetry');
    }
  } finally {
    if (sequence === previewSequence) previewing.value = false;
  }
}

async function commitApplySuite(suiteId: string, confirmation = '') {
  if (!props.isSuperadmin || applyingSuiteId.value) return;
  applyingSuiteId.value = suiteId;
  try {
    const res = await api('/api/v1/admin/control-plane/risk/save', {
      method: 'POST',
      body: JSON.stringify({
        suite_id: suiteId,
        values: {},
        confirmation,
        auto_snapshot: true,
        note: `Apply suite ${suiteId}`,
      }),
    });
    lastSnapshotHash.value = String(res?.snapshot_hash || '');
    pendingSuiteConfirm.value = null;
    suiteConfirmPhrase.value = '';
    toast.ok(t('admin.strategy.riskSuiteApplied'));
    emit('refresh');
  } catch (e: any) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    applyingSuiteId.value = '';
  }
}

async function applySuite(suiteId: string) {
  if (!props.isSuperadmin || applyingSuiteId.value) return;
  applyingSuiteId.value = suiteId;
  try {
    const preview = await api('/api/v1/admin/control-plane/risk/preview', {
      method: 'POST',
      body: JSON.stringify({ suite_id: suiteId, values: {} }),
    });
    const highRiskItems = Array.isArray(preview?.high_risk) ? preview.high_risk : [];
    if (highRiskItems.length > 0) {
      const targetSuite = suites.value.find((s: any) => s.id === suiteId);
      const displayName = isEn.value
        ? String(targetSuite?.label_en || targetSuite?.name || suiteId)
        : String(targetSuite?.label || targetSuite?.name || suiteId);
      pendingSuiteConfirm.value = {
        id: suiteId,
        name: displayName,
        phrase: String(preview?.high_risk_phrase || schema.value?.high_risk_phrase || 'HIGH RISK'),
        items: highRiskItems,
      };
      suiteConfirmPhrase.value = '';
      return;
    }
  } catch (e: any) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: e.message || 'error' }));
    return;
  } finally {
    applyingSuiteId.value = '';
  }
  await commitApplySuite(suiteId);
}

async function confirmPendingSuite() {
  const pending = pendingSuiteConfirm.value;
  if (!pending || !canConfirmSuite.value) return;
  await commitApplySuite(pending.id, suiteConfirmPhrase.value.trim());
}

function cancelPendingSuite() {
  pendingSuiteConfirm.value = null;
  suiteConfirmPhrase.value = '';
}

async function handleOrderModeChange(mode: string) {
  if (!props.isSuperadmin || switchingOrderMode.value || mode === currentOrderMode.value) return;
  switchingOrderMode.value = true;
  try {
    const res = await api('/api/v1/admin/control-plane/order-mode', {
      method: 'PUT',
      body: JSON.stringify({ order_mode: mode, auto_snapshot: true }),
    });
    lastSnapshotHash.value = String(res?.snapshot_hash || '');
    toast.ok(t('admin.strategy.savedToast'));
    emit('refresh');
  } catch (e: any) {
    toast.err(t('admin.strategy.saveFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    switchingOrderMode.value = false;
  }
}

async function toggleScaleOut(enabled: boolean) {
  if (!props.isSuperadmin || togglingScaleOut.value) return;
  togglingScaleOut.value = true;
  try {
    const res = await api('/api/v1/admin/control-plane/quick-toggle', {
      method: 'POST',
      body: JSON.stringify({ target: 'scale_out_enabled', enabled, auto_snapshot: true }),
    });
    formValues.ASTRA_SCALE_OUT_ENABLED = enabled;
    lastSnapshotHash.value = String(res?.snapshot_hash || '');
    toast.ok(t('admin.strategy.savedToast'));
    emit('refresh');
  } catch (e: any) {
    toast.err(t('admin.strategy.saveFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    togglingScaleOut.value = false;
  }
}

async function saveRisk() {
  if (!canSave.value) return;
  saving.value = true;
  try {
    const res = await api('/api/v1/admin/control-plane/risk/save', {
      method: 'POST',
      body: JSON.stringify({
        values: changedValues.value,
        confirmation: confirmPhrase.value.trim(),
        auto_snapshot: true,
      }),
    });
    lastSnapshotHash.value = String(res?.snapshot_hash || '');
    confirmPhrase.value = '';
    previewResult.value = null;
    toast.ok(t('admin.strategy.savedToast'));
    emit('refresh');
  } catch (e: any) {
    toast.err(t('admin.strategy.saveFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <div class="st-tab-stack">
    <!-- Preset Suites -->
    <section class="card">
      <header class="card-head">
        <div>
          <h2 class="card-title">{{ t('admin.strategy.riskPresetsTitle') }}</h2>
          <p class="card-sub">{{ t('admin.strategy.riskPresetsDesc') }}</p>
        </div>
        <span class="badge" :title="activeSuiteId">{{ activeSuiteLabel }}</span>
      </header>
      <div class="wb-panel-body">
        <div class="st-suite-grid">
          <div
            v-for="s in suites"
            :key="s.id"
            class="st-suite-card"
            :class="{ 'is-active': activeSuiteId === s.id }"
          >
            <div class="st-suite-top">
              <strong :title="s.id">{{ isEn ? (s.label_en || s.name || s.id) : (s.label || s.name || s.id) }}</strong>
              <span v-if="suiteIsHighRisk(s)" class="st-suite-badges">
                <span class="badge badge-down">{{ t('admin.strategy.riskSuiteHighRiskBadge') }}</span>
              </span>
            </div>
            <p class="st-muted">{{ isEn ? (s.desc_en || s.description || '') : (s.desc || s.description || '') }}</p>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="!isSuperadmin || applyingSuiteId === s.id"
              @click="applySuite(s.id)"
            >
              <Loader2 v-if="applyingSuiteId === s.id" :size="13" class="animate-spin shrink-0" />
              <Sparkles v-else :size="13" />
              <span>{{ t('admin.strategy.riskApplySuite') }}</span>
            </button>
          </div>
        </div>

        <div v-if="pendingSuiteConfirm" class="st-danger-gate st-suite-confirm">
          <div class="st-audit-head">
            <AlertTriangle :size="16" />
            <strong>{{ t('admin.strategy.riskSuiteConfirmTitle', undefined, { name: pendingSuiteConfirm.name }) }}</strong>
          </div>
          <p class="st-muted">{{ t('admin.strategy.riskSuiteConfirmDesc') }}</p>
          <ul class="st-issue-list">
            <li v-for="item in pendingSuiteConfirm.items" :key="item.key">
              <strong>{{ item.label }}</strong>:
              <span class="mono">{{ formatHighRiskVal(item.key, item.value) }}</span>
              <span class="st-muted"> (≥ {{ formatHighRiskVal(item.key, item.threshold) }})</span>
            </li>
          </ul>
          <label for="rk-suite-confirm-phrase" class="wb-setting-title">
            {{ t('admin.strategy.riskPhraseLabel') }}: <code class="mono">{{ pendingSuiteConfirm.phrase }}</code>
          </label>
          <input
            id="rk-suite-confirm-phrase"
            v-model="suiteConfirmPhrase"
            type="text"
            autocomplete="off"
            spellcheck="false"
            class="field mono"
            :class="{ 'is-bad': isSuitePhraseInvalid }"
            :aria-invalid="isSuitePhraseInvalid ? 'true' : undefined"
            :placeholder="t('admin.strategy.riskPhrasePlaceholder', undefined, { phrase: pendingSuiteConfirm.phrase })"
          />
          <div class="wb-toolbar">
            <button type="button" class="btn btn-ghost btn-sm" @click="cancelPendingSuite">
              {{ t('admin.strategy.riskSuiteConfirmCancel') }}
            </button>
            <button
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="!canConfirmSuite"
              @click="confirmPendingSuite"
            >
              <Loader2 v-if="applyingSuiteId === pendingSuiteConfirm.id" :size="13" class="animate-spin shrink-0" />
              <span>{{ t('admin.strategy.riskSuiteConfirmBtn') }}</span>
            </button>
          </div>
        </div>
      </div>
    </section>

    <!-- Order Mode & Scale-Out -->
    <section class="card">
      <header class="card-head">
        <div>
          <h2 class="card-title">{{ t('admin.strategy.riskOrderModeTitle') }}</h2>
          <p class="card-sub">{{ t('admin.strategy.riskOrderModeDesc') }}</p>
        </div>
      </header>
      <div class="wb-panel-body">
        <div class="wb-setting-row">
          <div class="wb-setting-meta">
            <span class="wb-setting-title">{{ t('admin.strategy.kpiOrderMode') }}</span>
          </div>
          <div>
            <BaseSegmented
              :modelValue="currentOrderMode"
              :options="orderModeOptions"
              :disabled="!isSuperadmin || switchingOrderMode"
              :label="t('admin.strategy.kpiOrderMode')"
              @update:modelValue="handleOrderModeChange"
            />
          </div>
        </div>

        <div v-if="!isAiOnlyMode" class="wb-toggle-row">
          <div class="wb-setting-meta">
            <span class="wb-setting-title">{{ t('admin.strategy.riskScaleOutLabel') }}</span>
            <span class="wb-setting-desc">{{ t('admin.strategy.riskScaleOutDesc') }}</span>
          </div>
          <BaseSwitch
            :modelValue="isScaleOutEnabled"
            :disabled="!isSuperadmin || togglingScaleOut"
            :label="t('admin.strategy.riskScaleOutLabel')"
            @update:modelValue="toggleScaleOut"
          />
        </div>
      </div>
    </section>

    <!-- Live Risk Consistency Audit Banner -->
    <section
      class="card st-audit-card"
      :class="{
        'is-critical': activeAudit?.status === 'critical',
        'is-warning': activeAudit?.status === 'warning',
      }"
    >
      <div class="wb-panel-body">
        <div class="wb-toolbar">
          <div class="st-audit-head">
            <AlertTriangle v-if="activeAudit?.status === 'critical' || activeAudit?.status === 'warning'" :size="18" />
            <CheckCircle2 v-else :size="18" />
            <strong>
              <template v-if="previewing">{{ t('admin.strategy.riskAuditChecking') }}</template>
              <template v-else-if="activeAudit?.critical_count > 0">
                {{ t('admin.strategy.riskAuditCritical', undefined, { count: activeAudit.critical_count }) }}
              </template>
              <template v-else-if="activeAudit?.warning_count > 0">
                {{ t('admin.strategy.riskAuditWarning', undefined, { count: activeAudit.warning_count }) }}
              </template>
              <template v-else>{{ t('admin.strategy.riskAuditHealthy') }}</template>
            </strong>
          </div>
          <span v-if="!isAiOnlyMode && activeAudit?.theoretical_max_rr" class="badge mono num">
            {{ t('admin.strategy.riskAuditTheoreticalRr') }}: {{ activeAudit.theoretical_max_rr }}
          </span>
        </div>

        <p v-if="isAiOnlyMode" class="st-muted">{{ t('admin.strategy.riskAiOnlyNotice') }}</p>
        <p v-if="!isAiOnlyMode && macroEntryConfidence != null" class="st-muted">
          {{ t('admin.strategy.riskMacroEntryEffective', undefined, { value: macroEntryConfidence }) }}
        </p>
        <ConfidenceTierPreview v-if="!isAiOnlyMode" :tiers="tierPlan" />
        <p v-if="previewError" role="alert" class="st-err-line">{{ previewError }}</p>
        <p v-if="previewResult?.error" role="alert" class="st-err-line">{{ previewResult.error }}</p>
        <ul v-if="(activeAudit?.issues || []).length" class="st-issue-list">
          <li v-for="iss in activeAudit.issues" :key="iss.code">
            <strong>{{ iss.title }}</strong> — <span>{{ iss.detail }}</span>
          </li>
        </ul>
      </div>
    </section>

    <!-- Primary Parameter Group -->
    <section v-for="grp in primaryGroups" :key="grp.id" class="card">
      <header class="card-head">
        <div>
          <h2 class="card-title">{{ isEn ? (grp.label_en || grp.label) : grp.label }}</h2>
          <p v-if="grp.desc" class="card-sub">{{ grp.desc }}</p>
        </div>
        <ShieldCheck :size="16" class="st-head-icon" />
      </header>
      <div class="wb-panel-body">
        <div v-for="param in groupedParams(grp.id)" :key="param.key" class="wb-setting-row">
          <div class="wb-setting-meta">
            <label :for="`rk-${param.key}`" class="wb-setting-title" :title="param.key">
              {{ isEn ? (param.label_en || param.label) : param.label }}
            </label>
            <span class="wb-setting-desc">{{ param.desc }}</span>
          </div>
          <div class="st-input-wrap">
            <BaseSwitch
              v-if="param.control === 'switch'"
              :id="`rk-${param.key}`"
              :model-value="Boolean(formValues[param.key])"
              :label="isEn ? (param.label_en || param.label) : param.label"
              :disabled="!isSuperadmin"
              @update:model-value="updateDisplayValue(param, $event ? '1' : '0')"
            />
            <input
              v-else
              :id="`rk-${param.key}`"
              type="number"
              inputmode="decimal"
              class="field mono num"
              :aria-label="isEn ? (param.label_en || param.label) : param.label"
              :value="displayValue(param)"
              :step="Number(param.step || 1) * Number(param.display_scale || 1)"
              :min="param.min !== undefined ? Number(param.min) * Number(param.display_scale || 1) : undefined"
              :max="param.max !== undefined ? Number(param.max) * Number(param.display_scale || 1) : undefined"
              :disabled="!isSuperadmin"
              @input="updateDisplayValue(param, ($event.target as HTMLInputElement).value)"
            />
            <span v-if="param.unit" class="badge mono">{{ param.unit }}</span>
          </div>
        </div>
      </div>
    </section>

    <!-- Tiered Expert Parameter Groups Disclosure -->
    <div v-if="advancedGroups.length" class="st-tab-stack">
      <div>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          :aria-expanded="showAdvancedGroups"
          :aria-controls="showAdvancedGroups ? 'rk-advanced-groups' : undefined"
          @click="showAdvancedGroups = !showAdvancedGroups"
        >
          <ChevronUp v-if="showAdvancedGroups" :size="14" />
          <ChevronDown v-else :size="14" />
          <span>
            {{
              showAdvancedGroups
                ? t('admin.strategy.riskAdvancedToggleHide')
                : t('admin.strategy.riskAdvancedToggleShow', undefined, { count: advancedGroups.length })
            }}
          </span>
        </button>
      </div>
      <div v-if="showAdvancedGroups" id="rk-advanced-groups" class="st-tab-stack">
        <section v-for="grp in advancedGroups" :key="grp.id" class="card">
          <header class="card-head">
            <div>
              <h2 class="card-title">{{ isEn ? (grp.label_en || grp.label) : grp.label }}</h2>
              <p v-if="grp.desc" class="card-sub">{{ grp.desc }}</p>
            </div>
            <ShieldCheck :size="16" class="st-head-icon" />
          </header>
          <div class="wb-panel-body">
            <div v-for="param in groupedParams(grp.id)" :key="param.key" class="wb-setting-row">
              <div class="wb-setting-meta">
                <label :for="`rk-${param.key}`" class="wb-setting-title" :title="param.key">
                  {{ isEn ? (param.label_en || param.label) : param.label }}
                </label>
                <span class="wb-setting-desc">{{ param.desc }}</span>
              </div>
              <div class="st-input-wrap">
                <BaseSwitch
                  v-if="param.control === 'switch'"
                  :id="`rk-${param.key}`"
                  :model-value="Boolean(formValues[param.key])"
                  :label="isEn ? (param.label_en || param.label) : param.label"
                  :disabled="!isSuperadmin"
                  @update:model-value="updateDisplayValue(param, $event ? '1' : '0')"
                />
                <input
                  v-else
                  :id="`rk-${param.key}`"
                  type="number"
                  inputmode="decimal"
                  class="field mono num"
                  :aria-label="isEn ? (param.label_en || param.label) : param.label"
                  :value="displayValue(param)"
                  :step="Number(param.step || 1) * Number(param.display_scale || 1)"
                  :min="param.min !== undefined ? Number(param.min) * Number(param.display_scale || 1) : undefined"
                  :max="param.max !== undefined ? Number(param.max) * Number(param.display_scale || 1) : undefined"
                  :disabled="!isSuperadmin"
                  @input="updateDisplayValue(param, ($event.target as HTMLInputElement).value)"
                />
                <span v-if="param.unit" class="badge mono">{{ param.unit }}</span>
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>

    <!-- Advisory / Legacy Parameters (AI-Only Reference Only) -->
    <div v-if="isAiOnlyMode && advisoryParams.length" class="st-tab-stack">
      <div>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          :aria-expanded="showAdvisoryParams"
          :aria-controls="showAdvisoryParams ? 'rk-advisory-params' : undefined"
          @click="showAdvisoryParams = !showAdvisoryParams"
        >
          <ChevronUp v-if="showAdvisoryParams" :size="14" />
          <ChevronDown v-else :size="14" />
          <span>
            {{
              showAdvisoryParams
                ? t('admin.strategy.riskAdvisoryToggleHide')
                : t('admin.strategy.riskAdvisoryToggleShow', undefined, { count: advisoryParams.length })
            }}
          </span>
        </button>
      </div>
      <section v-if="showAdvisoryParams" id="rk-advisory-params" class="card">
        <header class="card-head">
          <div>
            <h2 class="card-title">{{ t('admin.strategy.riskAdvisoryTitle') }}</h2>
            <p class="card-sub">{{ t('admin.strategy.riskAdvisoryDesc') }}</p>
          </div>
          <span class="badge mono">{{ t('admin.strategy.riskAdvisoryBadge') }}</span>
        </header>
        <div class="wb-panel-body">
          <div v-for="param in advisoryParams" :key="param.key" class="wb-setting-row">
            <div class="wb-setting-meta">
              <label :for="`rk-${param.key}`" class="wb-setting-title" :title="param.key">
                {{ isEn ? (param.label_en || param.label) : param.label }}
              </label>
              <span class="wb-setting-desc">{{ param.desc }}</span>
            </div>
            <div class="st-input-wrap">
              <BaseSwitch
                v-if="param.control === 'switch'"
                :id="`rk-${param.key}`"
                :model-value="Boolean(formValues[param.key])"
                :label="isEn ? (param.label_en || param.label) : param.label"
                :disabled="!isSuperadmin"
                @update:model-value="updateDisplayValue(param, $event ? '1' : '0')"
              />
              <input
                v-else
                :id="`rk-${param.key}`"
                type="number"
                inputmode="decimal"
                class="field mono num"
                :aria-label="isEn ? (param.label_en || param.label) : param.label"
                :value="displayValue(param)"
                :step="Number(param.step || 1) * Number(param.display_scale || 1)"
                :min="param.min !== undefined ? Number(param.min) * Number(param.display_scale || 1) : undefined"
                :max="param.max !== undefined ? Number(param.max) * Number(param.display_scale || 1) : undefined"
                :disabled="!isSuperadmin"
                @input="updateDisplayValue(param, ($event.target as HTMLInputElement).value)"
              />
              <span v-if="param.unit" class="badge mono">{{ param.unit }}</span>
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- Save Footer with HIGH RISK gate -->
    <section class="card">
      <div class="wb-panel-body">
        <div v-if="requiresHighRiskPhrase" class="st-danger-gate">
          <label for="rk-confirm-phrase" class="wb-setting-title">
            {{ t('admin.strategy.riskPhraseLabel') }}: <code class="mono">{{ expectedPhrase }}</code>
          </label>
          <input
            id="rk-confirm-phrase"
            v-model="confirmPhrase"
            type="text"
            autocomplete="off"
            spellcheck="false"
            class="field mono"
            :class="{ 'is-bad': isPhraseInvalid }"
            :aria-invalid="isPhraseInvalid ? 'true' : undefined"
            :placeholder="t('admin.strategy.riskPhrasePlaceholder', undefined, { phrase: expectedPhrase })"
          />
        </div>

        <div class="wb-toolbar">
          <span v-if="lastSnapshotHash" class="badge badge-up mono">
            {{ t('admin.strategy.riskSnapshotTag', undefined, { hash: lastSnapshotHash.slice(0, 12) }) }}
          </span>
          <span v-else />
          <button
            type="button"
            class="btn btn-primary"
            :disabled="!canSave"
            @click="saveRisk"
          >
            <Loader2 v-if="saving" :size="14" class="animate-spin shrink-0" />
            <Save v-else :size="14" />
            <span>{{ saving ? t('admin.strategy.riskSaving') : t('admin.strategy.riskSaveBtn') }}</span>
          </button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.st-tab-stack {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.st-suite-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: var(--ds-space-3);
}
.st-suite-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: var(--ds-space-3);
  padding: var(--ds-space-4) var(--ds-space-2);
  border-top: 1px solid var(--ds-color-border-subtle);
}
.st-suite-card.is-active {
  border-top: 2px solid var(--ds-color-brand);
  background-color: var(--astra-brand-bg);
}
.st-suite-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.st-suite-badges {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-1);
  flex-shrink: 0;
}
.st-suite-confirm {
  margin-top: var(--ds-space-3);
}
.st-muted {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}
.st-audit-card.is-critical {
  border-color: var(--down-line);
}
.st-audit-card.is-warning {
  border-color: var(--warn-line);
}
.st-audit-head {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-2);
  font-size: var(--text-xs);
}
.st-err-line {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--down);
}
.st-issue-list {
  margin: 0;
  padding-left: var(--ds-space-4);
  font-size: var(--text-xs);
  color: var(--ds-color-text-secondary);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.st-head-icon {
  color: var(--ds-color-text-description);
}
.st-input-wrap {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  max-width: 320px;
}
.st-danger-gate {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
  padding: var(--ds-space-2) var(--ds-space-3);
  border-left: 2px solid var(--warn);
  background-color: var(--warn-bg);
}
</style>
