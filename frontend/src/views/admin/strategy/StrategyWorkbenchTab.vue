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
import StrategySuiteFields from './StrategySuiteFields.vue';
import StrategyReviewPanel from './StrategyReviewPanel.vue';
import WorkbenchCloneModal, { type CloneSubmitPayload } from './WorkbenchCloneModal.vue';
import WorkbenchEffectiveSettingsCard from './WorkbenchEffectiveSettingsCard.vue';
import WorkbenchLineageSidebar from './WorkbenchLineageSidebar.vue';
import WorkbenchRuntimeStrip from './WorkbenchRuntimeStrip.vue';
const WorkbenchAiLabPanel = defineAsyncComponent(() => import('./WorkbenchAiLabPanel.vue'));
const WorkbenchDiffDrawer = defineAsyncComponent(() => import('./WorkbenchDiffDrawer.vue'));
const WorkbenchReplayDrawer = defineAsyncComponent(() => import('./WorkbenchReplayDrawer.vue'));
const StrategyPackageExportModal = defineAsyncComponent(() => import('./StrategyPackageExportModal.vue'));
import { formatRulesSummary, type PackageKind, type StrategyRules } from './strategyHubLogic';
import {
  newSuite, suitePayload,
  buildAskAgentVersionQuery,
  extractEquitySeries,
  favoritesFirst,
  matchesReplay,
  formatSignedNumber,
  formatSignedPct,
  formatSignedR,
  parseRiskOverridesInput,
  playbookStateBadgeClass,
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
  type GoldenComparePayload,
  type OpportunityFunnelReport,
  type ParityAuditReport,
  type PlaybooksReport,
  type ReplayArm,
  type ReplayAttributionPayload,
  type ReplayJob,
  type RuntimeDiagnosticsPayload,
  type WhatIfExitReport,
  type WorkbenchPayload,
} from './workbenchLogic';

const props = defineProps<{
  isSuperadmin: boolean;
  importedVersion?: string;
  appliedRules?: StrategyRules | null;
}>();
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
const draftMode = ref<'candidate_portfolio_v3' | 'quant_pure' | 'llm_portfolio_v2'>('candidate_portfolio_v3');

const state = ref<WorkbenchPayload>();
const accountRiskState = ref<AccountRiskOverridesPayload | null>(null);
const parityAudit = ref<ParityAuditReport | null>(null);
const runningParity = ref(false);
const graduation = ref<FeatureGraduationReport | null>(null);
const runningGraduationGolden = ref(false);
const playbooksReport = ref<PlaybooksReport | null>(null);
const funnelReport = ref<OpportunityFunnelReport | null>(null);
const whatIfReport = ref<WhatIfExitReport | null>(null);
const runtimeDiag = ref<RuntimeDiagnosticsPayload | null>(null);
const runningWhatIf = ref(false);
const updatingPlaybook = ref('');
const stoppingArmId = ref('');
const riskOverridesInput = ref('');
const job = ref<ReplayJob>();
const busy = ref(false);
const pollingJob = ref(false);
const loadError = ref('');

const name = ref('');
const parentVersionId = ref('');
const hypothesis = ref('');
const vetoMode = ref<'llm_veto' | 'council_veto' | 'deterministic'>('llm_veto');
const includeRangeRepricing = ref(false);
const allowExperimentalPlaybooks = ref(false);
const dynamicWeightEnabled = ref(false);
const cadence = ref(0);
const exitPolicy = ref<'managed' | ''>('');
const counter4hPolicy = ref<'llm_decides' | 'strict_4h'>('llm_decides');
const councilEnabled = ref(false);
const promptInstruction = ref('');
const draftRiskOverridesInput = ref('');
const draftSuite = ref(newSuite());
const draftRules = ref<StrategyRules | null>(null);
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
const runningGoldenId = ref('');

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
const shadowEquitySeries = computed(() => extractEquitySeries(state.value?.shadow?.equity_curve));
const hasAccountRiskRows = computed(() => Object.keys(accountRiskState.value?.overrides || {}).length > 0);

let poll: ReturnType<typeof setTimeout> | undefined;
let mounted = true;

async function load() {
  try {
    const [wb, ovr, parityRes, gradRes, pbRes, funRes, whatIfRes, diagRes] = await Promise.all([
      api(root) as Promise<WorkbenchPayload>,
      api(`${root}/risk-overrides`).catch(() => null) as Promise<AccountRiskOverridesPayload | null>,
      api(`${root}/parity-audit`).catch(() => null) as Promise<{ audit?: ParityAuditReport | null } | null>,
      api(`${root}/feature-graduation`).catch(() => null) as Promise<{ graduation?: FeatureGraduationReport | null } | null>,
      api(`${root}/playbooks`).catch(() => null) as Promise<PlaybooksReport | null>,
      api(`${root}/opportunity-funnel`).catch(() => null) as Promise<OpportunityFunnelReport | null>,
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
    parityAudit.value = parityRes?.audit || null;
    graduation.value = gradRes?.graduation || null;
    playbooksReport.value = pbRes || null;
    funnelReport.value = funRes || null;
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
  draftMode.value = draft.mode;
  hypothesis.value = draft.hypothesis;
  document.getElementById('strategy-hypothesis')?.focus();
}

function saveVersion() {
  return perform(async () => {
    const parsedRisk = parseRiskOverridesInput(draftRiskOverridesInput.value);
    const isQp = draftMode.value === 'quant_pure';
    const isV3 = draftMode.value === 'candidate_portfolio_v3' || isQp;
    const version = await api(`${root}/versions`, {
      method: 'POST',
      body: JSON.stringify({
        name: name.value.trim(),
        mode: draftMode.value,
        schema_version: draftMode.value,
        ...(draftMode.value === 'candidate_portfolio_v3' ? { veto_mode: vetoMode.value } : {}),
        ...(isV3 ? {
          suite: suitePayload(draftSuite.value, !isQp && vetoMode.value !== 'deterministic'),
          include_range_repricing: includeRangeRepricing.value,
          allow_experimental_playbooks: allowExperimentalPlaybooks.value,
          dynamic_weight_enabled: dynamicWeightEnabled.value,
          ...(draftRules.value ? { rules: draftRules.value } : {}),
        } : {}),
        prompt_instruction: isQp ? null : (promptInstruction.value.trim() || null),
        counter_4h_policy: counter4hPolicy.value,
        council_enabled: isQp ? false : councilEnabled.value,
        cadence_minutes: cadence.value || null,
        exit_policy: exitPolicy.value || null,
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
    draftSuite.value = newSuite();
    draftRules.value = null;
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

function handleApplyFactorRules(rules: StrategyRules) {
  if (draftMode.value === 'llm_portfolio_v2') {
    draftMode.value = 'candidate_portfolio_v3';
  }
  draftRules.value = rules;
}

watch(
  () => props.appliedRules,
  (rules) => {
    if (!rules) return;
    handleApplyFactorRules(rules);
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
  if (ids.every(id => snapshot.versions.some(v => v.id === id && v.mode === 'quant_pure'))) return true;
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

function runParityAuditNow() {
  return perform(async () => {
    if (!props.isSuperadmin || runningParity.value) return;
    runningParity.value = true;
    try {
      const res = await api(`${root}/parity-audit/run?hours=24`, { method: 'POST' }) as { audit?: ParityAuditReport | null };
      parityAudit.value = res?.audit || null;
      toast.ok(t('admin.strategy.savedToast'));
    } finally {
      runningParity.value = false;
    }
  });
}

function runGraduationGoldenCheck() {
  return perform(async () => {
    if (!props.isSuperadmin || runningGraduationGolden.value) return;
    runningGraduationGolden.value = true;
    try {
      const res = await api(`${root}/feature-graduation/golden-check`, { method: 'POST' }) as { graduation?: FeatureGraduationReport | null };
      graduation.value = res?.graduation || null;
      toast.ok(t('admin.strategy.savedToast'));
    } finally {
      runningGraduationGolden.value = false;
    }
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

function updatePlaybookState(playbook: string, targetState: string) {
  return perform(async () => {
    if (!props.isSuperadmin || updatingPlaybook.value) return;
    updatingPlaybook.value = playbook;
    try {
      const updated = await api(`${root}/playbooks/${encodeURIComponent(playbook)}/promote`, {
        method: 'POST',
        body: JSON.stringify({ target_state: targetState }),
      }) as PlaybooksReport;
      playbooksReport.value = updated;
      toast.ok(t('admin.strategy.savedToast'));
    } finally {
      updatingPlaybook.value = '';
    }
  });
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

function runGoldenCompare(scenarioId: string) {
  return perform(async () => {
    runningGoldenId.value = scenarioId;
    try {
      const res = await api(`${root}/golden-scenarios/${encodeURIComponent(scenarioId)}/compare`, {
        method: 'POST',
      }) as GoldenComparePayload;
      replayDrawerTitle.value = res.scenario.title;
      replayDrawerAttribution.value = res.attribution;
      replayDrawerRawArms.value = [res.legacy, res.v2];
      replayDrawerOpen.value = true;
    } finally {
      runningGoldenId.value = '';
    }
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
  <div class="workbench">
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
      <div>
        <h2>{{ t('admin.strategy.workbenchActive') }} · {{ state.account_mode.toUpperCase() }}</h2>
        <p v-if="active">
          {{ active.name }} · {{ t(`admin.strategy.workbenchMode.${active.mode}`) }} ·
          {{ t('admin.strategy.workbenchCadence', undefined, { minutes: active.cadence_minutes }) }} ·
          {{ t(`admin.strategy.workbenchExit.${active.exit_policy}`) }}
          <span v-if="active.entry_policy === 'trend_guard_v1'"> · {{ t('admin.strategy.workbenchTrendGuard') }}</span>
          <span v-if="state.active_model_status?.effective_model || active.model_binding?.model">
            · {{ state.active_model_status?.effective_model || active.model_binding?.model }}
          </span>
          <span v-if="state.active_model_status?.status === 'follow_active'" class="badge mono">
            {{ t('admin.strategy.workbenchModelFollow') }}
          </span>
          <span v-else-if="state.active_model_status?.status === 'fallback_active'" class="badge badge-warn mono">
            {{ t('admin.strategy.workbenchModelFallback') }}
          </span>
          <span v-else-if="state.active_model_status?.status === 'unavailable'" class="badge badge-down mono">
            {{ t('admin.strategy.workbenchModelUnavailable') }}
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
          <span v-if="active.read_only_benchmark" class="badge mono">{{ t('admin.strategy.workbenchBenchmarkBadge') }}</span>
        </p>
        <p v-else>{{ t('admin.strategy.workbenchLegacy') }}</p>
        <p v-if="active?.hypothesis" class="workshop-muted">{{ active.hypothesis }}</p>
      </div>

      <div class="workshop-actions">
        <a href="#strategy-replay" class="btn btn-ghost btn-sm">{{ t('admin.strategy.workbenchBacktest') }}</a>
        <a href="#strategy-shadow" class="btn btn-ghost btn-sm">{{ t('admin.strategy.workbenchShadowTitle') }}</a>
        <RouterLink v-if="chosen" class="btn btn-ghost btn-sm"
          :to="{ path: '/admin/agent', query: { prompt: t('admin.strategy.hubResearchDraft', undefined, { id: chosen.id }) } }">
          {{ t('admin.strategy.hubResearchReview') }}
        </RouterLink>
      </div>
      <label class="workshop-field">
        {{ t('admin.strategy.workbenchVersion') }}
        <select v-model="selected" class="field" :aria-label="t('admin.strategy.workbenchVersion')">
          <option value="">{{ t('admin.strategy.workbenchSelect') }}</option>
          <option v-for="version in versionOptions" :key="version.id" :value="version.id">
            {{ favoriteIds.includes(version.id) ? '★ ' : '' }}{{ version.name }} · {{ t(`admin.strategy.workbenchMode.${version.mode}`) }} · {{ version.id.slice(0, 8) }}
            {{ version.read_only_benchmark ? ` · ${t('admin.strategy.workbenchBenchmarkBadge')}` : '' }}
          </option>
        </select>
      </label>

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
        <span v-if="chosen?.source_meta?.package_id" class="badge mono">
          {{ t('admin.strategy.hubSourceBadge', undefined, { id: chosen.source_meta.package_id, ver: chosen.source_meta.package_version || '1.0.0' }) }}
          · {{ chosen.source_meta.author_name }}
          <span v-if="chosen.source_meta.signature_status">
            {{ t(`admin.strategy.hubSignature.${chosen.source_meta.signature_status}`) }}
          </span>
        </span>
        <RouterLink
          v-if="selected"
          :to="{ path: '/admin/agent', query: buildAskAgentVersionQuery({ id: selected }) }"
          class="btn btn-ghost btn-sm"
        >
          {{ t('admin.strategy.workbenchAskAgent') }}
        </RouterLink>
        <template v-if="isSuperadmin">
          <div v-if="rollbackVersionIds.length" class="workshop-rollback-row">
            <select v-model.number="rollbackStepsCount" class="field" :aria-label="t('admin.strategy.workbenchRollbackSteps')">
              <option v-for="idx in rollbackVersionIds.length" :key="idx" :value="idx">
                {{ idx }}
              </option>
            </select>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="executeRollback({ steps: rollbackStepsCount })">
              {{ t('admin.strategy.workbenchRollback') }}
            </button>
          </div>
        </template>
      </div>

      <WorkbenchLineageSidebar
        :versions="versionOptions"
        :selected-id="selected"
        :active-id="state.active_version"
        :favorite-ids="favoriteIds"
        @select="selected = $event"
        @compare-parent="compareWithParent"
      />

      <WorkbenchCloneModal
        v-if="isSuperadmin && chosen"
        :open="cloneOpen"
        :parent="chosen"
        :busy="busy"
        @close="cloneOpen = false"
        @submit="submitCloneVersion"
      />

      <WorkbenchEffectiveSettingsCard
        v-if="chosen"
        :version-id="chosen.id"
        :effective-settings="effectiveSettings"
        :loading="loadingEffective"
        @load="loadEffectiveSettings"
      />

      <details v-if="chosen?.suite" class="workshop-wide">
        <summary>{{ t('admin.strategy.suiteSnapshot') }} · {{ chosen.id.slice(0, 8) }}</summary>
        <p class="workshop-muted">{{ t('admin.strategy.suiteSummary', undefined, {
          risk: chosen.suite_summary?.risk_count || 0, prompt: chosen.suite_summary?.prompt_chars || 0,
          council: chosen.suite_summary?.council_roles.join(', ') || '—',
        }) }}</p>
        <pre tabindex="0" class="mono" style="white-space:pre-wrap;overflow-wrap:anywhere">{{ JSON.stringify({
          mode: chosen.mode, entry_policy: chosen.entry_policy || 'original', cadence_minutes: chosen.cadence_minutes,
          exit_policy: chosen.exit_policy, veto_mode: chosen.veto_mode, rules: chosen.rules,
          playbook_overrides: chosen.playbook_overrides, ...chosen.suite, risk: chosen.risk_snapshot,
        }, null, 2) }}</pre>
      </details>

      <StrategyReviewPanel
        v-if="chosen && !chosen.read_only_benchmark && chosen.id !== state.active_version"
        :key="state.account_scope + '/' + chosen.id"
        :state="state" :candidate="chosen.id" :lab-job-id="reviewLabId" :busy="busy" :can-publish="isSuperadmin" @refresh="perform(load)" @publish="activate"
      />

      <WorkbenchRuntimeStrip v-if="runtimeDiag" :runtime-diag="runtimeDiag" />

      <div v-if="historyEntries.length" class="workshop-history">
        <span class="workshop-muted">{{ t('admin.strategy.workbenchRollbackHistoryTitle') }}</span>
        <div class="workshop-history-list">
          <div v-for="(entry, idx) in historyEntries" :key="`${entry.at}-${idx}`" class="workshop-history-row mono">
            <span>{{ entry.action || 'activate' }} · {{ entry.from_version ? entry.from_version.slice(0, 8) : 'default' }} -> {{ entry.to_version ? entry.to_version.slice(0, 8) : 'default' }}</span>
            <span class="workshop-muted">{{ fmtDateTime(entry.at, activeTz) }} · {{ entry.actor || '—' }}</span>
            <details v-if="entry.review" class="w-full min-w-0">
              <summary>{{ t('admin.strategy.reviewRecord') }}</summary>
              <StrategyReviewPanel :state="state" :candidate="entry.review.candidate.id" :recorded="entry.review" />
              <button v-if="isSuperadmin" type="button" class="btn btn-ghost" :disabled="busy" @click="draftFromReview(entry.review)">
                {{ t('admin.strategy.draftFromReview') }}
              </button>
            </details>
            <span v-else class="workshop-muted">{{ t('admin.strategy.reviewNotRecorded') }}</span>
            <button
              v-if="isSuperadmin && entry.from_version && rollbackVersionIds.includes(entry.from_version)"
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="busy"
              @click="executeRollback({ targetVersionId: entry.from_version })"
            >
              {{ t('admin.strategy.workbenchRollbackToThis') }}
            </button>
          </div>
        </div>
      </div>
    </section>

    <!-- New Strategy Draft -->
    <section v-if="isSuperadmin" class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchNew') }} · {{ t(`admin.strategy.workbenchMode.${draftMode}`) }}</h2>
      <form class="workshop-fields" @submit.prevent="saveVersion">
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchDraftModeLabel') }}
          <select v-model="draftMode" class="field" :aria-label="t('admin.strategy.workbenchDraftModeLabel')">
            <option value="candidate_portfolio_v3">{{ t('admin.strategy.workbenchMode.candidate_portfolio_v3') }}</option>
            <option value="quant_pure">{{ t('admin.strategy.workbenchMode.quant_pure') }}</option>
            <option value="llm_portfolio_v2">{{ t('admin.strategy.workbenchMode.llm_portfolio_v2') }}</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchName') }}
          <input v-model="name" class="field" maxlength="80" required />
        </label>
        <label v-if="draftMode === 'candidate_portfolio_v3'" class="workshop-field">
          {{ t('admin.strategy.workbenchVetoMode') }}
          <select v-model="vetoMode" class="field" :aria-label="t('admin.strategy.workbenchVetoMode')">
            <option value="llm_veto">{{ t('admin.strategy.workbenchVetoModeLlm') }}</option>
            <option value="council_veto">{{ t('admin.strategy.workbenchVetoModeCouncil') }}</option>
            <option value="deterministic">{{ t('admin.strategy.workbenchVetoModeDet') }}</option>
          </select>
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
          {{ t('admin.strategy.workbenchExitPolicy') }}
          <select v-model="exitPolicy" class="field" :aria-label="t('admin.strategy.workbenchExitPolicy')">
            <option value="">{{ t('admin.strategy.workbenchDefault') }}</option>
            <option value="managed">{{ t('admin.strategy.workbenchExit.managed') }}</option>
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
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchCounter4h') }}
          <select v-model="counter4hPolicy" class="field" :aria-label="t('admin.strategy.workbenchCounter4h')">
            <option value="llm_decides">{{ t('admin.strategy.workbenchCounter4hLlm') }}</option>
            <option value="strict_4h">{{ t('admin.strategy.workbenchCounter4hStrict') }}</option>
          </select>
        </label>
        <label class="workshop-field workshop-wide">
          {{ t('admin.strategy.workbenchHypothesis') }}
          <input id="strategy-hypothesis" v-model="hypothesis" class="field" maxlength="500" :placeholder="t('admin.strategy.workbenchHypothesisPlaceholder')" />
        </label>
        <label v-if="draftMode !== 'quant_pure'" class="workshop-field workshop-wide">
          {{ t('admin.strategy.workbenchPrompt') }}
          <textarea v-model="promptInstruction" class="field mono" rows="3" maxlength="4000" />
        </label>
        <StrategySuiteFields v-if="draftMode !== 'llm_portfolio_v2'" v-model="draftSuite"
          :playbooks="playbooksReport?.playbooks || []" :ai="draftMode === 'candidate_portfolio_v3' && vetoMode !== 'deterministic'" />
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
        <div v-if="draftMode === 'candidate_portfolio_v3' || draftMode === 'quant_pure'" class="workshop-actions workshop-wide">
          <label class="workshop-rollback-row">
            <input v-model="includeRangeRepricing" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchRangeRepricing') }}</span>
          </label>
          <label class="workshop-rollback-row">
            <input v-model="allowExperimentalPlaybooks" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchExperimentalPlaybooks') }}</span>
          </label>
          <label class="workshop-rollback-row">
            <input v-model="dynamicWeightEnabled" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchDynamicWeights') }}</span>
          </label>
        </div>
        <label v-if="draftMode !== 'quant_pure'" class="workshop-wide">
          <input v-model="councilEnabled" type="checkbox" />
          {{ t('admin.strategy.workbenchCouncilEnable') }}
        </label>
        <div v-if="draftRules && draftMode !== 'llm_portfolio_v2'" class="workshop-actions workshop-wide">
          <span class="badge badge-accent mono">
            {{ t('admin.strategy.factorAttachedBanner', undefined, { summary: formatRulesSummary(draftRules) }) }}
          </span>
          <button type="button" class="btn btn-ghost btn-sm" @click="draftRules = null">
            {{ t('admin.strategy.factorDetachRules') }}
          </button>
        </div>
        <div class="workshop-actions workshop-wide">
          <button type="submit" class="btn btn-primary" :disabled="busy || !name.trim()">
            {{ t('admin.strategy.workbenchSave') }}
          </button>
          <RouterLink v-if="draftMode !== 'llm_portfolio_v2'" to="/admin/strategy/factors" class="btn btn-ghost btn-sm">
            {{ t('admin.strategy.factorGoToLibrary') }}
          </RouterLink>
        </div>
      </form>
    </section>

    <!-- Account Risk Overrides -->
    <section v-if="accountRiskState" class="card workshop-panel">
      <div>
        <h2>{{ t('admin.strategy.workbenchAccountRiskTitle', undefined, { scope: accountRiskState.account_scope }) }}</h2>
        <p class="workshop-muted">{{ t('admin.strategy.workbenchAccountRiskDesc') }}</p>
      </div>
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
        <StrategySuiteFields v-if="draftMode !== 'llm_portfolio_v2'" v-model="draftSuite"
          :playbooks="playbooksReport?.playbooks || []" :ai="draftMode === 'candidate_portfolio_v3' && vetoMode !== 'deterministic'" />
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
    <section id="strategy-replay" class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchBacktest') }}</h2>
      <p v-if="chosen" class="mono">{{ chosen.name }} · {{ chosen.id }}</p>
      <p>{{ t('admin.strategy.workbenchReplayNotice') }}</p>
      <form v-if="isSuperadmin" class="workshop-fields" @submit.prevent="startReplay">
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

    <!-- AI Inference Preflight, Factorial Attribution & Forward Shadow Panel -->
    <WorkbenchAiLabPanel
      v-if="state"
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

    <!-- Built-in Golden Scenarios -->
    <section v-if="(state?.golden_scenarios || []).length" class="card workshop-panel">
      <div>
        <h2>{{ t('admin.strategy.workbenchGoldenTitle') }}</h2>
        <p class="workshop-muted">{{ t('admin.strategy.workbenchGoldenDesc') }}</p>
      </div>
      <div class="workshop-fields">
        <article v-for="sc in state?.golden_scenarios || []" :key="sc.id" class="workshop-golden-card">
          <div class="workshop-actions">
            <strong>{{ sc.title }}</strong>
            <span class="badge mono">{{ sc.symbols.join(', ') }}</span>
          </div>
          <p class="workshop-muted">{{ sc.description }}</p>
          <p class="workshop-edge mono">{{ sc.expected_v2_edge }}</p>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="runGoldenCompare(sc.id)">
            {{ runningGoldenId === sc.id ? t('admin.strategy.workbenchGoldenRunning') : t('admin.strategy.workbenchGoldenCompareBtn') }}
          </button>
        </article>
      </div>
    </section>

    <!-- Parallel Shadow Runner -->
    <section id="strategy-shadow" v-if="state" class="card workshop-panel">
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

    <!-- Live vs Replay Parity Audit -->
    <section class="card workshop-panel">
      <div class="workshop-actions">
        <h2>{{ t('admin.strategy.workbenchParityTitle') }}</h2>
        <span v-if="parityAudit" class="badge mono" :class="parityAudit.drift_alerts_count > 0 ? 'badge-down' : 'badge-up'">
          {{
            parityAudit.drift_alerts_count > 0
              ? t('admin.strategy.workbenchParityAlertsWarn', undefined, { count: parityAudit.drift_alerts_count })
              : t('admin.strategy.workbenchParityAlertsOk')
          }}
        </span>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="busy || runningParity"
          @click="runParityAuditNow"
        >
          {{ runningParity ? t('admin.strategy.workbenchParityRunning') : t('admin.strategy.workbenchParityRunBtn') }}
        </button>
      </div>
      <p class="workshop-muted">{{ t('admin.strategy.workbenchParityDesc') }}</p>
      <template v-if="parityAudit">
        <div class="workshop-shadow-grid mono num">
          <div>
            <span>{{ t('admin.strategy.workbenchParityCycles') }}</span>
            <strong>{{ parityAudit.checked_cycles }}</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchParityMatchRate') }}</span>
            <strong>{{ parityAudit.intent_match_rate_pct }}%</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchParityGeomDrift') }}</span>
            <strong>{{ parityAudit.geometry_drift_bps_median }} bps</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchParitySlipDrift') }}</span>
            <strong>{{ parityAudit.slippage_drift_bps_median }} bps</strong>
          </div>
          <div v-if="parityAudit.favorable_slippage_bps_median !== undefined && parityAudit.favorable_slippage_bps_median !== null">
            <span>{{ t('admin.strategy.workbenchParityFavSlip') }}</span>
            <strong>{{ parityAudit.favorable_slippage_bps_median }} bps</strong>
          </div>
          <div v-if="parityAudit.exit_parity">
            <span>{{ t('admin.strategy.workbenchParityClosedPos') }}</span>
            <strong>{{ parityAudit.exit_parity.closed_positions ?? 0 }}</strong>
          </div>
          <div v-if="parityAudit.exit_parity && parityAudit.exit_parity.sl_ratchet_rate_pct !== undefined">
            <span>{{ t('admin.strategy.workbenchParityRatchetRate') }}</span>
            <strong>{{ parityAudit.exit_parity.sl_ratchet_rate_pct }}%</strong>
          </div>
        </div>
        <div v-if="parityAudit.drift_alerts?.length" class="workshop-history-list">
          <p v-for="(alertMsg, idx) in parityAudit.drift_alerts" :key="idx" role="alert" class="workshop-edge">
            {{ alertMsg }}
          </p>
        </div>
      </template>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchParityEmpty') }}</p>
    </section>

    <!-- Evidence-based Feature Graduation Advisor -->
    <section class="card workshop-panel">
      <div class="workshop-actions">
        <h2>{{ t('admin.strategy.workbenchGradTitle') }}</h2>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="busy || runningGraduationGolden"
          @click="runGraduationGoldenCheck"
        >
          {{ runningGraduationGolden ? t('admin.strategy.workbenchGradRunningGolden') : t('admin.strategy.workbenchGradRunGoldenBtn') }}
        </button>
      </div>
      <p class="workshop-muted">{{ t('admin.strategy.workbenchGradDesc') }}</p>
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

    <!-- Playbook Scorecard & Lifecycle Promotion -->
    <section class="card workshop-panel">
      <div>
        <h2>{{ t('admin.strategy.workbenchPlaybooksTitle') }}</h2>
        <p class="workshop-muted">{{ t('admin.strategy.workbenchPlaybooksDesc') }}</p>
      </div>
      <div v-if="playbooksReport?.playbooks?.length" class="workshop-table">
        <table class="table" :aria-label="t('admin.strategy.workbenchPlaybooksTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookCol') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookTf') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookState') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookBayesWr') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookDsrPbo') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookSamples') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookPnl') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchPlaybookActions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="pb in playbooksReport.playbooks" :key="pb.playbook">
              <th scope="row">
                <div>{{ pb.label }}</div>
                <div class="workshop-muted mono">{{ pb.playbook }}</div>
              </th>
              <td class="mono">{{ pb.timeframe }}</td>
              <td>
                <span class="badge mono" :class="playbookStateBadgeClass(pb.state)">
                  {{ pb.state }}
                </span>
              </td>
              <td class="mono num">{{ (pb.bayesian_win_rate * 100).toFixed(1) }}% · {{ pb.bayesian_weight }}x</td>
              <td class="mono num">
                {{ pb.latest_replay_dsr != null ? pb.latest_replay_dsr.toFixed(2) : '--' }} /
                {{ pb.latest_replay_pbo != null ? pb.latest_replay_pbo.toFixed(2) : '--' }}
              </td>
              <td class="mono num">{{ pb.live_trades }} / {{ pb.shadow_trades }}</td>
              <td class="mono num">{{ formatSignedNumber(pb.live_net_pnl_usdt, 2) }} / {{ formatSignedNumber(pb.shadow_net_pnl_usdt, 2) }} U</td>
              <td>
                <div class="workshop-actions">
                  <button
                    v-if="isSuperadmin && pb.state === 'SHADOW_ONLY'"
                    type="button"
                    class="btn btn-primary btn-sm"
                    :disabled="busy || updatingPlaybook === pb.playbook || !pb.promote_eligible"
                    :title="(pb.promotion_blockers || []).join('；')"
                    @click="updatePlaybookState(pb.playbook, 'CANARY')"
                  >
                    {{ t('admin.strategy.workbenchPlaybookPromoteCanary') }}
                  </button>
                  <button
                    v-else-if="isSuperadmin && pb.state === 'CANARY'"
                    type="button"
                    class="btn btn-primary btn-sm"
                    :disabled="busy || updatingPlaybook === pb.playbook || !pb.promote_eligible"
                    :title="(pb.promotion_blockers || []).join('；')"
                    @click="updatePlaybookState(pb.playbook, 'ACTIVE')"
                  >
                    {{ t('admin.strategy.workbenchPlaybookPromoteActive') }}
                  </button>
                  <button
                    v-if="isSuperadmin && pb.state !== 'SHADOW_ONLY'"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="busy || updatingPlaybook === pb.playbook"
                    @click="updatePlaybookState(pb.playbook, 'SHADOW_ONLY')"
                  >
                    {{ t('admin.strategy.workbenchPlaybookDemote') }}
                  </button>
                  <span v-if="pb.promotion_blockers?.length" class="workshop-muted">
                    {{ pb.promotion_blockers.join(' · ') }}
                  </span>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchPlaybooksEmpty') }}</p>
    </section>

    <!-- What-If Exit Counterfactual Lab -->
    <section class="card workshop-panel">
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

    <!-- Latest V3 Opportunity Funnel -->
    <section class="card workshop-panel">
      <div class="workshop-actions">
        <h2>{{ t('admin.strategy.workbenchFunnelTitle') }}</h2>
        <span v-if="funnelReport?.tokens_saved" class="badge badge-up mono">
          {{ t('admin.strategy.workbenchFunnelSaved') }}
        </span>
      </div>
      <template v-if="funnelReport?.has_report">
        <div class="workshop-shadow-grid mono num">
          <div><span>{{ t('admin.strategy.workbenchFunnelGenerated') }}</span><strong>{{ funnelReport.metrics?.generated_count ?? funnelReport.funnel.length }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchFunnelSelected') }}</span><strong>{{ funnelReport.metrics?.selected_count ?? 0 }}</strong></div>
          <div><span>{{ t('admin.strategy.workbenchFunnelRejected') }}</span><strong>{{ funnelReport.metrics?.rejected_count ?? 0 }}</strong></div>
        </div>
        <div v-if="funnelReport.funnel?.length" class="workshop-table">
          <table class="table" :aria-label="t('admin.strategy.workbenchFunnelTitle')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchPlaybookCol') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFunnelEdge') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFunnelStyle') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFunnelStage') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in funnelReport.funnel.slice(0, 20)" :key="item.candidate_id">
                <th scope="row" class="mono">
                  {{ item.inst_id }} · {{ item.direction }} · {{ item.playbook }}
                </th>
                <td class="mono num">{{ formatSignedNumber(item.expected_net_edge_bps, 1) }} bps · {{ item.net_rr.toFixed(2) }}R</td>
                <td class="mono">{{ item.execution_style }} / {{ item.veto_verdict }}</td>
                <td>
                  <span class="badge mono" :class="item.selected ? 'badge-up' : 'badge-warn'">
                    {{ item.selected ? item.funnel_stage : (item.reject_code || item.funnel_stage) }}
                  </span>
                  <span v-if="item.reject_detail" class="workshop-muted"> {{ item.reject_detail }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <p v-else class="workshop-muted">{{ t('admin.strategy.workbenchFunnelEmpty') }}</p>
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
.workbench, .workshop-panel, .workshop-field, .workshop-history, .workshop-history-list {
  display: grid;
  gap: var(--ds-space-3);
}
.workshop-panel {
  padding: var(--ds-space-4);
}
.workshop-fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
  gap: var(--ds-space-4);
}
.workshop-wide {
  grid-column: 1 / -1;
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
  gap: var(--sp-2);
}
.workshop-history-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--ds-color-border-subtle);
  font-size: var(--text-xs);
  flex-wrap: wrap;
}
.workshop-golden-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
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
.workshop-edge {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--accent);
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
