<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import BaseSparkline from '../../../components/base/BaseSparkline.vue';
import { useApi } from '../../../composables/useApi';
import { useConfirm } from '../../../composables/useConfirm';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { useToast } from '../../../composables/useToast';
import { fmtDateTime } from '../../../utils/format';
import StrategyReviewPanel from './StrategyReviewPanel.vue';
import WorkbenchCloneModal, { type CloneSubmitPayload } from './WorkbenchCloneModal.vue';
import WorkbenchEffectiveSettingsCard from './WorkbenchEffectiveSettingsCard.vue';
import WorkbenchLineageSidebar from './WorkbenchLineageSidebar.vue';
import WorkbenchRuntimeStrip from './WorkbenchRuntimeStrip.vue';
const WorkbenchAiLabPanel = defineAsyncComponent(() => import('./WorkbenchAiLabPanel.vue'));
const WorkbenchDiffDrawer = defineAsyncComponent(() => import('./WorkbenchDiffDrawer.vue'));
const WorkbenchReplayDrawer = defineAsyncComponent(() => import('./WorkbenchReplayDrawer.vue'));
const StrategyPackageExportModal = defineAsyncComponent(() => import('./StrategyPackageExportModal.vue'));
import type { PackageKind, StrategyRules } from './strategyHubLogic';
import {
  buildAskAgentVersionQuery,
  extractEquitySeries,
  favoritesFirst,
  matchesReplay,
  formatSignedNumber,
  formatSignedPct,
  formatSignedR,
  parseRiskOverridesInput,
  replayArmKey,
  regimeRows,
  replayWindow,
  utcReplayDay,
  shadowArmStatusClass,
  improvementDraft,
  type RecordedReview,
  type StrategyReview,
  type ReplayNewsMode,
  type AccountRiskOverridesPayload,
  type EffectiveSettingsPayload,
  type FeatureGraduationReport,
  type ReplayArm,
  type ReplayAttributionPayload,
  type ReplayJob,
  type RuntimeDiagnosticsPayload,
  type WhatIfExitReport,
  type WorkbenchPayload,
} from './workbenchLogic';

const props = defineProps<{
  isSuperadmin: boolean;
  sectionMode?: 'overview' | 'research' | 'publish';
  importedVersion?: string;
  appliedRules?: StrategyRules | null;
}>();
const showResearchSections = computed(() => !props.sectionMode || props.sectionMode === 'research');
const showPublishSections = computed(() => !props.sectionMode || props.sectionMode === 'publish');
const emit = defineEmits<{
  (e: 'changed'): void;
  (e: 'import-reviewed'): void;
  (e: 'rules-consumed'): void;
}>();

const { api } = useApi();
const { ask } = useConfirm();
const { t } = useI18n();
const toast = useToast();
const root = '/api/v1/admin/strategy-workbench';

const state = ref<WorkbenchPayload>();
const accountRiskState = ref<AccountRiskOverridesPayload | null>(null);
const graduation = ref<FeatureGraduationReport | null>(null);
const whatIfReport = ref<WhatIfExitReport | null>(null);
const runtimeDiag = ref<RuntimeDiagnosticsPayload | null>(null);
const runningWhatIf = ref(false);
const stoppingArmId = ref('');
const riskOverridesInput = ref('');
const job = ref<ReplayJob>();
const busy = ref(false);
const pollingJob = ref(false);
const loadError = ref('');

const name = ref('');
const parentVersionId = ref('');
const hypothesis = ref('');
const cadence = ref(0);

const councilEnabled = ref(false);
const promptInstruction = ref('');
const draftRiskOverridesInput = ref('');
const exportModalOpen = ref(false);
const exportKind = ref<PackageKind>('strategy');
const exportTargetId = ref('');
const exportDefaultName = ref('');

const cloneOpen = ref(false);
const effectiveSettings = ref<EffectiveSettingsPayload | null>(null);
const loadingEffective = ref(false);

const selected = ref('');
const compare = ref('');
const replayNews = ref<ReplayNewsMode>('off');
const useCalibratedCosts = ref(true);
const requireMark = ref(false);
const replayAnonMode = ref<'raw' | 'blind' | 'both'>('raw');
const replayRepeatTrials = ref(1);
const replayCachePolicy = ref<'reuse' | 'bypass' | 'refresh'>('reuse');
const replayMaxLlmCalls = ref(200);
const replayComparison = computed(() => replayNews.value === 'compare' ? '' : compare.value);
const symbols = ref('');
const rollbackStepsCount = ref(1);
const { activeTz } = useTimezone();
const lastClosedDay = utcReplayDay(Date.now() - 86_400_000);
const start = ref(lastClosedDay.start);
const end = ref(lastClosedDay.end);

const diffDrawerOpen = ref(false);
const replayDrawerOpen = ref(false);
const replayDrawerTitle = ref('');
const replayDrawerAttribution = ref<ReplayAttributionPayload | null>(null);
const replayDrawerRawArms = ref<ReplayArm[]>([]);

const active = computed(() => state.value?.versions.find((version) => version.id === state.value?.active_version));
const chosen = computed(() => state.value?.versions.find((version) => version.id === selected.value));
const favoriteIds = ref<string[]>([]);
const versionOptions = computed(() => favoritesFirst(state.value?.versions || [], favoriteIds.value));
const favoriteKey = computed(() => `astra.strategy.favorites.${state.value?.account_scope || ''}`);
watch(favoriteKey, key => {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(key) || '[]');
    favoriteIds.value = Array.isArray(stored) ? stored.filter(id => typeof id === 'string') : [];
  } catch (err) {
    favoriteIds.value = [];
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: String(err) }));
  }
});
function toggleFavorite(id: string) {
  const next = favoriteIds.value.includes(id) ? favoriteIds.value.filter(v => v !== id) : [...favoriteIds.value, id];
  try {
    localStorage.setItem(favoriteKey.value, JSON.stringify(next));
    favoriteIds.value = next;
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: String(err) }));
  }
}
const comparisons = computed(() => state.value?.versions.filter((version) => version.id !== selected.value) || []);
const newsSupported = computed(() => chosen.value?.mode === 'llm_portfolio_v2'
  && (!replayComparison.value || comparisons.value.some(v => v.id === replayComparison.value && v.mode === 'llm_portfolio_v2')));
watch(newsSupported, supported => {
  if (!supported) replayNews.value = 'off';
}, { flush: 'sync' });
const regimeMatrix = computed(() => regimeRows(job.value?.report?.arms || []));
const showsGuardCount = computed(() => job.value?.report?.arms.some((arm) => arm.decisions.entry_guard_blocked !== undefined));
const historyEntries = computed(() => state.value?.activation_history || []);
const rollbackVersionIds = computed(() => state.value?.rollback_version_ids || []);
const hideAutoUpgrades = ref(true);
const autoUpgradeIds = computed(() => {
  const ids = new Set<string>();
  for (const entry of historyEntries.value) {
    if (entry.to_version && (entry.action === 'release_upgrade' || entry.actor === 'system:release_migration')) {
      ids.add(entry.to_version);
    }
  }
  return ids;
});
const hiddenAutoUpgradeCount = computed(() => {
  const activeId = state.value?.active_version || '';
  return versionOptions.value.filter(
    (v) => autoUpgradeIds.value.has(v.id) && v.id !== activeId && v.id !== selected.value && !favoriteIds.value.includes(v.id),
  ).length;
});
const visibleVersionOptions = computed(() => {
  if (!hideAutoUpgrades.value) return versionOptions.value;
  const activeId = state.value?.active_version || '';
  return versionOptions.value.filter(
    (v) => !autoUpgradeIds.value.has(v.id) || v.id === activeId || v.id === selected.value || favoriteIds.value.includes(v.id),
  );
});
function formatVersionOption(version: (typeof versionOptions.value)[number]) {
  const parts: string[] = [];
  const prefix = `${favoriteIds.value.includes(version.id) ? '★ ' : ''}${version.id === state.value?.active_version ? `[${t('admin.strategy.workbenchActiveBadge')}] ` : ''}`;
  parts.push(`${prefix}${version.name}`);
  if (version.cadence_minutes) parts.push(`${version.cadence_minutes}m`);
  if (version.prompt_profile_id) parts.push(version.prompt_profile_id);
  if (version.created_at) parts.push(fmtDateTime(version.created_at, activeTz.value).slice(5, 16));
  parts.push(version.id.slice(0, 8));
  if (autoUpgradeIds.value.has(version.id)) parts.push(t('admin.strategy.workbenchVersionOptionAuto'));
  if (version.read_only_benchmark) parts.push(t('admin.strategy.workbenchBenchmarkBadge'));
  return parts.join(' · ');
}
function historyActionLabel(action?: string) {
  const code = action || 'activate';
  const key = `admin.strategy.workbenchHistoryAction.${code}`;
  const label = t(key);
  return label === key ? code : label;
}
function historyActionClass(action?: string) {
  if (action === 'rollback') return 'badge-warn';
  if (action === 'release_upgrade' || action === 'migrate') return '';
  return 'badge-up';
}
const shadowEquitySeries = computed(() => extractEquitySeries(state.value?.shadow?.equity_curve));
const hasAccountRiskRows = computed(() => Object.keys(accountRiskState.value?.overrides || {}).length > 0);

let poll: ReturnType<typeof setTimeout> | undefined;
let mounted = true;

async function load() {
  try {
    const [wb, ovr, gradRes, whatIfRes, diagRes] = await Promise.all([
      api(root) as Promise<WorkbenchPayload>,
      api(`${root}/risk-overrides`).catch(() => null) as Promise<AccountRiskOverridesPayload | null>,
      api(`${root}/feature-graduation`).catch(() => null) as Promise<{ graduation?: FeatureGraduationReport | null } | null>,
      api(`${root}/what-if-exits`).catch(() => null) as Promise<WhatIfExitReport | null>,
      api(`${root}/runtime-diagnostics`).catch(() => null) as Promise<RuntimeDiagnosticsPayload | null>,
    ]);
    if (!mounted) return;
    if (props.importedVersion && !wb.versions.some(v => v.id === props.importedVersion)) {
      throw new Error(t('admin.strategy.workbenchImportMissing'));
    }
    loadError.value = '';
    if (state.value?.account_scope !== wb.account_scope) {
      clearTimeout(poll);
      job.value = undefined;
      replayDrawerOpen.value = false;
      replayDrawerAttribution.value = null;
      replayDrawerRawArms.value = [];
      cloneOpen.value = false;
      effectiveSettings.value = null;
    }
    state.value = wb;
    accountRiskState.value = ovr;
    graduation.value = gradRes?.graduation || null;
    whatIfReport.value = whatIfRes || null;
    runtimeDiag.value = diagRes && diagRes.account_scope === wb.account_scope ? diagRes : null;
    if (ovr) {
      riskOverridesInput.value = Object.keys(ovr.overrides || {}).length
        ? JSON.stringify(ovr.overrides, null, 2)
        : '';
    }
    if (!selected.value || !wb.versions.some((v) => v.id === selected.value)) {
      selected.value = wb.active_version || wb.versions[0]?.id || '';
    }
    if (rollbackStepsCount.value > rollbackVersionIds.value.length) {
      rollbackStepsCount.value = 1;
    }
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : String(err);
    throw err;
  }
}

async function perform(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  try {
    await action();
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    busy.value = false;
  }
}

async function draftFromReview(review: RecordedReview) {
  const snapshot = state.value;
  if (!props.isSuperadmin || !snapshot || busy.value) return;
  const objective = review.gaps.length ? 'draftFillGaps' : 'draftTestRisk';
  const draft = improvementDraft(review, snapshot, t(`admin.strategy.${objective}`));
  if (!draft) return toast.err(t('admin.strategy.reviewError'));
  if (!await ask({ title: t('admin.strategy.draftFromReview'), desc: t('admin.strategy.draftScope') })) return;
  if (!mounted || !props.isSuperadmin || snapshot !== state.value || busy.value) return;
  name.value = draft.name;
  parentVersionId.value = draft.parent;
  hypothesis.value = draft.hypothesis;
  document.getElementById('strategy-hypothesis')?.focus();
}

function saveVersion() {
  return perform(async () => {
    const parsedRisk = parseRiskOverridesInput(draftRiskOverridesInput.value);
    const version = await api(`${root}/versions`, {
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
    selected.value = version.id;
    name.value = '';
    hypothesis.value = '';
    promptInstruction.value = '';
    draftRiskOverridesInput.value = '';
    await load();
    toast.ok(t('admin.strategy.workbenchSaved'));
  });
}

function openExportModal(kind: PackageKind, id: string, displayName: string) {
  exportKind.value = kind;
  exportTargetId.value = id;
  exportDefaultName.value = displayName;
  exportModalOpen.value = true;
}

function openCloneForm() {
  if (!chosen.value) return;
  cloneOpen.value = true;
}

function submitCloneVersion(payload: CloneSubmitPayload) {
  return perform(async () => {
    const cloned = await api(`${root}/versions/clone`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }) as { id: string };
    cloneOpen.value = false;
    selected.value = cloned.id;
    await load();
    toast.ok(t('admin.strategy.cloneVersionSuccess'));
  });
}

function compareWithParent(payload: { childId: string; parentId: string }) {
  selected.value = payload.childId;
  compare.value = payload.parentId;
  diffDrawerOpen.value = true;
}

async function loadEffectiveSettings() {
  if (!chosen.value || loadingEffective.value) return;
  loadingEffective.value = true;
  try {
    effectiveSettings.value = await api<EffectiveSettingsPayload>(`${root}/versions/${chosen.value.id}/effective-settings`);
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    loadingEffective.value = false;
  }
}

watch([selected, () => state.value?.account_scope], () => {
  effectiveSettings.value = null;
  cloneOpen.value = false;
});

watch(
  () => props.appliedRules,
  (rules) => {
    if (!rules) return;
    emit('rules-consumed');
  },
  { immediate: true },
);

const reviewLabId = ref('');
watch([() => state.value?.account_scope, () => chosen.value?.id], () => { reviewLabId.value = ''; });

async function activate(review: StrategyReview) {
  if (review.verdict?.status === 'reject' || (review.lab_job_id || '') !== reviewLabId.value) return;
  if (!props.isSuperadmin || !state.value || !chosen.value || chosen.value.read_only_benchmark) return;
  const expected = review.baseline?.id ?? null;
  const versionId = review.candidate.id;
  const accountScope = review.account_scope;
  const mode = state.value.account_mode.toUpperCase();
  await perform(async () => {
    const summary = [t('admin.strategy.workbenchConfirm', undefined, { name: review.candidate.name, mode }), accountScope];
    if (review.diff) {
      summary.push(t('admin.strategy.workbenchReviewChanges', undefined, {
        fields: review.diff.field_diffs.map(row => row.field).join(', ') || '—',
        risks: review.diff.risk_diffs.map(row => row.key).join(', ') || '—',
        lines: review.diff.summary.prompt_diff_lines,
      }));
    }
    if (review.ai_lab) summary.push(t('admin.strategy.reviewLab', undefined, {
      job: review.ai_lab.job_id.slice(0, 8), net: review.ai_lab.net_ai_value_usdt, cost: review.ai_lab.actual_llm_cost_usd,
    }));
    summary.push(...review.gaps.map(gap => t(`admin.strategy.reviewGaps.${gap}`)));
    if (!await ask({
      title: t('admin.strategy.workbenchPublish'),
      desc: summary.join(' '),
      okText: t('admin.strategy.workbenchPublish'),
    })) return;
    if (!mounted || selected.value !== versionId || state.value?.account_scope !== accountScope
        || (review.lab_job_id || '') !== reviewLabId.value || state.value.active_version !== expected) throw new Error(t('admin.strategy.reviewError'));
    const idemKey = (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    await api(`${root}/activation`, {
      method: 'POST',
      body: JSON.stringify({
        expected_version: expected, version_id: versionId, account_scope: accountScope,
        review_id: review.review_id, job_id: review.job_id, lab_job_id: review.lab_job_id, idempotency_key: idemKey,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

async function executeRollback(opts: { steps?: number; targetVersionId?: string | null }) {
  if (!props.isSuperadmin || !state.value) return;
  const expected = state.value.active_version;
  const accountScope = state.value.account_scope;
  if (!await ask({
    title: t('admin.strategy.workbenchRollback'),
    desc: t('admin.strategy.workbenchRollbackConfirm'),
    okText: t('admin.strategy.workbenchRollback'),
  })) return;
  await perform(async () => {
    await api(`${root}/rollback`, {
      method: 'POST',
      body: JSON.stringify({
        account_scope: accountScope,
        expected_version: expected,
        steps: opts.steps || 1,
        target_version_id: opts.targetVersionId ?? null,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function saveAccountRiskOverrides() {
  return perform(async () => {
    if (!props.isSuperadmin || !state.value) return;
    const parsed = parseRiskOverridesInput(riskOverridesInput.value, { allowNull: true }) || {};
    await api(`${root}/risk-overrides`, {
      method: 'PUT',
      body: JSON.stringify({
        account_scope: state.value.account_scope,
        overrides: parsed,
        replace: true,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function clearAccountRiskOverrides() {
  return perform(async () => {
    if (!props.isSuperadmin || !state.value) return;
    await api(`${root}/risk-overrides`, {
      method: 'PUT',
      body: JSON.stringify({
        account_scope: state.value.account_scope,
        overrides: {},
        replace: true,
      }),
    });
    riskOverridesInput.value = '';
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

async function pollReplayJob(jobId: string) {
  clearTimeout(poll);
  if (pollingJob.value) return;
  pollingJob.value = true;
  try {
    const next = await api<ReplayJob>(`${root}/replays/${jobId}`);
    if (!mounted || !matchesReplay(next, jobId, state.value?.account_scope)) return;
    job.value = next;
    if (mounted && job.value.status === 'running') {
      poll = setTimeout(() => void pollReplayJob(jobId), 3000);
    }
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    pollingJob.value = false;
  }
}

async function inspect(jobId: string) {
  await pollReplayJob(jobId);
}

async function confirmModelRun(title: string, ids: string[]) {
  const snapshot = state.value;
  if (!snapshot || !ids.length) return false;
  const accepted = await ask({
    title, desc: [snapshot.account_scope, ...ids, t('admin.strategy.modelCostConfirm')].join(' · '),
  });
  return accepted && mounted && state.value === snapshot && selected.value === ids[0];
}

function startReplay() {
  return perform(async () => {
    const news = replayNews.value;
    const ids = [selected.value, replayComparison.value].filter(Boolean);
    if (!await confirmModelRun(t('admin.strategy.workbenchBacktest'), ids)
        || (ids[1] ?? '') !== replayComparison.value || news !== replayNews.value) return;
    const result = await api(`${root}/replays`, {
      method: 'POST',
      body: JSON.stringify({
        version_ids: ids,
        news_events: replayNews.value,
        symbols: symbols.value.split(/[,\s]+/).filter(Boolean),
        start: start.value,
        end: end.value,
        use_calibrated_costs: useCalibratedCosts.value,
        require_mark: requireMark.value,
        anonymization_mode: replayAnonMode.value,
        repeat_trials: replayRepeatTrials.value,
        cache_policy: replayCachePolicy.value,
        max_llm_calls: replayMaxLlmCalls.value,
      }),
    }) as ReplayJob;
    await load();
    await inspect(result.id);
  });
}

function gradBadgeClass(status: string): string {
  if (status === 'ready' || status === 'already_enabled') return 'badge-up';
  if (status === 'not_recommended') return 'badge-down';
  return 'badge-warn';
}

function gradStatusLabel(status: string): string {
  if (status === 'ready') return t('admin.strategy.workbenchGradStatusReady');
  if (status === 'already_enabled') return t('admin.strategy.workbenchGradStatusEnabled');
  if (status === 'not_recommended') return t('admin.strategy.workbenchGradStatusNotRec');
  return t('admin.strategy.workbenchGradStatusNeedsData');
}

function openReplayAttribution(jobId: string) {
  return perform(async () => {
    const scope = state.value?.account_scope;
    const attr = await api(`${root}/replays/${jobId}/attribution`) as ReplayAttributionPayload;
    if (!mounted || !scope || scope !== state.value?.account_scope) return;
    replayDrawerTitle.value = t('admin.strategy.workbenchAttributionTitle', undefined, { id: jobId.slice(0, 8) });
    replayDrawerAttribution.value = attr;
    replayDrawerRawArms.value = matchesReplay(job.value, jobId, scope) ? job.value.report?.arms || [] : [];
    replayDrawerOpen.value = true;
  });
}

function startShadow() {
  return perform(async () => {
    if (!props.isSuperadmin || !selected.value || !state.value) return;
    if (!await confirmModelRun(t('admin.strategy.workbenchShadowTitle'), [selected.value])) return;
    await api(`${root}/shadow/start`, {
      method: 'POST',
      body: JSON.stringify({
        account_scope: state.value.account_scope,
        candidate_version_id: selected.value,
        replace: true,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function stopShadow() {
  return perform(async () => {
    if (!props.isSuperadmin) return;
    await api(`${root}/shadow/stop`, { method: 'POST' });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function startShadowArmNow() {
  return perform(async () => {
    if (!props.isSuperadmin || !selected.value || !state.value) return;
    if (!await confirmModelRun(t('admin.strategy.workbenchShadowTitle'), [selected.value])) return;
    await api(`${root}/shadow/arms`, {
      method: 'POST',
      body: JSON.stringify({
        account_scope: state.value.account_scope,
        candidate_version_id: selected.value,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function stopShadowArmNow(armId: string) {
  return perform(async () => {
    if (!props.isSuperadmin || !armId) return;
    stoppingArmId.value = armId;
    try {
      await api(`${root}/shadow/arms/${encodeURIComponent(armId)}/stop`, { method: 'POST' });
      await load();
      emit('changed');
      toast.ok(t('admin.strategy.savedToast'));
    } finally {
      stoppingArmId.value = '';
    }
  });
}

const whatIfLimit = ref(100);
const whatIfCostBps = ref(12);
const applyingWhatIfPolicy = ref('');

function refreshWhatIfExits() {
  return perform(async () => {
    runningWhatIf.value = true;
    try {
      const qs = new URLSearchParams({
        limit: String(whatIfLimit.value),
        cost_bps: String(whatIfCostBps.value),
      });
      whatIfReport.value = await api(`${root}/what-if-exits?${qs.toString()}`) as WhatIfExitReport;
    } finally {
      runningWhatIf.value = false;
    }
  });
}

function applyWhatIfToDraft(policy: string) {
  return perform(async () => {
    if (!props.isSuperadmin || applyingWhatIfPolicy.value) return;
    applyingWhatIfPolicy.value = policy;
    try {
      await api(`${root}/what-if-exits/apply-draft`, {
        method: 'POST',
        body: JSON.stringify({ policy }),
      });
      await load();
      emit('changed');
      toast.ok(t('admin.strategy.workbenchWhatIfAppliedToast'));
    } finally {
      applyingWhatIfPolicy.value = '';
    }
  });
}

const route = useRoute();
async function initializeWorkbench() {
  await perform(load);
  if (!mounted || !state.value) return;
  if (props.importedVersion) {
    selected.value = props.importedVersion;
    diffDrawerOpen.value = true;
    emit('import-reviewed');
    return;
  }
  if (route.query.cycle_at !== undefined) {
    const window = replayWindow(route.query.cycle_version, route.query.cycle_at, state.value?.versions || []);
    if (!window) {
      selected.value = '';
      toast.err(t('admin.strategy.workbenchMissingCycle'));
      return;
    }
    selected.value = window.version;
    start.value = window.start;
    end.value = window.end;
    document.getElementById('strategy-replay')?.scrollIntoView();
    return;
  }
  const replay = route.query.replay;
  if (typeof replay === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(replay)) {
    await openReplayAttribution(replay);
  }
}
onMounted(initializeWorkbench);
onUnmounted(() => {
  mounted = false;
  clearTimeout(poll);
});
</script>

<template>
  <div class="workbench" :class="{ 'is-research': sectionMode === 'research' }">
    <section v-if="!state && loadError" class="card workshop-panel" role="alert">
      <p>{{ t('admin.strategy.actionFailed', undefined, { msg: loadError }) }}</p>
      <div class="workshop-actions">
        <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="initializeWorkbench">
          {{ t('common.retry') }}
        </button>
      </div>
    </section>
    <!-- Active Version & Multi-step Rollback -->
    <section v-if="state" class="card workshop-panel">
      <div class="workshop-hero">
        <div class="workshop-hero-main">
          <div class="workshop-eyebrow">
            <span>{{ t('admin.strategy.workbenchActive') }} · {{ state.account_mode.toUpperCase() }}</span>
            <span v-if="active" class="badge badge-up">{{ t('admin.strategy.workbenchActiveBadge') }}</span>
            <span v-if="active?.read_only_benchmark" class="badge mono">{{ t('admin.strategy.workbenchBenchmarkBadge') }}</span>
          </div>
          <h2 v-if="active" class="workshop-hero-title">{{ active.name }}</h2>
          <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchLegacy') }}</p>
          <p v-if="active?.hypothesis" class="workshop-muted">{{ active.hypothesis }}</p>
        </div>
        <div class="workshop-hero-actions">
          <a v-if="showResearchSections && sectionMode !== 'research'" href="#strategy-replay" class="btn btn-ghost btn-sm">{{ t('admin.strategy.workbenchBacktest') }}</a>
          <a v-if="showResearchSections" href="#strategy-shadow" class="btn btn-ghost btn-sm">{{ t('admin.strategy.workbenchShadowTitle') }}</a>
          <RouterLink v-if="chosen" class="btn btn-ghost btn-sm"
            :to="{ path: '/admin/agent', query: { prompt: t('admin.strategy.hubResearchDraft', undefined, { id: chosen.id }) } }">
            {{ t('admin.strategy.hubResearchReview') }}
          </RouterLink>
        </div>
      </div>

      <div v-if="active" class="workshop-meta-row">
        <span class="badge">{{ t('admin.strategy.workbenchMode.llm_portfolio_v2') }}</span>
        <span class="badge">{{ t('admin.strategy.workbenchCadence', undefined, { minutes: active.cadence_minutes }) }}</span>
        <span v-if="state.active_model_status?.effective_model || active.model_binding?.model" class="badge mono">
          {{ state.active_model_status?.effective_model || active.model_binding?.model }}
        </span>
        <span v-if="state.active_model_status?.status === 'follow_active'" class="badge">
          {{ t('admin.strategy.workbenchModelFollow') }}
        </span>
        <span v-if="state.active_prompt_status" class="badge mono"
          :class="state.active_prompt_status.status === 'ok' ? 'badge-up' : 'badge-warn'">
          {{ t('admin.strategy.boundProfile') }} · {{ state.active_prompt_status.effective || state.active_prompt_status.bound || '—' }}
          <template v-if="state.active_prompt_status.status === 'different_default'">
            · {{ t('admin.strategy.libraryDefault') }} {{ state.active_prompt_status.default }}
          </template>
          <template v-else-if="state.active_prompt_status.status === 'unavailable'">
            · {{ t('admin.strategy.invalidProfile') }}
          </template>
        </span>
      </div>

      <div v-if="active && (state.active_model_status?.status === 'fallback_active' || state.active_model_status?.status === 'unavailable')" class="workshop-alert-row">
        <span v-if="state.active_model_status?.status === 'fallback_active'" class="badge badge-warn">
          {{ t('admin.strategy.workbenchModelFallback') }}
        </span>
        <span v-else class="badge badge-down">
          {{ t('admin.strategy.workbenchModelUnavailable') }}
        </span>
      </div>

      <div class="workshop-selector-box">
        <div class="workshop-selector-head">
          <label for="wb-version-select" class="workshop-selector-label">
            {{ t('admin.strategy.workbenchVersion') }}
            <span class="workshop-muted mono">({{ visibleVersionOptions.length }}/{{ versionOptions.length }})</span>
          </label>
          <label v-if="hiddenAutoUpgradeCount > 0 || !hideAutoUpgrades" class="workshop-filter-check">
            <input v-model="hideAutoUpgrades" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchHideAutoUpgrades', undefined, { count: autoUpgradeIds.size }) }}</span>
          </label>
        </div>

        <select id="wb-version-select" v-model="selected" class="field" :aria-label="t('admin.strategy.workbenchVersion')">
          <option value="">{{ t('admin.strategy.workbenchSelect') }}</option>
          <option v-for="version in visibleVersionOptions" :key="version.id" :value="version.id">
            {{ formatVersionOption(version) }}
          </option>
        </select>

        <div class="workshop-toolbar">
          <div class="workshop-actions">
            <button v-if="chosen" type="button" class="btn btn-ghost btn-sm" :aria-pressed="favoriteIds.includes(chosen.id)" @click="toggleFavorite(chosen.id)">
              {{ t(favoriteIds.includes(chosen.id) ? 'admin.strategy.hubUnfavorite' : 'admin.strategy.hubFavorite') }}
            </button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="!selected" @click="diffDrawerOpen = true">
              {{ t('admin.strategy.workbenchInspectDiff') }}
            </button>
            <button
              v-if="isSuperadmin && chosen"
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="busy"
              @click="openCloneForm"
            >
              {{ t('admin.strategy.cloneVersionBtn') }}
            </button>
            <button
              v-if="chosen && !chosen.read_only_benchmark"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="openExportModal('strategy', chosen.id, chosen.name)"
            >
              {{ t('admin.strategy.hubExportBtn') }}
            </button>
            <RouterLink
              v-if="selected"
              :to="{ path: '/admin/agent', query: buildAskAgentVersionQuery({ id: selected }) }"
              class="btn btn-ghost btn-sm"
            >
              {{ t('admin.strategy.workbenchAskAgent') }}
            </RouterLink>
          </div>
          <div v-if="isSuperadmin && rollbackVersionIds.length" class="workshop-rollback-row">
            <span class="workshop-muted">{{ t('admin.strategy.workbenchRollbackStepsLabel') }}</span>
            <select v-model.number="rollbackStepsCount" class="field workshop-steps-select" :aria-label="t('admin.strategy.workbenchRollbackSteps')">
              <option v-for="idx in rollbackVersionIds.length" :key="idx" :value="idx">
                {{ idx }}
              </option>
            </select>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="executeRollback({ steps: rollbackStepsCount })">
              {{ t('admin.strategy.workbenchRollback') }}
            </button>
          </div>
        </div>

        <div v-if="chosen?.source_meta?.package_id" class="workshop-source-row">
          <span class="badge mono">
            {{ t('admin.strategy.hubSourceBadge', undefined, { id: chosen.source_meta.package_id, ver: chosen.source_meta.package_version || '1.0.0' }) }}
            · {{ chosen.source_meta.author_name }}
            <span v-if="chosen.source_meta.signature_status">
              · {{ t(`admin.strategy.hubSignature.${chosen.source_meta.signature_status}`) }}
            </span>
          </span>
        </div>
      </div>

      <div class="workshop-collapsibles">
        <WorkbenchLineageSidebar
          :versions="versionOptions"
          :selected-id="selected"
          :active-id="state.active_version"
          :favorite-ids="favoriteIds"
          @select="selected = $event"
          @compare-parent="compareWithParent"
        />

        <WorkbenchEffectiveSettingsCard
          v-if="chosen"
          :version-id="chosen.id"
          :effective-settings="effectiveSettings"
          :loading="loadingEffective"
          @load="loadEffectiveSettings"
        />

        <details v-if="chosen?.suite" class="workshop-collapse-box">
          <summary>{{ t('admin.strategy.suiteSnapshot') }} · {{ chosen.id.slice(0, 8) }}</summary>
          <p class="workshop-muted">{{ t('admin.strategy.suiteSummary', undefined, {
            risk: chosen.suite_summary?.risk_count || 0, prompt: chosen.suite_summary?.prompt_chars || 0,
            council: chosen.suite_summary?.council_roles.join(', ') || '—',
          }) }}</p>
          <pre tabindex="0" class="mono" style="white-space:pre-wrap;overflow-wrap:anywhere">{{ JSON.stringify({
            mode: chosen.mode, cadence_minutes: chosen.cadence_minutes,
            exit_policy: chosen.exit_policy, council_enabled: chosen.council_enabled,
            ...chosen.suite, risk: chosen.risk_snapshot,
          }, null, 2) }}</pre>
        </details>

        <WorkbenchRuntimeStrip v-if="runtimeDiag" :runtime-diag="runtimeDiag" />
      </div>

      <WorkbenchCloneModal
        v-if="isSuperadmin && chosen"
        :open="cloneOpen"
        :parent="chosen"
        :busy="busy"
        @close="cloneOpen = false"
        @submit="submitCloneVersion"
      />

      <StrategyReviewPanel
        v-if="showPublishSections && chosen && !chosen.read_only_benchmark && chosen.id !== state.active_version"
        :key="state.account_scope + '/' + chosen.id"
        :state="state" :candidate="chosen.id" :lab-job-id="reviewLabId" :busy="busy" :can-publish="isSuperadmin" @refresh="perform(load)" @publish="activate"
      />

      <div v-if="showPublishSections && historyEntries.length" class="workshop-history">
        <div class="workshop-history-head">
          <span class="workshop-sub">{{ t('admin.strategy.workbenchRollbackHistoryTitle') }}</span>
          <span class="workshop-muted mono">{{ historyEntries.length }}</span>
        </div>
        <div class="workshop-table">
          <table class="table workshop-history-table" :aria-label="t('admin.strategy.workbenchRollbackHistoryTitle')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchHistoryColAction') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchHistoryColChange') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchHistoryColTime') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchHistoryColReview') }}</th>
                <th scope="col" class="text-right">{{ t('admin.strategy.workbenchHistoryColOps') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(entry, idx) in historyEntries" :key="`${entry.at}-${idx}`">
                <td>
                  <span class="badge" :class="historyActionClass(entry.action)" :title="entry.action || 'activate'">
                    {{ historyActionLabel(entry.action) }}
                  </span>
                </td>
                <td class="mono whitespace-nowrap">
                  {{ entry.from_version ? entry.from_version.slice(0, 8) : 'default' }} → <strong>{{ entry.to_version ? entry.to_version.slice(0, 8) : 'default' }}</strong>
                </td>
                <td class="mono whitespace-nowrap workshop-muted">
                  {{ fmtDateTime(entry.at, activeTz) }} · {{ entry.actor || '—' }}
                </td>
                <td>
                  <details v-if="entry.review" class="min-w-0">
                    <summary class="cursor-pointer">{{ t('admin.strategy.reviewRecord') }}</summary>
                    <StrategyReviewPanel :state="state" :candidate="entry.review.candidate.id" :recorded="entry.review" />
                    <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="draftFromReview(entry.review)">
                      {{ t('admin.strategy.draftFromReview') }}
                    </button>
                  </details>
                  <span v-else class="workshop-muted">{{ t('admin.strategy.reviewNotRecorded') }}</span>
                </td>
                <td class="text-right whitespace-nowrap">
                  <button
                    v-if="isSuperadmin && entry.from_version && rollbackVersionIds.includes(entry.from_version)"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="busy"
                    @click="executeRollback({ targetVersionId: entry.from_version })"
                  >
                    {{ t('admin.strategy.workbenchRollbackToThis') }}
                  </button>
                  <span v-else class="workshop-muted">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- New Pure-AI Strategy Draft -->
    <section v-if="isSuperadmin && showResearchSections" class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchNew') }} · {{ t('admin.strategy.workbenchMode.llm_portfolio_v2') }}</h2>
      <p class="workshop-muted">{{ t('admin.strategy.aiOnlyExecution') }}</p>
      <form class="workshop-fields" @submit.prevent="saveVersion">
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchName') }}
          <input v-model="name" class="field" maxlength="80" required />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchParent') }}
          <select v-model="parentVersionId" class="field" :aria-label="t('admin.strategy.workbenchParent')">
            <option value="">{{ t('admin.strategy.workbenchParentNone') }}</option>
            <option v-for="v in state?.versions || []" :key="v.id" :value="v.id">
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
          <button type="submit" class="btn btn-primary" :disabled="busy || !name.trim()">
            {{ t('admin.strategy.workbenchSave') }}
          </button>
        </div>
      </form>
    </section>

    <!-- Account Risk Overrides -->
    <section v-if="accountRiskState && showResearchSections" class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchAccountRiskTitle', undefined, { scope: accountRiskState.account_scope }) }}</h2>
      <div v-if="hasAccountRiskRows" class="workshop-table">
        <table class="table" :aria-label="t('admin.strategy.workbenchAccountRiskTitle', undefined, { scope: accountRiskState.account_scope })">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.workbenchAccountRiskKey') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchAccountRiskValue') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchAccountRiskBaseline') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(val, key) in accountRiskState.overrides" :key="key">
              <th scope="row" class="mono">{{ key }}</th>
              <td class="mono num">{{ accountRiskState.effective[key] ?? val }}</td>
              <td class="mono num">{{ accountRiskState.global_baseline[key] ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchAccountRiskEmpty') }}</p>

      <div v-if="isSuperadmin" class="workshop-fields">
        <label class="workshop-field workshop-wide">
          {{ t('admin.strategy.workbenchRiskOverridesJson') }}
          <textarea
            v-model="riskOverridesInput"
            class="field mono"
            rows="2"
            autocomplete="off"
            spellcheck="false"
            :placeholder="t('admin.strategy.workbenchRiskOverridesHint')"
          />
        </label>
        <div class="workshop-actions workshop-wide">
          <button type="button" class="btn btn-primary btn-sm" :disabled="busy" @click="saveAccountRiskOverrides">
            {{ t('admin.strategy.workbenchAccountRiskSave') }}
          </button>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="clearAccountRiskOverrides">
            {{ t('admin.strategy.workbenchAccountRiskClear') }}
          </button>
        </div>
      </div>
    </section>

    <!-- Backtest & Attribution -->
    <section id="strategy-replay" class="card workshop-panel workshop-replay-section">
      <h2>{{ t('admin.strategy.workbenchBacktest') }}</h2>
      <p v-if="chosen" class="mono workshop-chosen-line">{{ chosen.name }} · {{ chosen.id }}</p>
      <p>{{ t('admin.strategy.workbenchReplayNotice') }}</p>
      <form v-if="isSuperadmin" class="workshop-fields" @submit.prevent="startReplay">
        <label v-if="sectionMode === 'research'" class="workshop-field workshop-wide">
          {{ t('admin.strategy.workbenchVersion') }}
          <select v-model="selected" class="field" :aria-label="t('admin.strategy.workbenchVersion')">
            <option value="">{{ t('admin.strategy.workbenchSelect') }}</option>
            <option v-for="version in visibleVersionOptions" :key="version.id" :value="version.id">
              {{ formatVersionOption(version) }}
            </option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchCompare') }}
          <select v-model="compare" class="field" :disabled="replayNews === 'compare'" :aria-label="t('admin.strategy.workbenchCompare')">
            <option value="">{{ t('admin.strategy.workbenchSingle') }}</option>
            <option v-for="version in comparisons" :key="version.id" :value="version.id">
              {{ version.name }} · {{ version.id.slice(0, 8) }}
            </option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchNewsReplay') }}
          <select v-model="replayNews" :disabled="!newsSupported" class="field" :aria-label="t('admin.strategy.workbenchNewsReplay')">
            <option value="off">{{ t('admin.strategy.workbenchNewsOff') }}</option>
            <option value="context">{{ t('admin.strategy.workbenchNewsOn') }}</option>
            <option value="compare">{{ t('admin.strategy.workbenchNewsCompare') }}</option>
          </select>
          <small v-if="!newsSupported">{{ t('admin.strategy.workbenchNewsV2Only') }}</small>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchSymbols') }}
          <input v-model="symbols" class="field mono" placeholder="BTC, ETH" />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchStart') }}
          <input v-model="start" class="field" type="date" required />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchEnd') }}
          <input v-model="end" class="field" type="date" required />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.replayAnonModeLabel') }}
          <select v-model="replayAnonMode" class="field" :aria-label="t('admin.strategy.replayAnonModeLabel')">
            <option value="raw">{{ t('admin.strategy.replayAnonRaw') }}</option>
            <option value="blind">{{ t('admin.strategy.replayAnonBlind') }}</option>
            <option value="both">{{ t('admin.strategy.replayAnonBoth') }}</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.replayRepeatTrialsLabel') }}
          <select v-model.number="replayRepeatTrials" class="field" :aria-label="t('admin.strategy.replayRepeatTrialsLabel')">
            <option :value="1">1</option>
            <option :value="3">3</option>
            <option :value="5">5</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.replayCachePolicyLabel') }}
          <select v-model="replayCachePolicy" class="field" :aria-label="t('admin.strategy.replayCachePolicyLabel')">
            <option value="reuse">{{ t('admin.strategy.replayCacheReuse') }}</option>
            <option value="bypass">{{ t('admin.strategy.replayCacheBypass') }}</option>
            <option value="refresh">{{ t('admin.strategy.replayCacheRefresh') }}</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.replayMaxLlmCallsLabel') }}
          <input v-model.number="replayMaxLlmCalls" class="field mono" type="number" inputmode="numeric" min="10" max="2000" step="10" />
        </label>
        <div class="workshop-actions workshop-wide">
          <label class="workshop-rollback-row">
            <input v-model="useCalibratedCosts" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchUseCalibratedCosts') }}</span>
          </label>
          <label class="workshop-rollback-row">
            <input v-model="requireMark" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchRequireMark') }}</span>
          </label>
        </div>
        <div class="workshop-actions workshop-wide">
          <button type="submit" class="btn btn-primary" :disabled="busy || !chosen || replayComparison === selected || start >= end">
            {{ t('admin.strategy.workbenchRun') }}
          </button>
        </div>
      </form>
      <p class="workshop-muted">{{ t('admin.strategy.workbenchReplayScope') }}</p>
      <div class="workshop-actions">
        <button v-for="run in state?.replays || []" :key="run.id" type="button" class="btn btn-ghost"
          :disabled="pollingJob" @click="inspect(run.id)">
          {{ run.request.start }} · {{ run.id.slice(0, 6) }} · {{ t(`admin.strategy.workbenchStatus.${run.status}`) }}
        </button>
      </div>
      <p v-if="job" role="status">
        {{ t(`admin.strategy.workbenchStatus.${job.status}`) }} · {{ job.id.slice(0, 8) }}
        <span v-if="job.status === 'running'"> · {{ t('admin.strategy.workbenchSteps', undefined, { count: job.steps }) }}</span>
      </p>
      <p v-if="job?.error" role="alert">{{ job.error }}</p>
      <template v-if="job?.report">
        <div class="workshop-actions">
          <span>{{ job.report.symbols.join(', ') }}</span>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="openReplayAttribution(job.id)">
            {{ t('admin.strategy.workbenchAttributionBtn') }}
          </button>
        </div>
        <div class="workshop-table">
          <table class="table" :aria-label="t('admin.strategy.workbenchBacktest')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchVersion') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchNet') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchDrawdown') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchTrades') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFees') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchSharpe') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchProfitFactor') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchPayoffRatio') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFunding') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchModelCost') }}</th>
                <th v-if="showsGuardCount" scope="col">
                  {{ t('admin.strategy.workbenchGuardBlocked') }}
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(arm, index) in job.report.arms" :key="replayArmKey(arm, index)">
                <th scope="row">
                  {{ arm.name }} · {{ arm.version_id.slice(0, 8) }}<span v-if="arm.model"> · {{ arm.model }}</span>
                  <span v-if="job.request.news_events && job.request.news_events !== 'off'">
                    · {{ t(arm.news_events_enabled ? 'admin.strategy.workbenchNewsOn' : 'admin.strategy.workbenchNewsOff') }}
                  </span>
                </th>
                <td>{{ arm.metrics.total_return_pct }}%</td>
                <td>{{ arm.metrics.max_drawdown_pct }}%</td>
                <td>{{ arm.metrics.total_trades }}</td>
                <td>{{ arm.metrics.fees_usdt }} USDT</td>
                <td>{{ arm.metrics.sharpe_ratio ?? '—' }}</td>
                <td>{{ arm.metrics.losing_trades ? arm.metrics.profit_factor ?? '—' : '—' }}</td>
                <td>{{ arm.metrics.payoff_ratio ?? '—' }}</td>
                <td>
                  {{ arm.metrics.funding_symbols_supplied ? arm.metrics.funding_usdt ?? '—' : '—' }}
                  <small v-if="arm.metrics.funding_symbols_supplied != null">
                    ({{ arm.metrics.funding_symbols_supplied }}/{{ job.report.symbols.length }})
                  </small>
                </td>
                <td>{{ arm.token_usage?.estimated_cost_usd ?? '—' }}</td>
                <td v-if="showsGuardCount">
                  {{ arm.decisions.entry_guard_blocked ?? '—' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="regimeMatrix.length" class="workshop-table">
          <h3 class="workshop-sub">{{ t('admin.strategy.workbenchRegimeMatrix') }}</h3>
          <table class="table" :aria-label="t('admin.strategy.workbenchRegimeMatrix')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.decisions.traceRegime') }}</th>
                <th v-for="(arm, index) in job.report.arms" :key="replayArmKey(arm, index)" scope="col">
                  {{ arm.name }} · {{ arm.version_id.slice(0, 8) }}
                  {{ t(arm.news_events_enabled ? 'admin.strategy.workbenchNewsOn' : 'admin.strategy.workbenchNewsOff') }}
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in regimeMatrix" :key="row.regime">
                <th scope="row">{{ row.regime }}</th>
                <td v-for="(bucket, index) in row.buckets" :key="index" class="mono num">
                  <template v-if="bucket">{{ bucket.trades }} · {{ bucket.win_rate_pct }}% · {{ bucket.net_pnl_usdt }}</template>
                  <template v-else>—</template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <details v-for="(arm, index) in job.report.arms" :key="replayArmKey(arm, index)" class="workshop-table">
          <summary>{{ t('admin.strategy.hubRolling') }} · {{ arm.name }} · {{ t(arm.news_events_enabled ? 'admin.strategy.workbenchNewsOn' : 'admin.strategy.workbenchNewsOff') }}</summary>
          <p>{{ t('admin.strategy.hubRollingNote') }}</p>
          <table v-if="arm.rolling_validation?.length" class="table" :aria-label="t('admin.strategy.hubRolling')">
            <thead><tr>
              <th scope="col">{{ t('admin.strategy.hubTestStart') }}</th>
              <th scope="col">{{ t('admin.strategy.hubTrainReturn') }}</th>
              <th scope="col">{{ t('admin.strategy.hubTestReturn') }}</th>
            </tr></thead>
            <tbody>
              <tr v-for="row in arm.rolling_validation" :key="row.test_start">
                <th scope="row">{{ row.test_start }}</th>
                <td class="mono num">{{ row.train_pct }}%</td>
                <td class="mono num">{{ row.test_pct }}%</td>
              </tr>
            </tbody>
          </table>
          <p v-else>{{ t('admin.strategy.hubShortReplay') }}</p>
        </details>
        <details v-if="job.report.market_study">
          <summary>{{ t('admin.strategy.hubMarketStudy') }}</summary>
          <p class="workshop-muted">{{ t('admin.strategy.hubStudyNote') }}</p>
          <div v-for="(study, symbol) in job.report.market_study" :key="symbol" class="mono">
            <strong>{{ symbol }} · n = {{ study.samples ?? '—' }}</strong>
            <p v-if="study.samples == null">{{ t('admin.strategy.hubStudyMissing') }}</p>
            <div class="workshop-actions">
              <span v-for="h in ['4', '12', '24']" :key="h">{{ h }}h · {{ study.momentum_rank_ic?.[h] ?? '—' }}</span>
            </div>
            <ol>
              <li v-for="entry in study.transitions" :key="entry.at_ms">{{ fmtDateTime(entry.at_ms, activeTz) }} · {{ entry.state }}</li>
            </ol>
          </div>
        </details>
        <details>
          <summary>{{ t('admin.strategy.workbenchDataNotes') }}</summary>
          <p v-if="job.report.data_from && job.report.data_until_exclusive">
            {{ t('admin.strategy.workbenchMarketRange', undefined, { start: job.report.data_from, end: job.report.data_until_exclusive }) }}
          </p>
          <p v-if="!job.report.market_manifest">{{ t('admin.strategy.workbenchNoManifest') }}</p>
          <div v-for="(source, symbol) in job.report.market_manifest" :key="symbol" class="mono break-all">
            <strong>{{ symbol }}</strong> · SHA-256 {{ source.sha256 }}
            <div class="workshop-actions">
              <span v-for="(count, series) in source.counts" :key="series" :class="{ 'badge badge-warn': !count }">{{ series }} · {{ count }}</span>
            </div>
          </div>
          <ul><li v-for="note in job.report.limitations" :key="note">{{ note }}</li></ul>
        </details>
        <p v-if="!job.request.news_events || job.request.news_events === 'off'">{{ t('admin.strategy.workbenchLimits') }}</p>
        <p v-else-if="!job.report.arms.some(arm => arm.news_events_enabled)" role="alert">
          {{ t('admin.strategy.workbenchNewsInvalid') }}
        </p>
        <p v-else-if="job.report.arms.some(arm => arm.news_events_enabled && !arm.decisions.model_batches)">
          {{ t('admin.strategy.workbenchNewsNoModel') }}
        </p>
        <p v-else>
          {{ t('admin.strategy.workbenchNewsLimits') }}
          <span v-if="!job.report.arms.some((arm) => arm.decisions.news_context_windows)">
            {{ t('admin.strategy.workbenchNewsNoCoverage') }}
          </span>
        </p>
      </template>
    </section>

    <!-- Pure-AI Inference Preflight, Replay Attribution & Forward Shadow Panel -->
    <WorkbenchAiLabPanel
      v-if="state && showResearchSections"
      :state="state"
      :chosen="chosen"
      :compare-id="replayComparison"
      @evidence="reviewLabId = $event"
      :symbols-text="symbols"
      :start="start"
      :end="end"
      :use-calibrated-costs="useCalibratedCosts"
      :require-mark="requireMark"
      :is-superadmin="isSuperadmin"
      :live-forward-ai="runtimeDiag?.live_forward_ai_attribution || null"
    />

    <!-- Parallel Shadow Runner -->
    <section id="strategy-shadow" v-if="state && showPublishSections" class="card workshop-panel">
      <div class="workshop-actions">
        <div>
          <h2>{{ t('admin.strategy.workbenchShadowTitle') }}</h2>
          <p class="workshop-muted">{{ t('admin.strategy.workbenchShadowDesc') }}</p>
        </div>
        <div v-if="isSuperadmin" class="workshop-actions">
          <button type="button" class="btn btn-primary btn-sm" :disabled="busy || !selected" @click="startShadow">
            {{ t('admin.strategy.workbenchShadowStart') }}
          </button>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="busy || !selected" @click="startShadowArmNow">
            {{ t('admin.strategy.workbenchShadowAddArm') }}
          </button>
          <button
            v-if="state.shadow?.status === 'active'"
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="busy"
            @click="stopShadow"
          >
            {{ t('admin.strategy.workbenchShadowStop') }}
          </button>
        </div>
      </div>

      <template v-if="state.shadow">
        <div class="workshop-actions">
          <span class="badge mono" :class="state.shadow.status === 'active' ? 'badge-up' : 'badge-warn'">
            {{ state.shadow.status === 'active' ? t('admin.strategy.workbenchShadowStatusActive') : t('admin.strategy.workbenchShadowStatusStopped') }}
          </span>
          <span class="badge mono">{{ state.shadow.candidate_version_id }}</span>
          <BaseSparkline v-if="shadowEquitySeries.length >= 2" :values="shadowEquitySeries" :width="180" :height="34" />
        </div>
        <div class="workshop-shadow-grid mono num">
          <div><span>{{ t('admin.strategy.workbenchShadowCycles') }}</span><strong>{{ state.shadow.cycles_evaluated }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchShadowEquity') }}</span><strong>{{ state.shadow.virtual_equity }} U</strong></div>
          <div><span>{{ t('admin.strategy.workbenchShadowReturn') }}</span><strong>{{ formatSignedPct(state.shadow.virtual_return_pct) }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchBaselineReturn') }}</span><strong>{{ formatSignedPct(state.shadow.live_return_pct) }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchReturnSpread') }}</span><strong>{{ formatSignedNumber(state.shadow.alpha_vs_live_pct) }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchShadowDrawdown') }}</span><strong>{{ state.shadow.max_drawdown_pct }}%</strong></div>
          <div><span>{{ t('admin.strategy.workbenchShadowDivergences') }}</span><strong>{{ state.shadow.divergence_count }}</strong></div>
        </div>
        <div v-if="(state.shadow.arms || []).length" class="workshop-table">
          <h3 class="workshop-sub">{{ t('admin.strategy.workbenchShadowArmsTitle') }}</h3>
          <table class="table" :aria-label="t('admin.strategy.workbenchShadowArmsTitle')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColId') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColVer') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColStatus') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColCycles') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColReturn') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColAlpha') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColDd') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchShadowArmColTrades') }}</th>
                <th v-if="isSuperadmin" scope="col">{{ t('admin.strategy.workbenchShadowArmColAction') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="arm in state.shadow.arms" :key="arm.arm_id">
                <th scope="row" class="mono">{{ arm.arm_id }}</th>
                <td class="mono">{{ arm.candidate_version_id }}</td>
                <td>
                  <span class="badge mono" :class="shadowArmStatusClass(arm.status)">
                    {{ arm.status }}
                  </span>
                </td>
                <td class="mono num">{{ arm.cycles_evaluated }}</td>
                <td class="mono num">{{ formatSignedPct(arm.virtual_return_pct) }}</td>
                <td class="mono num">{{ formatSignedPct(arm.alpha_vs_live_pct) }}</td>
                <td class="mono num">{{ arm.max_drawdown_pct }}%</td>
                <td class="mono num">{{ arm.total_trades ?? 0 }}</td>
                <td v-if="isSuperadmin">
                  <button
                    v-if="arm.status === 'active'"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="busy || stoppingArmId === arm.arm_id"
                    @click="stopShadowArmNow(arm.arm_id)"
                  >
                    {{ t('admin.strategy.workbenchShadowArmStop') }}
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="(state.shadow.recent_divergences || []).length" class="workshop-table">
          <h3 class="workshop-sub">{{ t('admin.strategy.workbenchShadowLogTitle') }}</h3>
          <table class="table" :aria-label="t('admin.strategy.workbenchShadowLogTitle')">
            <thead>
              <tr>
                <th scope="col">Cycle</th>
                <th scope="col">Symbol</th>
                <th scope="col">Shadow</th>
                <th scope="col">Live</th>
                <th scope="col">Virtual Eq</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(d, idx) in (state.shadow.recent_divergences || []).slice(-10).reverse()" :key="idx">
                <th scope="row" class="mono num">#{{ d.cycle }}</th>
                <td class="mono">{{ d.instId }}</td>
                <td class="mono">{{ d.shadow_action }}</td>
                <td class="mono">{{ d.live_action }}</td>
                <td class="mono num">{{ formatSignedNumber(d.virtual_equity, 2) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchShadowEmpty') }}</p>
    </section>

    <!-- Evidence-based Feature Graduation Advisor -->
    <section v-if="showResearchSections" class="card workshop-panel">
      <div class="workshop-actions">
        <h2>{{ t('admin.strategy.workbenchGradTitle') }}</h2>
      </div>
      <div v-if="graduation?.features?.length" class="workshop-table">
        <table class="table" :aria-label="t('admin.strategy.workbenchGradTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.workbenchGradColFeature') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchGradColCurrent') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchGradColRecommended') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchGradColStatus') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchGradColNote') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="feat in graduation.features" :key="feat.key">
              <th scope="row">
                <div>{{ feat.name }}</div>
                <div class="workshop-muted mono">{{ feat.key }}</div>
              </th>
              <td class="mono num">{{ feat.current_value }}</td>
              <td class="mono num">{{ feat.recommended_value }}</td>
              <td>
                <span class="badge mono" :class="gradBadgeClass(feat.status)">
                  {{ gradStatusLabel(feat.status) }}
                </span>
              </td>
              <td>
                <span>{{ (feat.blockers && feat.blockers.length) ? feat.blockers.join('；') : feat.summary }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchGradEmpty') }}</p>
    </section>

    <!-- What-If Exit Counterfactual Lab -->
    <section v-if="showResearchSections" class="card workshop-panel">
      <div class="workshop-actions">
        <div>
          <h2>{{ t('admin.strategy.workbenchWhatIfTitle') }}</h2>
          <p class="workshop-muted">{{ t('admin.strategy.workbenchWhatIfDesc') }}</p>
        </div>
        <div class="workshop-actions">
          <select v-model.number="whatIfLimit" class="btn btn-ghost btn-sm mono" aria-label="Sample limit">
            <option :value="50">50</option>
            <option :value="100">100</option>
            <option :value="200">200</option>
          </select>
          <select v-model.number="whatIfCostBps" class="btn btn-ghost btn-sm mono" aria-label="Round-trip cost bps">
            <option :value="8">8bps</option>
            <option :value="12">12bps</option>
            <option :value="16">16bps</option>
          </select>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="busy || runningWhatIf"
            @click="refreshWhatIfExits"
          >
            {{ runningWhatIf ? t('admin.strategy.workbenchWhatIfRunning') : t('admin.strategy.workbenchWhatIfRunBtn') }}
          </button>
        </div>
      </div>
      <template v-if="whatIfReport && whatIfReport.evaluated_positions > 0">
        <div class="workshop-shadow-grid mono num">
          <div>
            <span>{{ t('admin.strategy.workbenchWhatIfEvaluated') }}</span>
            <strong>{{ whatIfReport.evaluated_positions }}</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchWhatIfBaselineMeanR') }}</span>
            <strong>{{ formatSignedR(whatIfReport.actual_baseline?.mean_r) }}</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchWhatIfBaselineDd') }}</span>
            <strong>{{ whatIfReport.actual_baseline?.max_drawdown_r ?? 0 }}R</strong>
          </div>
        </div>
        <div class="workshop-table">
          <table class="table" :aria-label="t('admin.strategy.workbenchWhatIfTitle')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColPolicy') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColSamples') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColWr') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColMeanR') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColDeltaR') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColGiveBack') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchWhatIfColDd') }}</th>
                <th v-if="isSuperadmin" scope="col">{{ t('admin.strategy.evoQueueColActions') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="pol in whatIfReport.policies" :key="pol.policy">
                <th scope="row" class="mono">{{ pol.policy }}</th>
                <td class="mono num">{{ pol.sample_count }}</td>
                <td class="mono num">{{ pol.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedR(pol.mean_r) }}</td>
                <td class="mono num">{{ formatSignedR(pol.delta_expectancy_r) }}</td>
                <td class="mono num">{{ pol.avg_give_back_r }}R</td>
                <td class="mono num">{{ pol.max_drawdown_r }}R</td>
                <td v-if="isSuperadmin">
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="busy || applyingWhatIfPolicy === pol.policy"
                    @click="applyWhatIfToDraft(pol.policy)"
                  >
                    {{ t('admin.strategy.workbenchWhatIfApplyDraft') }}
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchWhatIfEmpty') }}</p>
    </section>

    <WorkbenchDiffDrawer
      v-if="diffDrawerOpen"
      :open="diffDrawerOpen"
      :versionId="selected"
      :versions="state?.versions || []"
      :defaultBaseId="state?.active_version"
      @close="diffDrawerOpen = false"
    />

    <WorkbenchReplayDrawer
      v-if="replayDrawerOpen"
      :open="replayDrawerOpen"
      :title="replayDrawerTitle"
      :attribution="replayDrawerAttribution"
      :rawArms="replayDrawerRawArms"
      @close="replayDrawerOpen = false"
    />

    <StrategyPackageExportModal
      v-if="exportModalOpen"
      :open="exportModalOpen"
      :kind="exportKind"
      :targetId="exportTargetId"
      :replay-id="job?.status === 'completed' && job.account_scope === state?.account_scope && job.request.version_ids.includes(exportTargetId) ? job.id : undefined"
      :defaultName="exportDefaultName"
      @close="exportModalOpen = false"
    />
  </div>
</template>

<style scoped>
.workbench, .workshop-panel, .workshop-field, .workshop-history {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--ds-space-3);
  min-width: 0;
  max-width: 100%;
}
.workbench.is-research .workshop-replay-section {
  order: -1;
}
.workshop-panel {
  padding: var(--ds-space-4);
}
.workshop-panel .field,
.workshop-panel select.field,
.workshop-panel input.field {
  min-width: 0;
  max-width: 100%;
  width: 100%;
}
.workshop-chosen-line {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
  overflow-wrap: anywhere;
}
.workshop-fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
  gap: var(--ds-space-4);
  min-width: 0;
}
.workshop-wide {
  grid-column: 1 / -1;
}
.workshop-hero {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ds-space-3);
  min-width: 0;
}
.workshop-hero-main {
  display: grid;
  gap: .35rem;
  min-width: 0;
  max-width: 100%;
}
.workshop-eyebrow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .45rem;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.workshop-hero-title {
  margin: 0;
  font-size: 1.125rem;
  line-height: 1.35;
  overflow-wrap: anywhere;
}
.workshop-hero-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}
.workshop-meta-row,
.workshop-alert-row,
.workshop-source-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: .45rem;
  min-width: 0;
}
.workshop-meta-row .badge,
.workshop-source-row .badge {
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
  height: auto;
  padding-block: 3px;
  line-height: 1.35;
}
.workshop-selector-box {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-1);
  min-width: 0;
  max-width: 100%;
}
.workshop-selector-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: .5rem;
}
.workshop-selector-label {
  font-size: var(--text-xs);
  font-weight: 600;
}
.workshop-filter-check {
  display: inline-flex;
  align-items: center;
  gap: .35rem;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
  cursor: pointer;
}
.workshop-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.workshop-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}
.workshop-rollback-row {
  display: inline-flex;
  align-items: center;
  gap: .4rem;
}
.workshop-steps-select {
  width: 4.2rem;
  padding-inline: .45rem;
}
.workshop-collapsibles {
  display: grid;
  gap: var(--ds-space-2);
}
.workshop-collapse-box {
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  padding: .55rem .8rem;
  background: var(--surface-1);
}
.workshop-collapse-box > summary {
  cursor: pointer;
  font-size: .85rem;
  font-weight: 500;
}
.workshop-history-head {
  display: flex;
  align-items: center;
  gap: .4rem;
}
.workshop-history-table th,
.workshop-history-table td {
  font-size: var(--text-xs);
  vertical-align: middle;
}
.whitespace-nowrap {
  white-space: nowrap;
}
.text-right {
  text-align: right;
}
.workshop-shadow-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--ds-space-2);
}
.workshop-shadow-grid > div {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-2);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.workshop-shadow-grid span,
.workshop-muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.workshop-sub {
  margin: 0 0 var(--sp-2) 0;
  font-size: var(--text-xs);
  font-weight: 600;
}
.workshop-table {
  overflow-x: auto;
}
</style>
