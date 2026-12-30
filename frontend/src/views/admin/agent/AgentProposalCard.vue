<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue';
import { Check, CheckCircle2, FileDiff, Loader2, Pencil, RotateCcw, ShieldAlert, Sparkles, XCircle } from 'lucide-vue-next';
import CopyButton from '../../../components/base/CopyButton.vue';
import { post } from '../../../api/http';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { fmtDateTime } from '../../../utils/format';
import { useAuthStore } from '../../../stores/auth';
import {
  type AgentProposal,
  type AgentProposalItem,
  DIFF_LINE_CLASS,
  collectRequiredPhrases,
  extractEditableFields,
  formatDiffValue,
  isProposalItemEditable,
  itemIdOf,
  missingConfirmations,
  parseUnifiedDiff,
  proposalStepLabel,
} from './agentLogic';

const props = defineProps<{
  proposal: AgentProposal;
  busy?: boolean;
}>();

const emit = defineEmits<{
  (e: 'apply', payload: {
    proposalId: string;
    selectedItemIds: string[];
    confirmations: Record<string, string>;
    itemOverrides?: Record<string, Record<string, any>>;
  }): void;
  (e: 'reject', payload: { proposalId: string }): void;
  (e: 'reconcile', payload: { proposalId: string }): void;
  (e: 'rollback', payload: { proposalId: string }): void;
  (e: 'verify', payload: { prompt: string }): void;
}>();

const { t } = useI18n();
const auth = useAuthStore();
const { activeTz } = useTimezone();

const selectedIds = ref<string[]>([]);
const phraseInputs = reactive<Record<string, string>>({});
const editingMode = reactive<Record<string, boolean>>({});
const itemOverrides = reactive<Record<string, Record<string, any>>>({});
const previewItemsMap = reactive<Record<string, AgentProposalItem>>({});
const precheckErrors = reactive<Record<string, string>>({});
const prechecking = ref(false);
let precheckTimer: ReturnType<typeof setTimeout> | null = null;
let precheckRevision = 0;
function cancelPrecheck() {
  precheckRevision += 1;
  if (precheckTimer) clearTimeout(precheckTimer);
  prechecking.value = false;
}
onBeforeUnmount(cancelPrecheck);

watch(
  () => props.proposal.items,
  (items) => {
    cancelPrecheck();
    for (const values of [previewItemsMap, itemOverrides, editingMode, precheckErrors, phraseInputs]) {
      for (const key of Object.keys(values)) delete values[key];
    }
    selectedIds.value = (items || []).map(itemIdOf).filter(Boolean);
  },
  { immediate: true },
);

const effectiveItems = computed<AgentProposalItem[]>(() =>
  (props.proposal.items || []).map((it) => previewItemsMap[itemIdOf(it)] || it),
);

const hasOverrides = computed(() =>
  Object.values(itemOverrides).some((ov) => ov && Object.keys(ov).length > 0),
);

function toggleEditItem(item: AgentProposalItem) {
  const iid = itemIdOf(item);
  editingMode[iid] = !editingMode[iid];
  if (editingMode[iid] && !itemOverrides[iid]) {
    const init: Record<string, any> = {};
    for (const f of extractEditableFields(item)) {
      init[f.key] = f.value;
    }
    itemOverrides[iid] = init;
  }
}

function updateOverrideValue(iid: string, key: string, rawVal: any, kind: 'number' | 'boolean' | 'select') {
  if (!itemOverrides[iid]) itemOverrides[iid] = {};
  if (kind === 'number') {
    const num = Number(rawVal);
    itemOverrides[iid][key] = Number.isFinite(num) ? num : rawVal;
  } else if (kind === 'boolean') {
    itemOverrides[iid][key] = Boolean(rawVal);
  } else {
    itemOverrides[iid][key] = String(rawVal);
  }
  schedulePrecheck();
}

function schedulePrecheck() {
  cancelPrecheck();
  const revision = precheckRevision;
  for (const key of Object.keys(phraseInputs)) delete phraseInputs[key];
  prechecking.value = true;
  precheckTimer = setTimeout(async () => {
    if (!auth.isSuperadmin || !isPending.value) return;
    try {
      const res = await post(`/api/v1/admin/agent/proposals/${encodeURIComponent(props.proposal.id)}/precheck`, {
        item_overrides: itemOverrides,
      });
      if (revision !== precheckRevision) return;
      if (!Array.isArray(res?.items)) throw new Error('Invalid precheck response');
      for (const key of Object.keys(precheckErrors)) delete precheckErrors[key];
      if (res?.errors && typeof res.errors === 'object') {
        for (const [k, v] of Object.entries(res.errors)) {
          precheckErrors[k] = String(v);
        }
      }
      for (const it of res.items) {
        if (it?.id) previewItemsMap[String(it.id)] = it;
      }
    } catch {
      if (revision !== precheckRevision) return;
      for (const key of Object.keys(itemOverrides)) precheckErrors[key] = t('admin.agent.precheckUnavailable');
    } finally {
      if (revision === precheckRevision) prechecking.value = false;
    }
  }, 350);
}

const needsReview = computed(() => !!props.proposal.applied_result?.needs_reconciliation);
const isPending = computed(() => props.proposal.status === 'pending' && !needsReview.value);
const isRolledBack = computed(() => !!(props.proposal.rolled_back || props.proposal.applied_result?.rolled_back));
const changesRuntime = computed(() => {
  const results = props.proposal.applied_result?.results || [];
  if (props.proposal.applied_result?.reconciled && results.some((r) => r.ok && !r.settings)) return false;
  const applied = new Set(results.filter((row) => row.ok).map((row) => row.item_id));
  if (props.proposal.execution?.steps?.some((step) => applied.has(step.item_id) && !step.reversible)) return false;
  if (props.proposal.items.some((item) => applied.has(item.id)
    && ['entry_pause', 'instrument', 'shared_signal', 'ops_action'].includes(item.domain))) return false;
  return props.proposal.items.some((item) =>
    (!results.length || applied.has(item.id)) && (item.domain !== 'strategy' || item.action !== 'create_version'));
});
const canRollback = computed(() =>
  auth.isSuperadmin
  && !props.busy
  && !isRolledBack.value
  && changesRuntime.value
  && (props.proposal.status === 'applied' || props.proposal.status === 'partially_applied'),
);

const statusLabel = computed(() => {
  if (needsReview.value) return t('admin.agent.reviewPending');
  if (props.proposal.status === 'failed') return t('admin.agent.stepFailed');
  if (isRolledBack.value) return t('admin.agent.proposalRolledBackBadge');
  const s = props.proposal.status;
  if (s === 'applied') return t('admin.agent.proposalStatusApplied');
  if (s === 'partially_applied') return t('admin.agent.proposalStatusPartial');
  if (s === 'rejected') return t('admin.agent.proposalStatusRejected');
  return t('admin.agent.proposalStatusPending');
});

const statusBadgeClass = computed(() => {
  if (isRolledBack.value) return 'badge-warn';
  const s = props.proposal.status;
  if (s === 'applied') return 'badge-up';
  if (s === 'partially_applied') return 'badge-warn';
  if (s === 'rejected' || s === 'failed') return 'badge-down';
  return 'badge-accent';
});

const requiredPhrases = computed(() =>
  collectRequiredPhrases(effectiveItems.value, selectedIds.value),
);

const missingPhrases = computed(() =>
  missingConfirmations(effectiveItems.value, selectedIds.value, phraseInputs),
);

const hasPrecheckError = computed(() =>
  selectedIds.value.some((id) => Boolean(precheckErrors[id])),
);

const canApply = computed(() =>
  auth.isSuperadmin
  && isPending.value
  && !props.busy
  && !prechecking.value
  && !hasPrecheckError.value
  && selectedIds.value.length > 0
  && missingPhrases.value.length === 0,
);

function toggleItem(id: string) {
  if (!isPending.value) return;
  const idx = selectedIds.value.indexOf(id);
  if (idx >= 0) {
    selectedIds.value = selectedIds.value.filter((x) => x !== id);
  } else {
    selectedIds.value = [...selectedIds.value, id];
  }
}

function selectAll() {
  if (!isPending.value) return;
  selectedIds.value = (props.proposal.items || []).map(itemIdOf).filter(Boolean);
}

function clearSelection() {
  if (!isPending.value) return;
  selectedIds.value = [];
}

function submitApply() {
  if (!canApply.value) return;
  const confirmations: Record<string, string> = {};
  for (const phrase of requiredPhrases.value) {
    confirmations[phrase] = String(phraseInputs[phrase] || '').trim();
  }
  const activeOverrides: Record<string, Record<string, any>> = {};
  if (hasOverrides.value) {
    for (const iid of selectedIds.value) {
      if (itemOverrides[iid] && Object.keys(itemOverrides[iid]).length > 0) {
        activeOverrides[iid] = { ...itemOverrides[iid] };
      }
    }
  }
  emit('apply', {
    proposalId: props.proposal.id,
    selectedItemIds: [...selectedIds.value],
    confirmations,
    itemOverrides: Object.keys(activeOverrides).length ? activeOverrides : undefined,
  });
}

function submitVerify() {
  const title = props.proposal.title || props.proposal.id;
  emit('verify', {
    prompt: t('admin.agent.proposalVerifyPrompt', undefined, { title }),
  });
}

function submitReject() {
  if (!auth.isSuperadmin || !isPending.value || props.busy) return;
  emit('reject', { proposalId: props.proposal.id });
}

function submitRollback() {
  if (!canRollback.value) return;
  emit('rollback', { proposalId: props.proposal.id });
}

function stepLabel(itemId: string) {
  const key = proposalStepLabel(props.proposal, itemId);
  return key ? t(`admin.agent.${key}`) : '';
}

function resultForItem(itemId: string) {
  const rows = props.proposal.applied_result?.results || [];
  return rows.find((r) => r.item_id === itemId) || null;
}

function visibleKvRows(item: AgentProposal['items'][number]) {
  if (!Array.isArray(item.diff)) return [];
  const hasUnified = Array.isArray(item.unified_diff) && item.unified_diff.length > 0;
  return hasUnified ? item.diff.filter((r) => r.field !== 'prompt_diff') : item.diff;
}

function isPhraseInvalid(phrase: string): boolean {
  const val = String(phraseInputs[phrase] || '').trim();
  if (!val) return false;
  return val.toUpperCase() !== phrase.toUpperCase();
}

function precheckBadgeClass(status?: string): string {
  if (status === 'block_advised') return 'badge-down';
  if (status === 'warn') return 'badge-warn';
  return 'badge-up';
}

function precheckStatusLabel(status?: string): string {
  if (status === 'block_advised') return t('admin.agent.proposalPrecheckBlock');
  if (status === 'warn') return t('admin.agent.proposalPrecheckWarn');
  return t('admin.agent.proposalPrecheckPass');
}
</script>

<template>
  <article class="card ap-card">
    <header class="card-head ap-head">
      <div class="ap-title-wrap">
        <span class="ap-eyebrow">
          <FileDiff :size="13" />
          <span>{{ t('admin.agent.proposalCardTitle') }}</span>
        </span>
        <h3 class="ap-title">{{ props.proposal.title || props.proposal.id }}</h3>
      </div>
      <div class="ap-head-meta">
        <span class="badge mono" :class="statusBadgeClass">{{ statusLabel }}</span>
      </div>
    </header>

    <div class="ap-body">
      <p v-if="props.proposal.execution?.approved_at" class="ap-item-reason">
        {{ t('admin.agent.approvedAt') }} {{ fmtDateTime(props.proposal.execution.approved_at, activeTz) }}
        <span v-if="props.proposal.applied_result?.reconciled"> · {{ t('admin.agent.reconciled') }}</span>
      </p>
      <div v-if="needsReview" class="ap-toolbar">
        <p class="ap-item-reason">{{ t('admin.agent.reviewHint') }}</p>
        <button v-if="auth.isSuperadmin" type="button" class="btn btn-sm btn-primary"
          :disabled="props.busy" @click="emit('reconcile', { proposalId: props.proposal.id })">
          {{ t('admin.agent.checkOutcome') }}
        </button>
      </div>
      <div v-if="isPending && (props.proposal.items || []).length > 1" class="ap-toolbar">
        <span class="ap-count mono num">
          {{ t('admin.agent.proposalAppliedItemsCount', undefined, { selected: selectedIds.length, total: props.proposal.items.length }) }}
        </span>
        <div class="ap-toolbar-actions">
          <button type="button" class="btn btn-quiet btn-sm" @click="selectAll">
            {{ t('admin.agent.proposalSelectAll') }}
          </button>
          <button type="button" class="btn btn-quiet btn-sm" @click="clearSelection">
            {{ t('admin.agent.proposalClearSelection') }}
          </button>
        </div>
      </div>

      <div v-for="item in effectiveItems" :key="itemIdOf(item)" class="ap-item">
        <div class="ap-item-head">
          <label class="ap-check-label">
            <input
              v-if="isPending"
              type="checkbox"
              :checked="selectedIds.includes(itemIdOf(item))"
              :aria-label="t('admin.agent.proposalSelectItemAria', undefined, { title: item.title })"
              @change="toggleItem(itemIdOf(item))"
            />
            <span class="badge mono">{{ item.domain }}</span>
            <span class="ap-item-title">{{ item.title }}</span>
            <span v-if="item.high_risk" class="badge badge-warn">
              <ShieldAlert :size="11" />
              <span>{{ item.required_phrase }}</span>
            </span>
          </label>
          <div class="ap-item-head-right">
            <button
              v-if="isPending && auth.isSuperadmin && isProposalItemEditable(item) && extractEditableFields(item).length"
              type="button"
              class="btn btn-quiet btn-sm"
              @click="toggleEditItem(item)"
            >
              <Pencil :size="12" />
              <span>{{ editingMode[itemIdOf(item)] ? t('admin.agent.proposalDoneEditBtn') : t('admin.agent.proposalEditBtn') }}</span>
            </button>
            <span
              v-if="resultForItem(itemIdOf(item)) && !stepLabel(itemIdOf(item))"
              class="badge mono"
              :class="resultForItem(itemIdOf(item))?.ok ? 'badge-up' : 'badge-down'"
            >
              <CheckCircle2 v-if="resultForItem(itemIdOf(item))?.ok" :size="11" />
              <XCircle v-else :size="11" />
              <span>{{ resultForItem(itemIdOf(item))?.ok ? t('common.ok') : (resultForItem(itemIdOf(item))?.detail || resultForItem(itemIdOf(item))?.error) }}</span>
            </span>
          </div>
        </div>

        <p v-if="isPending && item.approval?.expires" class="ap-item-reason">
          {{ t('admin.agent.expiresAt') }} {{ fmtDateTime(item.approval.expires * 1000, activeTz) }}
        </p>
        <div v-if="stepLabel(item.id)" class="ap-item-reason">
          <span class="badge" :class="resultForItem(item.id)?.ok ? 'badge-up' : 'badge-warn'">
            {{ stepLabel(item.id) }}
          </span>
          <span v-if="props.proposal.execution?.steps?.some((step) => step.item_id === item.id && !step.reversible)">
            · {{ t('admin.agent.noAutomaticUndo') }}
          </span>
          <p v-if="resultForItem(item.id)?.detail">{{ resultForItem(item.id)?.detail }}</p>
        </div>

        <p v-if="isPending && precheckErrors[item.id]" role="alert" class="ap-edit-error">{{ precheckErrors[item.id] }}</p>
        <div v-if="isPending && editingMode[itemIdOf(item)]" class="ap-edit-box">
          <div class="ap-edit-head">
            <span class="form-label">{{ t('admin.agent.proposalInlineEditLabel') }}</span>
            <span v-if="prechecking" class="ap-count mono">{{ t('admin.agent.proposalPrechecking') }}</span>
          </div>
          <div class="ap-edit-grid">
            <label
              v-for="field in extractEditableFields(item)"
              :key="field.key"
              class="ap-edit-field"
            >
              <span class="ap-edit-lbl mono">{{ field.label }}</span>
              <input
                v-if="field.kind === 'number'"
                type="number"
                inputmode="decimal"
                step="any"
                class="field mono ap-edit-input"
                :aria-label="field.label"
                :value="itemOverrides[itemIdOf(item)]?.[field.key] ?? field.value"
                @input="updateOverrideValue(itemIdOf(item), field.key, ($event.target as HTMLInputElement).value, 'number')"
              />
              <select
                v-else-if="field.kind === 'boolean'"
                class="field mono ap-edit-input"
                :aria-label="field.label"
                :value="String(itemOverrides[itemIdOf(item)]?.[field.key] ?? field.value)"
                @change="updateOverrideValue(itemIdOf(item), field.key, ($event.target as HTMLSelectElement).value === 'true', 'boolean')"
              >
                <option value="true">true</option>
                <option value="false">false</option>
              </select>
              <select
                v-else
                class="field mono ap-edit-input"
                :aria-label="field.label"
                :value="String(itemOverrides[itemIdOf(item)]?.[field.key] ?? field.value)"
                @change="updateOverrideValue(itemIdOf(item), field.key, ($event.target as HTMLSelectElement).value, 'select')"
              >
                <option v-for="opt in field.options || []" :key="opt" :value="opt">
                  {{ opt || 'env' }}
                </option>
              </select>
            </label>
          </div>
        </div>

        <p v-if="item.reason" class="ap-item-reason">{{ item.reason }}</p>

        <div v-if="item.evidence && item.evidence !== item.reason" class="ap-evidence">
          <span class="form-label">{{ t('admin.agent.proposalEvidenceLabel') }}</span>
          <p class="ap-item-reason">{{ item.evidence }}</p>
        </div>

        <div v-if="item.precheck || item.validation_evidence" class="ap-precheck">
          <div class="ap-precheck-head">
            <span class="form-label">{{ t('admin.agent.proposalPrecheckTitle') }}</span>
            <span
              v-if="item.precheck"
              class="badge mono"
              :class="precheckBadgeClass(item.precheck.status)"
            >
              {{ precheckStatusLabel(item.precheck.status) }}
            </span>
          </div>
          <p
            v-if="item.precheck?.kind === 'risk_audit'"
            class="ap-item-reason mono num"
          >
            {{
              t('admin.agent.proposalPrecheckRiskIssues', undefined, {
                before: item.precheck.before_issues ?? 0,
                after: item.precheck.after_issues ?? 0,
              })
            }}
          </p>
          <div v-if="item.precheck?.review_verdict" class="ap-precheck-metrics mono num">
            <span
              class="badge mono"
              :class="item.precheck.review_verdict === 'ready_for_confirmation' ? 'badge-up' : (item.precheck.review_verdict === 'reject' ? 'badge-down' : 'badge-warn')"
            >
              {{ t(`admin.strategy.reviewVerdict.${item.precheck.review_verdict}`) }}
            </span>
            <span v-if="Array.isArray(item.precheck.review_gaps) && item.precheck.review_gaps.length">
              {{ item.precheck.review_gaps.map(gap => t(`admin.strategy.reviewGaps.${gap}`)).join(' · ') }}
            </span>
            <span v-if="item.precheck.ai_lab">
              {{ t('admin.strategy.reviewLab', undefined, { job: item.precheck.ai_lab.job_id.slice(0, 8), net: item.precheck.ai_lab.net_ai_value_usdt, cost: item.precheck.ai_lab.actual_llm_cost_usd }) }}
            </span>
          </div>
          <div v-if="item.precheck?.handoff_preview" class="ap-precheck-metrics mono num">
            <span class="badge mono">{{ item.precheck.handoff_preview.position_handoff }}</span>
            <span>{{ t('admin.strategy.handoffOpenPositions', undefined, { count: item.precheck.handoff_preview.open_positions_count }) }}</span>
            <span>{{ item.precheck.handoff_preview.behavior_summary }}</span>
          </div>
          <div v-if="item.validation_evidence" class="ap-precheck-metrics mono num">
            <span>{{ t('admin.agent.proposalPrecheckTrades') }}: {{ item.validation_evidence.total_trades ?? 0 }}</span>
            <span>{{ t('admin.agent.proposalPrecheckReturn') }}: {{ item.validation_evidence.total_return_pct ?? 0 }}%</span>
            <span>{{ t('admin.agent.proposalPrecheckMdd') }}: {{ item.validation_evidence.max_drawdown_pct ?? 0 }}%</span>
            <span v-if="item.validation_evidence.dsr != null">{{ t('admin.agent.proposalPrecheckDsr') }}: {{ item.validation_evidence.dsr }}</span>
            <span
              class="badge mono"
              :class="item.validation_evidence.gate_passed ? 'badge-up' : 'badge-warn'"
            >
              {{
                item.validation_evidence.gate_passed
                  ? t('admin.agent.proposalPrecheckGatePass')
                  : t('admin.agent.proposalPrecheckGateWarn')
              }}
            </span>
          </div>
        </div>

        <ul v-if="(item.warnings || []).length" class="ap-warnings">
          <li v-for="(w, wi) in item.warnings" :key="wi">{{ w }}</li>
        </ul>

        <div
          v-if="item.diff_type === 'text' && typeof item.diff === 'string'"
          class="diff-view"
          tabindex="0"
        >
          <span
            v-for="(dline, dIdx) in parseUnifiedDiff(item.diff)"
            :key="dIdx"
            class="diff-line"
            :class="DIFF_LINE_CLASS[dline.kind]"
          >{{ dline.text || ' ' }}</span>
        </div>

        <template v-else>
          <div
            v-if="Array.isArray(item.unified_diff) && item.unified_diff.length"
            class="ap-evidence"
          >
            <span class="form-label">{{ t('admin.agent.proposalUnifiedDiffLabel') }}</span>
            <div class="diff-view" tabindex="0">
              <span
                v-for="(dline, dIdx) in parseUnifiedDiff(item.unified_diff.join('\n'))"
                :key="dIdx"
                class="diff-line"
                :class="DIFF_LINE_CLASS[dline.kind]"
              >{{ dline.text || ' ' }}</span>
            </div>
          </div>

          <div
            v-if="visibleKvRows(item).length"
            class="ap-kv-table"
          >
            <div v-for="(row, ri) in visibleKvRows(item)" :key="ri" class="ap-kv-row">
              <span class="ap-kv-key">{{ row.label || row.field }}</span>
              <span class="ap-kv-before mono num">{{ formatDiffValue(row.before) }}</span>
              <span class="ap-kv-arrow mono">-&gt;</span>
              <span class="ap-kv-after mono num">{{ formatDiffValue(row.after) }}</span>
            </div>
          </div>

          <p
            v-else-if="!(Array.isArray(item.unified_diff) && item.unified_diff.length)"
            class="ap-empty-diff"
          >
            {{ t('admin.agent.proposalNoDiff') }}
          </p>
        </template>
      </div>

      <div v-if="isPending && requiredPhrases.length" class="ap-phrases">
        <label v-for="phrase in requiredPhrases" :key="phrase" class="field-stack">
          <span class="form-label">
            {{ t('admin.agent.proposalConfirmLabel') }}: <code class="mono">{{ phrase }}</code>
          </span>
          <input
            v-model="phraseInputs[phrase]"
            type="text"
            autocomplete="off"
            spellcheck="false"
            class="field mono"
            :class="{ 'is-bad': isPhraseInvalid(phrase) }"
            :aria-invalid="isPhraseInvalid(phrase) ? 'true' : undefined"
            :aria-label="t('admin.agent.proposalConfirmAria', undefined, { phrase })"
            :placeholder="t('admin.agent.proposalConfirmPlaceholder', undefined, { phrase })"
          />
        </label>
      </div>

      <div v-if="props.proposal.snapshot_hash" class="ap-snap-bar">
        <span class="ap-snap-label">{{ t('admin.agent.proposalSnapshotHash') }}</span>
        <code class="mono">{{ props.proposal.snapshot_hash }}</code>
        <CopyButton :text="props.proposal.snapshot_hash" />
      </div>
    </div>

    <footer v-if="isPending" class="ap-foot">
      <template v-if="auth.isSuperadmin">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="!canApply"
          @click="submitApply"
        >
          <Loader2 v-if="props.busy" :size="13" class="animate-spin shrink-0" />
          <Check v-else :size="13" />
          <span>{{ props.busy ? t('admin.agent.proposalApplying') : t('admin.agent.proposalApply') }}</span>
        </button>
        <button
          type="button"
          class="btn btn-ghost btn-sm is-danger"
          :disabled="props.busy"
          @click="submitReject"
        >
          <XCircle :size="13" />
          <span>{{ t('admin.agent.proposalReject') }}</span>
        </button>
      </template>
      <p v-else class="ap-readonly">{{ t('admin.agent.proposalReadonlyHint') }}</p>
    </footer>
    <footer v-else-if="canRollback || props.proposal.status === 'applied' || isRolledBack" class="ap-foot">
      <button
        v-if="canRollback"
        type="button"
        class="btn btn-ghost btn-sm"
        :disabled="props.busy"
        @click="submitRollback"
      >
        <Loader2 v-if="props.busy" :size="13" class="animate-spin shrink-0" />
        <RotateCcw v-else :size="13" />
        <span>{{ props.busy ? t('admin.agent.proposalRollingBack') : t('admin.agent.proposalRollback') }}</span>
      </button>
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        @click="submitVerify"
      >
        <Sparkles :size="13" />
        <span>{{ t('admin.agent.proposalVerifyEffectBtn') }}</span>
      </button>
    </footer>
  </article>
</template>

<style scoped>
.ap-card {
  border-color: var(--accent-line);
}
.ap-head {
  gap: var(--ds-space-3);
}
.ap-title-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-1);
  min-width: 0;
}
.ap-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-1);
  font-size: var(--text-4xs);
  color: var(--accent);
  font-weight: 600;
}
.ap-title {
  margin: 0;
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ap-head-meta {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-shrink: 0;
}
.ap-body {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) var(--ds-space-4);
}
.ap-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding-bottom: var(--ds-space-2);
  border-bottom: 1px solid var(--ds-color-border-subtle);
}
.ap-count {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.ap-toolbar-actions {
  display: flex;
  gap: var(--ds-space-2);
}
.ap-item {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.ap-item + .ap-item {
  padding-top: var(--ds-space-3);
  border-top: 1px solid var(--ds-color-border-subtle);
}
.ap-item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.ap-check-label {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-2);
  cursor: pointer;
}
.ap-item-title {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ap-item-reason {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-secondary);
  line-height: var(--leading-body);
}
.ap-evidence {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ap-precheck {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-inset);
}
.ap-precheck-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ap-precheck-metrics {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
  font-size: var(--text-xs);
  color: var(--ds-color-text-secondary);
}
.ap-warnings {
  margin: 0;
  padding: var(--sp-2) var(--ds-space-3);
  border-left: 2px solid var(--warn);
  background-color: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-xs);
  list-style: none;
}
.ap-kv-table {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ap-kv-row {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: var(--ds-space-2);
  padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--ds-color-border-subtle);
  font-size: var(--text-xs);
}
.ap-kv-key {
  color: var(--ds-color-text-primary);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ap-kv-before {
  color: var(--down);
  word-break: break-all;
}
.ap-kv-arrow {
  color: var(--ds-color-text-placeholder);
}
.ap-kv-after {
  color: var(--up);
  font-weight: 600;
  word-break: break-all;
}
.ap-empty-diff {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
}
.ap-phrases {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
  padding: var(--sp-2) var(--ds-space-3);
  border-left: 2px solid var(--warn);
  background-color: var(--warn-bg);
}
.ap-snap-bar {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
  padding-top: var(--ds-space-2);
  border-top: 1px solid var(--ds-color-border-subtle);
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.ap-snap-label {
  font-weight: 500;
  color: var(--ds-color-text-secondary);
}
.ap-foot {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
  padding: var(--sp-4) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-subtle);
  background-color: var(--ds-color-bg-surface-inset);
}
.ap-readonly {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
}
.ap-item-head-right {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
}
.ap-edit-box {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-3) var(--ds-space-3);
  border-radius: var(--r-ctl);
  border: 1px dashed var(--accent-line);
  background-color: var(--ds-color-bg-surface-inset);
}
.ap-edit-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ap-edit-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--sp-3);
}
.ap-edit-field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ap-edit-lbl {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.ap-edit-input {
  height: 30px;
  font-size: var(--text-xs);
}
.ap-edit-error {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--down);
}
@media (max-width: 720px) {
  .ap-kv-row {
    grid-template-columns: 1fr;
  }
  .ap-kv-arrow {
    display: none;
  }
}
</style>
