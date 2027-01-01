<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { RouterLink } from 'vue-router';
import {
  Copy,
  Download,
  GitCompare,
  History,
  Plus,
  RotateCcw,
  Sparkles,
  Star,
  Trash2,
  Upload,
} from 'lucide-vue-next';
import BaseDialog from '../../../components/base/BaseDialog.vue';
import StrategyDraftForm from './StrategyDraftForm.vue';
import ShadowPerformance from './ShadowPerformance.vue';
import BaseSwitch from '../../../components/base/BaseSwitch.vue';
import SharedSignalHubCard from '../../../components/admin/SharedSignalHubCard.vue';
import { useApi } from '../../../composables/useApi';
import { useConfirm } from '../../../composables/useConfirm';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { useToast } from '../../../composables/useToast';
import { fmtDateTime } from '../../../utils/format';
import SwitchPrimaryModal from './SwitchPrimaryModal.vue';
import WorkbenchCloneModal, { type CloneSubmitPayload } from './WorkbenchCloneModal.vue';
import WorkbenchRuntimeStrip from './WorkbenchRuntimeStrip.vue';
import type { PackageKind } from './strategyHubLogic';
import {
  buildAskAgentVersionQuery,
  type ComparisonWindow,
  favoritesFirst,
  formatSignedNumber,
  formatSignedPct,
  shadowArmStatusClass,
  type RuntimeDiagnosticsPayload,
  type ShadowPortfolioArm,
  type ShadowPortfolioView,
  type StrategyVersion,
  type WorkbenchPayload,
} from './workbenchLogic';

const ReportPanel = defineAsyncComponent(() => import('../insights/ReportPanel.vue'));
const WorkbenchDiffDrawer = defineAsyncComponent(() => import('./WorkbenchDiffDrawer.vue'));
const StrategyPackageExportModal = defineAsyncComponent(() => import('./StrategyPackageExportModal.vue'));

const props = defineProps<{
  controlState: Record<string, any> | null;
  isSuperadmin: boolean;
  highlightVersionId?: string;
  openHistoryOnMount?: boolean;
}>();

const emit = defineEmits<{
  (e: 'changed'): void;
  (e: 'open-import'): void;
  (e: 'highlight-consumed'): void;
}>();

const { api } = useApi();
const { ask } = useConfirm();
const { t, currentLocale } = useI18n();
const { activeTz } = useTimezone();
const toast = useToast();

const root = '/api/v1/admin/strategy-workbench';

const wb = ref<WorkbenchPayload | null>(null);
const portfolioView = ref<ShadowPortfolioView | null>(null);
const runtimeDiag = ref<RuntimeDiagnosticsPayload | null>(null);
const starterPackages = ref<Record<string, any>[]>([]);
const loading = ref(true);
const busy = ref(false);
const loadError = ref('');

const filterMode = ref<'all' | 'fav'>('all');
const hideAutoUpgrades = ref(true);
const favoriteIds = ref<string[]>([]);

const budgetDailyUsd = ref(5);
const budgetPerArmUsd = ref(5);
const budgetInitialEquity = ref(10000);
const budgetOpen = ref(false);

const orderModeLabel = computed(() => {
  const mode = String(props.controlState?.risk?.order_mode || 'limit').toLowerCase();
  if (mode === 'market') return t('admin.strategy.riskOrderMarket');
  if (mode === 'smart') return t('admin.strategy.riskOrderSmart');
  return t('admin.strategy.riskOrderLimit');
});

const createOpen = ref(false);
const pickOpen = ref(false);
const compareOpen = ref(false);
const comparisonCandidate = ref('');
const simulatedBaseline = ref(false);
const focusedComparison = ref<ShadowPortfolioView['comparison']>();
const experiments = computed(() => {
  const modes = portfolioView.value?.experiments;
  return [
    { id: modes?.mirror || '', label: t('admin.strategy.mirror') },
    { id: modes?.half || '', label: t('admin.strategy.halfDistance') },
    { id: modes?.lock || '', label: t('admin.strategy.lockTrial') },
    { id: modes?.confirm || '', label: t('admin.strategy.confirmTrial') },
  ].filter(mode => mode.id);
});
const displayReport = computed(() => comparisonCandidate.value || simulatedBaseline.value
  ? focusedComparison.value : portfolioView.value?.comparison);
function gapList(arm: ShadowPortfolioArm) {
  return Object.entries(arm.token_usage?.market_gaps || {}).map(([iid, code]) =>
    iid + ' · ' + t(`admin.strategy.gapReason.${code}`, String(code))).join(' / ');
}
function promoteCandidate(id: string) {
  const version = candidates.value.find(v => v.id === id);
  if (version) openSwitchModal(version);
}
const switchModalOpen = ref(false);

async function onDraftSaved(id: string) {
  createOpen.value = false;
  await load();
  await revealSuite(id);
  emit('changed');
}

const switchTarget = ref<StrategyVersion | null>(null);

const historyModalOpen = ref(false);
const divergenceArm = ref<ShadowPortfolioArm | null>(null);

const diffDrawerOpen = ref(false);
const diffVersionId = ref('');

const cloneOpen = ref(false);
const cloneParent = ref<StrategyVersion | null>(null);

const exportOpen = ref(false);
const exportKind = ref<PackageKind>('strategy');
const exportTargetId = ref('');
const exportDefaultName = ref('');

const activePrimary = computed<StrategyVersion | null>(
  () => wb.value?.versions.find((v) => v.id === wb.value?.active_version) || null,
);
const historyEntries = computed(() => wb.value?.activation_history || []);
const rollbackVersionIds = computed(() => wb.value?.rollback_version_ids || []);
const portfolio = computed(() => portfolioView.value?.portfolio || wb.value?.shadow_portfolio?.portfolio || null);
const windowChoice = ref<ComparisonWindow>('common');
const expandedId = ref('');
const modelMissing = computed(() => portfolioView.value?.default_model_ready === false
  || wb.value?.active_model_status?.status === 'unavailable'
  || shadowArms.value.some(arm => arm.effective_status === 'model_missing'));
const relativeTime = computed(() => new Intl.RelativeTimeFormat(currentLocale.value, { numeric: 'auto' }));
function sinceEvaluation(ts: number) {
  const minutes = Math.max(0, Math.floor(((portfolioView.value?.as_of_ms ?? Date.now()) - ts) / 60000));
  if (!minutes) return t('admin.strategy.justNow');
  return minutes < 60 ? relativeTime.value.format(-minutes, 'minute') : relativeTime.value.format(-Math.floor(minutes / 60), 'hour');
}
function tradingLabel(code?: string | null) {
  if (!code) return '—';
  return t(`admin.strategy.runActionLabel.${code.toUpperCase()}`, code);
}
function shadowErrorLabel(error: string) {
  if (error === 'truncated') return t('admin.strategy.shadowError.truncated');
  if (error === 'timeout') return t('admin.strategy.shadowError.timeout');
  if (error === 'model_error') return t('admin.strategy.shadowError.model_error');
  return t('admin.strategy.shadowError.evaluation_error');
}
const names = computed<Record<string, string>>(() => ({
  ...Object.fromEntries((wb.value?.versions || []).map(v => [v.id, v.name])),
  ...Object.fromEntries(experiments.value.map(a => [a.id, a.label])),
  primary: activePrimary.value?.name || t('admin.strategy.runRolePrimary'),
}));
const shadowArms = computed<ShadowPortfolioArm[]>(() => portfolioView.value?.arms || wb.value?.shadow_portfolio?.arms || []);
const selectedShadowSet = computed(() => new Set(portfolio.value?.selected_version_ids || []));
const maxShadowArms = computed(() => portfolio.value?.max_concurrent_arms || 5);
const shadowEnabled = computed(() => Boolean(portfolio.value?.enabled));
const isLiveAccount = computed(() => String(wb.value?.account_mode || '').toLowerCase() === 'live');

const favoriteKey = computed(() => `astra.strategy.favorites.${wb.value?.account_scope || ''}`);
watch(favoriteKey, (key) => {
  if (!key) return;
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(key) || '[]');
    favoriteIds.value = Array.isArray(raw) ? raw.filter((id): id is string => typeof id === 'string') : [];
  } catch {
    favoriteIds.value = [];
  }
});

function toggleFavorite(id: string) {
  const next = favoriteIds.value.includes(id)
    ? favoriteIds.value.filter((x) => x !== id)
    : [...favoriteIds.value, id];
  try {
    localStorage.setItem(favoriteKey.value, JSON.stringify(next));
    favoriteIds.value = next;
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: String(err) }));
  }
}

const autoUpgradeIds = computed(() => {
  const ids = new Set<string>();
  for (const entry of historyEntries.value) {
    if (entry.to_version && (entry.action === 'release_upgrade' || entry.actor === 'system:release_migration')) {
      ids.add(entry.to_version);
    }
  }
  return ids;
});

const allOnlineVersions = computed(() => {
  const list = favoritesFirst(wb.value?.versions || [], favoriteIds.value);
  const activeId = wb.value?.active_version || '';
  return [...list].sort((a, b) => {
    if (a.id === activeId) return -1;
    if (b.id === activeId) return 1;
    const aSel = Number(selectedShadowSet.value.has(a.id));
    const bSel = Number(selectedShadowSet.value.has(b.id));
    if (aSel !== bSel) return bSel - aSel;
    return 0;
  });
});

const candidates = computed(() => allOnlineVersions.value.filter(v => !v.read_only_benchmark && v.id !== wb.value?.active_version));
const visibleVersions = computed(() => {
  const activeId = wb.value?.active_version || '';
  return allOnlineVersions.value.filter((v) => {
    if (v.read_only_benchmark) return false;
    if (filterMode.value === 'fav' && !favoriteIds.value.includes(v.id)) return false;
    if (
      hideAutoUpgrades.value
      && autoUpgradeIds.value.has(v.id)
      && v.id !== activeId
      && !selectedShadowSet.value.has(v.id)
      && !favoriteIds.value.includes(v.id)
    ) {
      return false;
    }
    return true;
  });
});

const installedStarterPkgIds = computed(() => {
  const set = new Set<string>();
  for (const v of wb.value?.versions || []) {
    const pid = String(v.source_meta?.package_id || '').trim();
    const current = starterPackages.value.find(p => p.package_id === pid);
    if (pid && current && current.integrity?.canonical_sha256 === v.source_meta?.canonical_sha256) set.add(pid);
  }
  return set;
});

const missingStarterCount = computed(() =>
  starterPackages.value.filter((p) => !installedStarterPkgIds.value.has(String(p.package_id || ''))).length,
);

const canMoveOldToShadow = computed(() => {
  if (!activePrimary.value) return false;
  const curCount = (portfolio.value?.selected_version_ids || []).filter(
    (id) => !id.startsWith('sim-') && id !== switchTarget.value?.id && id !== activePrimary.value?.id,
  ).length;
  return curCount < maxShadowArms.value;
});

function syncBudgetInputs() {
  if (!portfolio.value) return;
  budgetDailyUsd.value = Number(portfolio.value.max_daily_cost_usd ?? 5);
  budgetPerArmUsd.value = Number(portfolio.value.max_cost_usd_per_arm ?? 5);
  budgetInitialEquity.value = Number(portfolio.value.initial_equity ?? 10000);
}

async function focusComparison() {
  const mirror = portfolioView.value?.experiments?.mirror;
  if (!mirror || !selectedShadowSet.value.has(mirror)) simulatedBaseline.value = false;
  if (!selectedShadowSet.value.has(comparisonCandidate.value)
      || (simulatedBaseline.value && comparisonCandidate.value === mirror)) comparisonCandidate.value = '';
  focusedComparison.value = undefined;
  if (!comparisonCandidate.value && !simulatedBaseline.value) return;
  const query = new URLSearchParams({ window: windowChoice.value, simulated: String(simulatedBaseline.value) });
  if (comparisonCandidate.value) query.set('candidate', comparisonCandidate.value);
  const view = await api<ShadowPortfolioView>(root + '/shadow/portfolio?' + query);
  if (view.account_scope !== wb.value?.account_scope || view.primary.version_id !== wb.value.active_version
    || view.portfolio.revision !== portfolio.value?.revision) throw new Error(t('admin.strategy.reviewError'));
  focusedComparison.value = view.comparison;
}

async function loadWindow(window: ComparisonWindow) {
  const view = await api<ShadowPortfolioView>(root + '/shadow/portfolio?window=' + window);
  if (view.account_scope !== wb.value?.account_scope || view.primary.version_id !== wb.value.active_version) {
    throw new Error(t('admin.strategy.reviewError'));
  }
  windowChoice.value = window;
  portfolioView.value = view;
}

async function load() {
  loading.value = true;
  loadError.value = '';
  try {
    const [wbRes, diagRes, capsRes] = await Promise.all([
      api<WorkbenchPayload>(root),
      api<RuntimeDiagnosticsPayload>(`${root}/runtime-diagnostics`).catch(() => null),
      api<{ starter_packages?: Record<string, any>[] }>('/api/v1/admin/strategy-hub/capabilities').catch(() => null),
    ]);
    wb.value = wbRes;
    portfolioView.value = wbRes.shadow_portfolio || await api<ShadowPortfolioView>(`${root}/shadow/portfolio`).catch(() => null);
    runtimeDiag.value = diagRes && diagRes.account_scope === wbRes.account_scope ? diagRes : null;
    starterPackages.value = Array.isArray(capsRes?.starter_packages)
      ? capsRes.starter_packages.filter((p) => p?.kind === 'strategy')
      : [];
    if (windowChoice.value !== 'common') await loadWindow(windowChoice.value);
    await focusComparison();
    syncBudgetInputs();
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : String(err);
  } finally {
    loading.value = false;
  }
}

async function runAction(fn: () => Promise<void>) {
  if (busy.value || loading.value) return;
  busy.value = true;
  try {
    await fn();
    if (portfolioView.value && portfolioView.value.comparison.window !== windowChoice.value) {
      await loadWindow(windowChoice.value);
    }
    if (fn !== focusComparison && fn !== load) await focusComparison();
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    toast.err(t('admin.strategy.actionFailed', undefined, {
      msg: msg.includes('The model bound to this strategy version is unavailable') ? t('admin.strategy.modelUnavailable') : msg,
    }));
  } finally {
    busy.value = false;
  }
}

function toggleMasterShadow(nextEnabled: boolean) {
  if (!props.isSuperadmin || !wb.value) return;
  void runAction(async () => {
    portfolioView.value = await api<ShadowPortfolioView>(`${root}/shadow/portfolio/toggle`, {
      method: 'POST',
      body: JSON.stringify({
        account_scope: wb.value?.account_scope,
        enabled: nextEnabled,
      }),
    });
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function toggleSuiteShadow(version: Pick<StrategyVersion, 'id'>, checked: boolean) {
  if (!props.isSuperadmin || !wb.value) return;
  if (version.id === wb.value.active_version) return;
  const current = [...(portfolio.value?.selected_version_ids || [])];
  if (checked && !current.includes(version.id)) {
    if (current.length >= maxShadowArms.value) {
      toast.warn(t('admin.strategy.runShadowMaxReached', undefined, { max: maxShadowArms.value }));
      return;
    }
    current.push(version.id);
  }
  const nextIds = checked ? current : current.filter((id) => id !== version.id);
  void runAction(async () => {
    portfolioView.value = await api<ShadowPortfolioView>(`${root}/shadow/portfolio`, {
      method: 'PUT',
      body: JSON.stringify({
        account_scope: wb.value?.account_scope,
        selected_version_ids: nextIds,
        expected_revision: portfolio.value?.revision ?? 0,
      }),
    });
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function saveBudgetSettings() {
  if (!props.isSuperadmin || !wb.value) return;
  void runAction(async () => {
    portfolioView.value = await api<ShadowPortfolioView>(`${root}/shadow/portfolio`, {
      method: 'PUT',
      body: JSON.stringify({
        account_scope: wb.value?.account_scope,
        expected_revision: portfolio.value?.revision ?? 0,
        max_daily_cost_usd: Number(budgetDailyUsd.value),
        max_cost_usd_per_arm: Number(budgetPerArmUsd.value),
        initial_equity: Number(budgetInitialEquity.value),
      }),
    });
    syncBudgetInputs();
    budgetOpen.value = false;
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function openSwitchModal(version: StrategyVersion) {
  if (!props.isSuperadmin) return;
  pickOpen.value = false;
  switchTarget.value = version;
  switchModalOpen.value = true;
}

function confirmSwitchPrimary(payload: { versionId: string; reviewId: string; movePreviousToShadow: boolean }) {
  if (!props.isSuperadmin || !wb.value) return;
  const targetName = wb.value.versions.find((v) => v.id === payload.versionId)?.name || payload.versionId.slice(0, 8);
  void runAction(async () => {
    const idemKey = (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function')
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    await api(`${root}/activation`, {
      method: 'POST',
      body: JSON.stringify({
        expected_version: wb.value?.active_version ?? null,
        version_id: payload.versionId,
        review_id: payload.reviewId,
        account_scope: wb.value?.account_scope,
        move_previous_to_shadow: payload.movePreviousToShadow,
        idempotency_key: idemKey,
      }),
    });
    switchModalOpen.value = false;
    switchTarget.value = null;
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.switchModalSuccessToast', undefined, { name: targetName }));
  });
}

async function rollbackPrimary(targetVersionId?: string) {
  if (!props.isSuperadmin || !wb.value) return;
  const { account_scope, active_version } = wb.value;
  const target = targetVersionId || rollbackVersionIds.value[0];
  if (!target) return;
  const remaining = [...selectedShadowSet.value].filter(id => !id.startsWith('sim-') && id !== target);
  const ok = await ask({
    title: t('admin.strategy.workbenchRollback'),
    desc: t('admin.strategy.returnTarget', undefined, {
      name: names.value[target] || target.slice(0, 8),
      previous: names.value.primary,
      count: remaining.length,
      state: t(shadowEnabled.value ? 'admin.strategy.enabledBadge' : 'admin.strategy.disabledBadge'),
    }),
    okText: t('admin.strategy.workbenchRollback'),
  });
  if (!ok) return;
  await runAction(async () => {
    await api(`${root}/rollback`, {
      method: 'POST',
      body: JSON.stringify({
        account_scope,
        expected_version: active_version ?? null,
        steps: 1,
        target_version_id: targetVersionId ?? null,
      }),
    });
    historyModalOpen.value = false;
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function installBuiltInStarters(enableShadow: boolean) {
  if (!props.isSuperadmin) return;
  void runAction(async () => {
    const cfg = portfolio.value;
    const ids = starterPackages.value.map(p => p.package_id).filter(id => !installedStarterPkgIds.value.has(id));
    if (!ids.length) return;
    if (enableShadow) {
      if (!cfg || ids.length + cfg.selected_version_ids.length > maxShadowArms.value) {
        toast.warn(t('admin.strategy.noShadowSlot'));
        return;
      }
      if (!await ask({
        title: t('admin.strategy.runStartersInstallAllBtn'),
        desc: t('admin.strategy.previewShadow', undefined, {
          slots: maxShadowArms.value - cfg.selected_version_ids.length,
          selected: cfg.selected_version_ids.map(id => names.value[id] || id).join(' · ') || '—',
          daily: cfg.max_daily_cost_usd, limit: cfg.max_cost_usd_per_arm, equity: cfg.initial_equity,
        }),
        okText: t('admin.strategy.plazaInstallAndShadowBtn'),
      })) return;
      if (portfolio.value !== cfg) throw new Error(t('admin.strategy.reviewError'));
    }
    const res = await api<{ installed?: unknown[] }>('/api/v1/admin/strategy-hub/starters/install', {
      method: 'POST',
      body: JSON.stringify({
        apply_advisory_risk: false,
        package_ids: ids,
        account_scope: wb.value?.account_scope,
        enable_shadow: enableShadow,
        expected_revision: portfolio.value?.revision ?? 0,
      }),
    });
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.plazaStarterInstalledToast', undefined, { count: res.installed?.length || 0 }));
  });
}

async function resetArm(arm: ShadowPortfolioArm) {
  if (!props.isSuperadmin || !wb.value) return;
  const ok = await ask({
    title: t('admin.strategy.runResetArmBtn'),
    desc: t('admin.strategy.runResetArmConfirm', undefined, { name: arm.candidate_name || arm.arm_id }),
    okText: t('admin.strategy.runResetArmBtn'),
  });
  if (!ok) return;
  await runAction(async () => {
    const res = await api<{ shadow_portfolio?: ShadowPortfolioView }>(`${root}/shadow/arms/${encodeURIComponent(arm.arm_id)}/reset`, {
      method: 'POST',
      body: JSON.stringify({ account_scope: arm.account_key }),
    });
    if (res.shadow_portfolio) portfolioView.value = res.shadow_portfolio;
    else await load();
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

async function removeArm(arm: ShadowPortfolioArm) {
  if (!props.isSuperadmin) return;
  const ok = await ask({
    title: t('admin.strategy.runDeleteArmBtn'),
    desc: t('admin.strategy.runDeleteArmConfirm', undefined, { name: arm.candidate_name || arm.arm_id }),
    okText: t('admin.strategy.runDeleteArmBtn'),
    danger: true,
  });
  if (!ok) return;
  await runAction(async () => {
    portfolioView.value = await api<ShadowPortfolioView>(`${root}/shadow/arms/${encodeURIComponent(arm.arm_id)}?account_scope=${encodeURIComponent(arm.account_key)}`, {
      method: 'DELETE',
    });
    emit('changed');
    toast.ok(t('admin.strategy.savedToast'));
  });
}

function openDiff(versionId: string) {
  diffVersionId.value = versionId;
  diffDrawerOpen.value = true;
}

function openClone(version: StrategyVersion) {
  cloneParent.value = version;
  cloneOpen.value = true;
}

function submitClone(payload: CloneSubmitPayload) {
  void runAction(async () => {
    await api(`${root}/versions/clone`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    cloneOpen.value = false;
    await load();
    emit('changed');
    toast.ok(t('admin.strategy.cloneVersionSuccess'));
  });
}

function openExport(version: StrategyVersion) {
  exportKind.value = 'strategy';
  exportTargetId.value = version.id;
  exportDefaultName.value = version.name;
  exportOpen.value = true;
}

function armStatusLabel(status?: string) {
  const code = String(status || 'stopped').toLowerCase();
  const key = `admin.strategy.runArmStatus.${code}`;
  const label = t(key);
  return label === key ? code : label;
}

function historyActionLabel(action?: string) {
  const code = action || 'activate';
  const key = `admin.strategy.workbenchHistoryAction.${code}`;
  const label = t(key);
  return label === key ? code : label;
}

async function revealSuite(id: string) {
  filterMode.value = 'all';
  if (autoUpgradeIds.value.has(id)) hideAutoUpgrades.value = false;
  compareOpen.value = false;
  expandedId.value = id;
  await nextTick();
  const row = document.getElementById('suite-details-' + id)?.closest('article');
  row?.querySelector<HTMLButtonElement>('.sr-name')?.focus({ preventScroll: true });
  row?.scrollIntoView({ block: 'center', behavior: 'instant' });
}

watch(() => props.highlightVersionId, async id => {
  if (id && wb.value) {
    await revealSuite(id);
    emit('highlight-consumed');
  }
});

const hasBaseline = computed(() => Boolean(portfolioView.value?.comparison.rows.primary));
const historical = computed(() => !shadowEnabled.value || !hasBaseline.value
  || !shadowArms.value.some(arm => arm.is_selected && arm.effective_status === 'active'));

const leaders = computed(() => {
  const report = portfolioView.value?.comparison;
  if (!report || historical.value) return [];
  return report.ranking.filter(key => !key.startsWith('sim-') && !report.rows[key]?.observation_only && report.rows[key]?.rank === 1 && (report.rows[key]?.alpha_pct ?? 0) > 0
    && shadowArms.value.some(arm => arm.candidate_version_id === key && arm.effective_status === 'active'));
});

const suites = computed(() => {
  const view = portfolioView.value;
  return visibleVersions.value.map(ver => {
    const primary = ver.id === wb.value?.active_version;
    const arm = shadowArms.value.find(row => row.candidate_version_id === ver.id);
    const stats = view?.comparison.rows[primary ? 'primary' : ver.id];
    return { ver, primary, arm, stats, rank: hasBaseline.value ? stats?.rank : undefined };
  });
});

function reload() {
  if (loading.value || busy.value || createOpen.value || pickOpen.value || switchModalOpen.value || historyModalOpen.value || budgetOpen.value
      || cloneOpen.value || diffDrawerOpen.value || exportOpen.value || divergenceArm.value) return;
  return load();
}
defineExpose({ reload });
let interval: ReturnType<typeof setInterval> | undefined;
onUnmounted(() => clearInterval(interval));
onMounted(async () => {
  interval = setInterval(() => { if (!document.hidden) void reload(); }, 60_000);
  await load();
  if (props.openHistoryOnMount) {
    historyModalOpen.value = true;
  }
  if (props.highlightVersionId) {
    await revealSuite(props.highlightVersionId);
    emit('highlight-consumed');
  }
});
</script>

<template>
  <div class="sr-stack">
    <section v-if="loadError" class="card sr-panel" role="alert">
      <p class="sr-muted">{{ t('admin.strategy.actionFailed', undefined, { msg: loadError }) }}</p>
      <div class="sr-row">
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="load">
          {{ t('common.retry') }}
        </button>
      </div>
    </section>

    <p v-if="loading && !wb" role="status">{{ t('common.loading') }}</p>
    <!-- 1. Primary Strategy Hero & Parallel Shadow Master Switch -->
    <section v-if="wb" class="card sr-panel sr-hero-grid">
      <div class="sr-primary-box">
        <div class="sr-eyebrow">
          <span>{{ t('admin.strategy.runPrimaryLabel') }}</span>
          <span class="badge mono" :class="isLiveAccount ? 'badge-warn' : 'badge-accent'">
            {{ isLiveAccount ? t('admin.strategy.runModeLive') : t('admin.strategy.runModeDemo') }}
          </span>
        </div>
        <div class="sr-row sr-between">
          <h2 class="sr-primary-title">{{ activePrimary?.name || t('admin.strategy.activeBannerDefault') }}</h2>
          <button v-if="isSuperadmin && candidates.length" type="button" class="btn btn-primary btn-sm"
            :disabled="loading || busy" @click="pickOpen = true">{{ t('admin.strategy.pickPrimary') }}</button>
        </div>
        <p v-if="activePrimary" class="sr-muted">
          {{ t('admin.strategy.workbenchCadence', undefined, { minutes: activePrimary.cadence_minutes }) }}
          <span v-if="activePrimary.prompt_profile_id === 'direction_review_p_v1'"> · {{ t('admin.strategy.directionReview', undefined, { profile: activePrimary.name.includes('G2+P') ? 'G2+P' : 'P' }) }}</span>
          <span v-if="activePrimary.risk_snapshot?.ASTRA_EVENT_WAKEUP_ENABLED"> · {{ t('admin.strategy.eventWake') }}</span>
        </p>
        <span class="mono sr-muted">{{ wb.account_scope }}</span>
      </div>

      <div class="sr-shadow-master">
        <div class="sr-shadow-master-head">
          <div>
            <div class="sr-master-title">{{ t('admin.strategy.runMasterShadowLabel') }}</div>
            <p class="sr-muted">
              {{
                shadowEnabled
                  ? t('admin.strategy.runMasterShadowOn', undefined, {
                      count: selectedShadowSet.size,
                      max: maxShadowArms,
                    })
                  : t('admin.strategy.runMasterShadowOff', undefined, {
                      count: selectedShadowSet.size,
                    })
              }}
            </p>
          </div>
          <BaseSwitch
            :modelValue="shadowEnabled"
            :disabled="!isSuperadmin || busy || loading"
            :label="t('admin.strategy.runMasterShadowLabel')"
            @update:modelValue="toggleMasterShadow"
          />
        </div>


        <div class="sr-row">
          <span v-if="portfolio" class="badge mono" :class="portfolio.daily_budget_halted ? 'badge-down' : ''">
            {{
              t('admin.strategy.runDailyBudgetChip', undefined, {
                spent: Number(portfolio.daily_cost_spent_usd || 0).toFixed(3),
                limit: Number(portfolio.max_daily_cost_usd || 5).toFixed(2),
              })
            }}
          </span>
          <span v-if="portfolio?.daily_budget_halted" class="badge badge-down">
            {{ t('admin.strategy.runBudgetHaltedBadge') }}
          </span>
          <button
            v-if="isSuperadmin"
            type="button"
            class="btn btn-ghost btn-sm"
            @click="budgetOpen = !budgetOpen"
          >
            {{ t('admin.strategy.runBudgetToggle') }}
          </button>
        </div>

        <form v-if="budgetOpen && isSuperadmin" class="sr-budget-form" @submit.prevent="saveBudgetSettings">
          <label class="sr-field">
            <span>{{ t('admin.strategy.runBudgetDailyLabel') }}</span>
            <input v-model.number="budgetDailyUsd" type="number" inputmode="decimal" step="0.1" min="0.1" max="500" class="field mono" />
          </label>
          <label class="sr-field">
            <span>{{ t('admin.strategy.runBudgetPerArmLabel') }}</span>
            <input v-model.number="budgetPerArmUsd" type="number" inputmode="decimal" step="0.1" min="0.1" max="500" class="field mono" />
          </label>
          <label class="sr-field">
            <span>{{ t('admin.strategy.runBudgetEquityLabel') }}</span>
            <input v-model.number="budgetInitialEquity" type="number" inputmode="decimal" step="100" min="100" max="10000000" class="field mono" />
          </label>
          <div class="sr-row">
            <button type="submit" class="btn btn-primary btn-sm" :disabled="busy">
              {{ t('admin.strategy.runBudgetSaveBtn') }}
            </button>
          </div>
        </form>
      </div>

      <div v-if="modelMissing" class="sr-banner-warn sr-runtime" role="status">
        <span>{{ t('admin.strategy.modelUnavailable') }}</span>
        <RouterLink class="btn btn-ghost btn-sm" :to="{ path: '/admin/llm', hash: '#llm-providers', query: { from: 'strategy' } }">{{ t('admin.strategy.configureModel') }}</RouterLink>
      </div>
      <details class="sr-runtime">
        <summary>{{ t('admin.strategy.runDetails') }}</summary>
        <div class="sr-row sr-muted">
          <span v-if="activePrimary">{{ activePrimary.id.slice(0, 8) }} · {{ wb.active_model_status?.effective_model || activePrimary.model_binding?.model }}</span>
          <span>{{ t('admin.strategy.kpiOrderMode') }} · {{ orderModeLabel }}</span>
          <span v-if="controlState">{{ t('admin.strategy.kpiCouncil') }} ·
            {{ controlState.council?.enabled !== false ? t('admin.strategy.enabledBadge') : t('admin.strategy.disabledBadge') }}
          </span>
          <RouterLink v-if="activePrimary" :to="{ path: '/admin/agent', query: buildAskAgentVersionQuery({ id: activePrimary.id }) }"
            class="btn btn-ghost btn-sm">{{ t('admin.strategy.activeBannerAskAgent') }}</RouterLink>
        </div>
        <p class="sr-muted">{{ t('admin.strategy.runMasterShadowHint') }}</p>
        <WorkbenchRuntimeStrip v-if="runtimeDiag" :runtime-diag="runtimeDiag" />
      </details>
    </section>

    <div v-if="wb" class="sr-row sr-nav">
      <div class="seg seg-lg" role="group" :aria-label="t('admin.strategy.viewRun')">
        <button type="button" :class="{ 'seg-on': !compareOpen }"
          :aria-pressed="!compareOpen" @click="compareOpen = false">{{ t('admin.strategy.runSuitesTitle') }}</button>
        <button type="button" class="disabled:opacity-40 disabled:cursor-not-allowed" :class="{ 'seg-on': compareOpen }"
          :aria-pressed="compareOpen" :disabled="!portfolioView" @click="compareOpen = true">{{ t('admin.strategy.performance') }}</button>
      </div>
      <button type="button" class="btn btn-ghost btn-sm" @click="historyModalOpen = true">
        <History :size="13" aria-hidden="true" />{{ t('admin.strategy.runHistoryBtn') }}
      </button>
      <button v-if="isSuperadmin && rollbackVersionIds.length" type="button"
        class="btn btn-ghost btn-sm" :disabled="busy || loading" @click="rollbackPrimary()">
        <RotateCcw :size="13" aria-hidden="true" />{{ t('admin.strategy.workbenchRollback') }}
      </button>
    </div>

    <section v-if="wb && !compareOpen" class="card sr-panel">
      <div class="sr-section-head">
        <div>
          <p class="sr-muted">{{ t('admin.strategy.runSuitesDesc', undefined, { max: maxShadowArms }) }}</p>
        </div>
        <div class="sr-row">
          <div class="seg" role="group" :aria-label="t('admin.strategy.runSuitesTitle')">
            <button
              type="button"
              :class="{ 'seg-on': filterMode === 'all' }"
              :aria-pressed="filterMode === 'all'"
              @click="filterMode = 'all'"
            >
              {{ t('admin.strategy.runFilterAll', undefined, { count: allOnlineVersions.filter((v) => !v.read_only_benchmark).length }) }}
            </button>
            <button
              type="button"
              :class="{ 'seg-on': filterMode === 'fav' }"
              :aria-pressed="filterMode === 'fav'"
              @click="filterMode = 'fav'"
            >
              {{ t('admin.strategy.runFilterFav', undefined, { count: favoriteIds.length }) }}
            </button>
          </div>
          <label v-if="autoUpgradeIds.size > 0" class="sr-inline-check">
            <input v-model="hideAutoUpgrades" type="checkbox" />
            <span>{{ t('admin.strategy.workbenchHideAutoUpgrades', undefined, { count: autoUpgradeIds.size }) }}</span>
          </label>
          <button type="button" class="btn btn-ghost btn-sm" v-if="isSuperadmin" @click="createOpen = true">
            <Plus :size="13" aria-hidden="true" />
            <span>{{ t('admin.strategy.runNewStrategyBtn') }}</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="emit('open-import')">
            <Upload :size="13" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubImportBtn') }}</span>
          </button>
        </div>
      </div>

      <details v-if="experiments.length" class="sr-aux-box">
        <summary>{{ t('admin.strategy.simLab') }}</summary>
        <p class="sr-muted">{{ t('admin.strategy.simNote') }}</p>
        <div v-for="mode in experiments" :key="mode.id" class="sr-row sr-suite">
          <BaseSwitch :modelValue="selectedShadowSet.has(mode.id)" :disabled="!isSuperadmin || busy || loading"
            :label="mode.label" @update:modelValue="(checked: boolean) => toggleSuiteShadow(mode, checked)" />
          <strong>{{ mode.label }}</strong>
          <span>{{ formatSignedPct(portfolioView?.comparison.rows[mode.id]?.return_pct) }}</span>
          <template v-for="arm in shadowArms.filter(a => a.candidate_version_id === mode.id)" :key="arm.arm_id">
            <span class="sr-muted">{{ armStatusLabel(arm.effective_status) }} · {{ arm.initial_equity }} USDT · USD {{ arm.token_usage?.estimated_cost_usd ?? '—' }}</span>
            <span v-if="mode.id.startsWith('sim-lock-')" class="sr-muted">{{ t('admin.strategy.lockStats', undefined, { count: arm.lock_count ?? 0, gaps: arm.mark_gaps ?? 0 }) }}</span>
            <span v-if="mode.id.startsWith('sim-confirm-')" class="sr-muted">{{ t('admin.strategy.confirmStats', undefined, { count: arm.watch_count ?? 0 }) }}</span>
            <button type="button" class="btn btn-sm btn-ghost" @click="divergenceArm = arm">{{ t('admin.strategy.reviewPairs') }}</button>
            <button v-if="isSuperadmin" type="button" class="btn btn-sm btn-ghost" :disabled="busy" @click="resetArm(arm)">{{ t('admin.strategy.runResetArmBtn') }}</button>
          </template>
        </div>
      </details>
      <p v-if="portfolioView?.delivery && Object.keys(portfolioView.delivery).length" class="sr-muted">
        {{ t('admin.strategy.delivery', undefined, { replaced: portfolioView.delivery.replaced ?? 0,
          delayed: portfolioView.delivery.delayed ?? 0, discarded: portfolioView.delivery.discarded ?? 0 }) }}
      </p>
      <p v-if="historical && portfolioView?.comparison.ranking.length" class="sr-muted">
        {{ t('admin.strategy.historical') }} · {{ t(`admin.strategy.period.${windowChoice}`) }}
        <span v-if="!hasBaseline">{{ t('admin.strategy.baselinePending') }}</span>
      </p>
      <div v-if="leaders.length" class="sr-row sr-muted">
        <strong>{{ t('admin.strategy.topShadows') }}</strong>
        <button v-for="id in leaders" :key="id" type="button" class="btn btn-ghost btn-sm sr-pick" @click="compareOpen = true">
          {{ names[id] }} · {{ formatSignedPct(portfolioView?.comparison.rows[id]?.return_pct) }}
        </button>
        <span>{{ t(`admin.strategy.period.${windowChoice}`) }}</span>
      </div>
      <div v-if="selectedShadowSet.size > 0 && !shadowEnabled" class="sr-banner-warn" role="status">
        <span>{{ t('admin.strategy.runShadowSelectedPausedHint') }}</span>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="busy"
          @click="toggleMasterShadow(true)"
        >
          {{ t('admin.strategy.runEnableShadowNowBtn') }}
        </button>
      </div>

      <div v-if="missingStarterCount > 0 && isSuperadmin" class="sr-starters-bar">
        <div class="sr-row">
          <Sparkles :size="14" aria-hidden="true" />
          <span>{{ t('admin.strategy.runStartersBanner', undefined, { count: missingStarterCount }) }}</span>
        </div>
        <div class="sr-row">
          <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="installBuiltInStarters(false)">
            {{ t('admin.strategy.runStartersInstallAllBtn') }}
          </button>
          <button type="button" class="btn btn-primary btn-sm" :disabled="busy" @click="installBuiltInStarters(true)">
            {{ t('admin.strategy.runStartersInstallShadowBtn') }}
          </button>
        </div>
      </div>

      <article v-for="{ ver, primary, arm, stats, rank } in suites" :key="ver.id"
        class="sr-suite" :class="{ 'sr-row-primary': primary, 'sr-revealed': expandedId === ver.id }">
        <div class="sr-suite-grid">
          <div>
            <div class="sr-row">
              <button type="button" class="sr-star-btn" :aria-pressed="favoriteIds.includes(ver.id)"
                :aria-label="t(favoriteIds.includes(ver.id) ? 'admin.strategy.hubUnfavorite' : 'admin.strategy.hubFavorite')"
                @click="toggleFavorite(ver.id)">
                <Star :size="14" :fill="favoriteIds.includes(ver.id) ? 'currentColor' : 'none'" />
              </button>
              <button type="button" class="sr-name" :aria-expanded="expandedId === ver.id" :aria-controls="expandedId === ver.id ? 'suite-details-' + ver.id : undefined"
                @click="expandedId = expandedId === ver.id ? '' : ver.id">
                {{ ver.name }} {{ expandedId === ver.id ? '−' : '+' }}
              </button>
            </div>
            <div class="sr-row sr-muted">
              <span v-if="primary" class="badge badge-up">{{ t('admin.strategy.runPrimaryActiveBadge') }}</span>
              <span v-else-if="arm" class="badge" :class="shadowArmStatusClass(arm.effective_status)">
                {{ armStatusLabel(arm.effective_status) }}
              </span>
              <span v-else>{{ t('admin.strategy.idleSuite') }}</span>
              <span v-if="!primary && arm?.last_llm_eval_at_ms" :title="fmtDateTime(arm.last_llm_eval_at_ms, activeTz)">
                {{ t('admin.strategy.lastDecision') }} {{ sinceEvaluation(arm.last_llm_eval_at_ms) }}
              </span>
              <span v-if="rank" class="mono">#{{ rank }}</span>
              <span>{{ t('admin.strategy.workbenchCadence', undefined, { minutes: ver.cadence_minutes }) }}</span>
            </div>
          </div>
          <div class="sr-numbers mono">
            <div><span>{{ t('admin.strategy.runCompareColReturn') }}</span>
              <strong :class="stats && (stats.return_pct >= 0 ? 'is-up' : 'is-down')">{{ formatSignedPct(stats?.return_pct) }}</strong>
            </div>
            <div><span>{{ t('admin.strategy.runCompareColDd') }}</span>{{ stats ? stats.drawdown_pct + '%' : '—' }}</div>
            <div><span>{{ t('admin.strategy.runCompareColTrades') }}</span>
              {{ stats?.trades == null ? '—' : stats.trades + ' / ' + (stats.win_rate == null ? '—' : stats.win_rate + '%') }}
            </div>
          </div>
          <div class="sr-row sr-ops">
            <template v-if="!primary">
              <span class="sr-muted">{{ t('admin.strategy.runColShadow') }}</span>
              <BaseSwitch :modelValue="selectedShadowSet.has(ver.id)" :disabled="!isSuperadmin || busy || loading"
                :label="t('admin.strategy.runShadowToggleLabel', undefined, { name: ver.name })"
                @update:modelValue="(checked: boolean) => toggleSuiteShadow(ver, checked)" />
              <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm" :disabled="busy || loading"
                @click="openSwitchModal(ver)">{{ t('admin.strategy.runSetPrimaryBtn') }}</button>
            </template>
            <button type="button" class="btn btn-ghost btn-sm" :aria-expanded="expandedId === ver.id" :aria-controls="expandedId === ver.id ? 'suite-details-' + ver.id : undefined"
              @click="expandedId = expandedId === ver.id ? '' : ver.id">{{ t('admin.strategy.moreOps') }}</button>
          </div>
        </div>
        <div v-if="expandedId === ver.id" class="sr-expanded" :id="'suite-details-' + ver.id">
          <p class="sr-muted">{{ ver.id.slice(0, 8) }} · {{ ver.hypothesis || ver.name }}</p>
          <div v-if="arm && !primary" class="sr-row">
            <span>{{ t('admin.strategy.lastDecision') }} {{ arm.last_llm_eval_at_ms ? fmtDateTime(arm.last_llm_eval_at_ms, activeTz) : '—' }}</span>
            <span>{{ t('admin.strategy.nextDecision') }} {{ arm.next_eval_at_ms ? fmtDateTime(arm.next_eval_at_ms, activeTz) : '—' }}</span>
            <span v-if="arm.last_error" role="alert" class="is-down">{{ shadowErrorLabel(arm.last_error) }}</span>
            <span>{{ t('admin.strategy.lifetime') }} · {{ t('admin.strategy.calls') }} {{ arm.token_usage?.attempts ?? 0 }} ·
              {{ '$' + Number(arm.token_usage?.estimated_cost_usd || 0).toFixed(4) }}</span>
            <span v-if="arm.token_usage?.unconfirmed_calls">{{ t('admin.strategy.estimatedCalls') }} {{ arm.token_usage.unconfirmed_calls }}</span>
          </div>
          <div v-if="stats && !primary" class="sr-row">
            <strong>{{ t('admin.strategy.windowTotals') }} · {{ t(`admin.strategy.period.${windowChoice}`) }}</strong>
            <span v-if="stats.alpha_pct != null">{{ t('admin.strategy.runCompareColAlpha') }} {{ formatSignedNumber(stats.alpha_pct) }} pp</span>
            <span>{{ t('admin.strategy.profitFactor') }} {{ stats.profit_factor ?? '—' }}</span>
            <span>{{ t('admin.strategy.runDivergenceBtn') }} {{ stats.divergences }}</span>
            <span>{{ t('admin.strategy.calls') }} {{ stats.calls }} · {{ '$' + stats.cost_usd }}</span>
          </div>
          <div class="sr-row">
            <button type="button" class="btn btn-ghost btn-sm" @click="openDiff(ver.id)">
              <GitCompare :size="13" />{{ t('admin.strategy.workbenchInspectDiff') }}
            </button>
            <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="openClone(ver)">
              <Copy :size="13" />{{ t('admin.strategy.cloneVersionBtn') }}
            </button>
            <button type="button" class="btn btn-ghost btn-sm" @click="openExport(ver)">
              <Download :size="13" />{{ t('admin.strategy.hubExportBtn') }}
            </button>
            <template v-if="arm">
              <button type="button" class="btn btn-ghost btn-sm" @click="divergenceArm = arm">
                {{ t('admin.strategy.reviewPairs') }} ({{ arm.divergence_count }})
              </button>
              <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="resetArm(arm)">
                {{ t('admin.strategy.runResetArmBtn') }}
              </button>
              <button v-if="isSuperadmin" type="button" class="btn btn-ghost btn-sm is-down" :disabled="busy" @click="removeArm(arm)">
                <Trash2 :size="13" />{{ t('admin.strategy.runDeleteArmBtn') }}
              </button>
            </template>
          </div>
          <details v-if="arm" class="sr-table-wrap">
            <summary>{{ t('admin.strategy.fillHistory') }} ({{ arm.recent_trades.length }})</summary>
            <table class="table mono sr-records" :aria-label="t('admin.strategy.fillHistory')">
              <thead><tr>
                <th scope="col">{{ t('admin.strategy.workbenchDivergenceTime') }}</th>
                <th scope="col">{{ t('admin.strategy.symbolSide') }}</th>
                <th scope="col">{{ t('admin.strategy.fillSizePrice') }}</th>
                <th scope="col">{{ t('admin.strategy.netPnl') }}</th>
                <th scope="col">{{ t('admin.strategy.runReason') }}</th>
              </tr></thead>
              <tbody><tr v-for="(fill, i) in arm.recent_trades" :key="i">
                <td :data-label="t('admin.strategy.workbenchDivergenceTime')">{{ fmtDateTime(fill.ts_ms, activeTz) }}</td>
                <td :data-label="t('admin.strategy.symbolSide')">{{ fill.base }} · {{ tradingLabel(fill.pos_side) }}</td>
                <td :data-label="t('admin.strategy.fillSizePrice')">{{ fill.contracts }} × {{ fill.exit_price ?? fill.price }}</td>
                <td :data-label="t('admin.strategy.netPnl')">{{ formatSignedNumber(fill.net_pnl, 4) }}</td>
                <td :data-label="t('admin.strategy.runReason')">{{ fill.decision_reason || fill.exit_reason || '—' }}</td>
              </tr></tbody>
            </table>
          </details>
        </div>
      </article>
    </section>

    <div v-if="portfolioView && compareOpen" class="sr-row">
      <label>{{ t('admin.strategy.compareBase') }}
        <select v-model="simulatedBaseline" name="shadow-base" :aria-label="t('admin.strategy.compareBase')" class="field" :disabled="busy || loading" @change="runAction(focusComparison)">
          <option :value="false">{{ t('admin.strategy.accountCurve') }}</option>
          <option v-if="selectedShadowSet.has(portfolioView.experiments?.mirror || '')" :value="true">{{ t('admin.strategy.mirror') }}</option>
        </select>
      </label>
      <label>{{ t('admin.strategy.pairwise') }}
        <select v-model="comparisonCandidate" name="shadow-candidate" :aria-label="t('admin.strategy.pairwise')" class="field" :disabled="busy || loading" @change="runAction(focusComparison)">
          <option value="">{{ t('admin.strategy.allSelected') }}</option>
          <option v-for="key in [...selectedShadowSet].filter(id => !simulatedBaseline || id !== portfolioView?.experiments?.mirror)"
            :key="key" :value="key">{{ names[key] || key }}</option>
        </select>
      </label>
    </div>
    <ShadowPerformance
      v-if="portfolioView && compareOpen && displayReport"
      :historical="historical"
      :can-promote="isSuperadmin"
      @promote="promoteCandidate"
      :report="displayReport"
      :daily="portfolioView.daily_report"
      :names="names"
      :busy="busy || loading"
      @select="w => runAction(() => loadWindow(w))"
    />

    <!-- 4. Collapsible Aux Info: Shared Signal Hub & Strategy Performance Report -->
    <details v-if="controlState" class="card sr-aux-box">
      <summary class="sr-aux-summary">{{ t('admin.strategy.runAuxTitle') }}</summary>
      <div class="sr-stack sr-aux-body">
        <SharedSignalHubCard
          :sharedSignal="controlState.shared_signal"
          :guardrails="controlState.execution_guardrails"
          :isSuperadmin="isSuperadmin"
          @refresh="emit('changed')"
        />
        <ReportPanel mode="strategy" />
      </div>
    </details>

    <BaseDialog v-if="wb && isSuperadmin" :open="createOpen" :title="t('admin.strategy.workbenchNew')"
      size="lg" @close="createOpen = false">
      <StrategyDraftForm :versions="wb.versions" :busy="busy" @saved="onDraftSaved" />
    </BaseDialog>

    <BaseDialog v-if="wb && isSuperadmin" :open="pickOpen" :title="t('admin.strategy.switchModalTitle')"
      size="md" @close="pickOpen = false">
      <div class="sr-stack">
        <button v-for="v in candidates" :key="v.id" type="button" class="btn btn-ghost sr-pick" @click="openSwitchModal(v)">
          {{ v.name }} · {{ v.id.slice(0, 8) }}
        </button>
      </div>
    </BaseDialog>

    <!-- Switch Primary Modal -->
    <SwitchPrimaryModal
      v-if="wb"
      :open="switchModalOpen"
      :accountScope="wb.account_scope"
      :accountMode="wb.account_mode"
      :currentPrimary="activePrimary"
      :target="switchTarget"
      :canMoveOldToShadow="canMoveOldToShadow"
      :busy="busy"
      @close="switchModalOpen = false; switchTarget = null"
      @confirm="confirmSwitchPrimary"
    />

    <!-- Activation & Rollback History Dialog -->
    <BaseDialog
      :open="historyModalOpen"
      :title="t('admin.strategy.runHistoryTitle')"
      size="lg"
      @close="historyModalOpen = false"
    >
      <div v-if="historyEntries.length" class="sr-table-wrap">
        <table class="table sr-records" :aria-label="t('admin.strategy.runHistoryTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.workbenchHistoryColAction') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchHistoryColChange') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchHistoryColTime') }}</th>
              <th scope="col">{{ t('admin.strategy.workbenchHistoryColOps') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(entry, idx) in historyEntries" :key="`${entry.at}-${idx}`">
              <td :data-label="t('admin.strategy.workbenchHistoryColAction')"><span class="badge">{{ historyActionLabel(entry.action) }}</span></td>
              <td :data-label="t('admin.strategy.workbenchHistoryColChange')"><div>
                {{ entry.from_version ? names[entry.from_version] || entry.from_version.slice(0, 8) : t('admin.strategy.activeBannerDefault') }} →
                <strong>{{ entry.to_version ? names[entry.to_version] || entry.to_version.slice(0, 8) : t('admin.strategy.activeBannerDefault') }}</strong>
              </div></td>
              <td :data-label="t('admin.strategy.workbenchHistoryColTime')" class="mono sr-muted">
                {{ fmtDateTime(entry.at, activeTz) }} · {{ entry.actor || '—' }}
              </td>
              <td :data-label="t('admin.strategy.workbenchHistoryColOps')">
                <button
                  v-if="isSuperadmin && entry.from_version && rollbackVersionIds.includes(entry.from_version)"
                  type="button"
                  class="btn btn-ghost btn-sm"
                  :disabled="busy"
                  @click="rollbackPrimary(entry.from_version)"
                >
                  {{ t('admin.strategy.restoreName', undefined, { name: names[entry.from_version] || entry.from_version.slice(0, 8) }) }}
                </button>
                <span v-else class="sr-muted">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="sr-muted">{{ t('admin.strategy.runHistoryEmpty') }}</p>
    </BaseDialog>

    <!-- Divergence Detail Dialog -->
    <BaseDialog
      :open="Boolean(divergenceArm)"
      :title="t('admin.strategy.runDivergenceTitle', undefined, { name: names[divergenceArm?.candidate_version_id || ''] || divergenceArm?.candidate_name || divergenceArm?.arm_id || '' })"
      size="lg"
      @close="divergenceArm = null"
    >
      <template v-if="divergenceArm">
        <p>{{ t('admin.strategy.armEvidence', undefined, {
          ok: divergenceArm.successful ?? 0, due: divergenceArm.due ?? 0,
          compared: divergenceArm.compared_actions ?? 0, missing: divergenceArm.unmatched ?? 0,
          priceOnly: divergenceArm.price_only ?? 0,
        }) }}</p>
        <p v-if="divergenceArm.minute_bars_replayed || divergenceArm.minute_gaps" :class="divergenceArm.minute_gaps ? 'badge-warn' : 'sr-muted'">
          {{ t('admin.strategy.minuteEvidence', undefined, {
            bars: divergenceArm.minute_bars_replayed ?? 0, gaps: divergenceArm.minute_gaps ?? 0,
          }) }}
        </p>
        <p v-if="gapList(divergenceArm)" class="sr-muted">{{ gapList(divergenceArm) }}</p>
        <p v-if="divergenceArm.token_usage?.market_fingerprint" class="mono sr-muted">
          {{ t('admin.strategy.marketId') }} · {{ divergenceArm.token_usage.market_fingerprint }}
          <span class="badge" :class="divergenceArm.token_usage.market_verified ? 'badge-accent' : 'badge-warn'">
            {{ t(divergenceArm.token_usage.market_verified ? 'admin.strategy.verifiedMarket' : 'admin.strategy.unverifiedMarket') }}
          </span>
        </p>
      </template>
      <div v-if="divergenceArm?.comparisons?.length" class="sr-stack">
        <article v-for="row in divergenceArm.comparisons" :key="row.instId + row.ts_ms" class="sr-suite">
          <div class="sr-row"><strong>{{ row.instId }}</strong> {{ fmtDateTime(row.ts_ms, activeTz) }}
            <span v-if="row.difference" class="badge badge-accent">{{ t(`admin.strategy.difference.${row.difference}`) }}</span>
            <span v-if="row.trigger && row.as_of_ms">{{ row.trigger }} · {{ fmtDateTime(row.as_of_ms, activeTz) }}</span>
            <span v-if="row.source">{{ t(`admin.strategy.difference.${row.source}`) }}</span>
          </div>
          <p>{{ t('admin.strategy.runRolePrimary') }} · {{ tradingLabel(row.primary_action) }} · {{ row.primary_price ?? '—' }}
            · {{ row.primary_state || '—' }} {{ row.primary_reject }} {{ row.primary_exit }}<br />{{ row.live_reason }}</p>
          <p>{{ t('admin.strategy.runColShadow') }} · {{ tradingLabel(row.shadow_action) }} · {{ row.shadow_price ?? '—' }}
            · {{ row.shadow_state }} {{ row.shadow_exit }}<br />{{ row.reason }}</p>
          <span v-if="row.quote?.original" class="mono">{{ row.quote.original }} → {{ row.quote.adjusted ?? '—' }}</span>
        </article>
      </div>
      <div v-else-if="divergenceArm?.recent_divergences?.length" class="sr-table-wrap">
        <table class="table mono num sr-records" :aria-label="t('admin.strategy.workbenchShadowLogTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.strategy.workbenchDivergenceTime') }}</th>
              <th scope="col">{{ t('admin.strategy.instrument') }}</th>
              <th scope="col">{{ t('admin.strategy.runColShadow') }}</th>
              <th scope="col">{{ t('admin.strategy.runRolePrimary') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(d, idx) in divergenceArm.recent_divergences.slice(-20).reverse()" :key="idx">
              <td :data-label="t('admin.strategy.workbenchDivergenceTime')">#{{ d.cycle }} · {{ fmtDateTime(d.ts_ms, activeTz) }}</td>
              <td :data-label="t('admin.strategy.instrument')">{{ d.instId }}</td>
              <td :data-label="t('admin.strategy.runColShadow')"><div>{{ tradingLabel(d.shadow_action) }}<br />{{ d.reason || '—' }}</div></td>
              <td :data-label="t('admin.strategy.runRolePrimary')"><div>{{ tradingLabel(d.live_action) }}<br />{{ d.live_reason || '—' }}</div></td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="sr-muted">{{ t('admin.strategy.runDivergenceEmpty') }}</p>
    </BaseDialog>

    <WorkbenchDiffDrawer
      v-if="diffDrawerOpen && wb"
      :open="diffDrawerOpen"
      :versionId="diffVersionId"
      :versions="wb.versions"
      :defaultBaseId="wb.active_version"
      @close="diffDrawerOpen = false"
    />

    <WorkbenchCloneModal
      v-if="isSuperadmin && cloneParent"
      :open="cloneOpen"
      :parent="cloneParent"
      :busy="busy"
      @close="cloneOpen = false"
      @submit="submitClone"
    />

    <StrategyPackageExportModal
      v-if="exportOpen"
      :open="exportOpen"
      :kind="exportKind"
      :targetId="exportTargetId"
      :defaultName="exportDefaultName"
      @close="exportOpen = false"
    />
  </div>
</template>

<style scoped>
.sr-stack {
  display: grid;
  gap: var(--ds-space-4);
}
.sr-panel {
  display: grid;
  gap: var(--ds-space-3);
  padding: var(--ds-space-4);
}
.sr-hero-grid {
  align-items: start;
}
.sr-primary-box,
.sr-shadow-master {
  display: grid;
  gap: var(--sp-2);
  min-width:0;
  overflow-wrap:anywhere;
}
.sr-eyebrow,
.sr-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}
.sr-eyebrow,
.sr-muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sr-primary-title {
  margin: 0;
  font-size: 1.125rem;
  line-height: 1.35;
}
.sr-shadow-master-head,
.sr-section-head,
.sr-banner-warn,
.sr-starters-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.sr-master-title {
  font-size: var(--text-sm);
  font-weight: 600;
}
.sr-budget-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0,1fr));
  align-items:end;
  gap: var(--sp-2);
  padding-top: var(--sp-2);
  border-top: 1px solid var(--ds-color-border-subtle);
}
.sr-field {
  display: grid;
  gap: var(--sp-1);
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sr-banner-warn {
  padding: var(--sp-2) var(--ds-space-3);
  border: 1px solid var(--warn-line);
  border-radius: var(--r-ctl);
  background: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-xs);
}
.sr-starters-bar {
  padding: var(--sp-2) var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
  font-size: var(--text-xs);
}
.sr-inline-check {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-1);
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sr-table-wrap {
  container-type: inline-size;
  overflow-x: auto;
}
.sr-suite { border-top:1px solid var(--ds-color-border-subtle); padding:var(--ds-space-3); min-width:0; }
.sr-suite-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(16rem,1.15fr) 15.5rem; align-items:center; gap:var(--ds-space-3); }
.sr-name { font:inherit; font-weight:600; border:0; background:transparent; color:inherit; cursor:pointer; padding:0; text-align:left; overflow-wrap:anywhere; }
.sr-ops { justify-content:flex-end; }
.sr-numbers { display:grid; grid-template-columns:1fr 1fr 1.2fr; gap:var(--sp-2); font-size:var(--text-sm); }
.sr-numbers span { display:block; font-size:var(--text-xs); color:var(--ds-color-text-description); }
.sr-expanded { display:grid; gap:var(--ds-space-3); min-width:0; padding-top:var(--ds-space-3); font-size:var(--text-xs); }
.sr-expanded summary { cursor:pointer; }
.sr-stack,.sr-panel,.sr-expanded { min-width:0; grid-template-columns:minmax(0,1fr); }
.sr-panel.sr-hero-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
.sr-stack { container-type:inline-size; }
.sr-runtime { grid-column:1/-1; font-size:var(--text-xs); }
.sr-runtime summary { cursor:pointer; color:var(--ds-color-text-description); }
.sr-runtime[open] > * + * { margin-top:var(--ds-space-2); }
.sr-between,.sr-pick { justify-content:space-between; }
.sr-pick { white-space:normal; height:auto; padding:var(--ds-space-3); overflow-wrap:anywhere; }
.sr-field,.sr-field input { min-width:0; width:100%; }
.sr-nav { gap:var(--ds-space-2); }
.sr-records td { white-space:normal; overflow-wrap:anywhere; }
@container (max-width: 820px) {
  .sr-suite-grid { grid-template-columns:minmax(0,1fr); }
  .sr-ops { justify-content:flex-start; }
}
@container (max-width: 670px) {
  .sr-panel.sr-hero-grid { grid-template-columns:minmax(0,1fr); }
  .sr-primary-box,.sr-shadow-master { gap:var(--sp-1); }
  .sr-panel { padding:var(--ds-space-3); }
  .sr-suite { padding:var(--ds-space-3) 0; }
}
@container (max-width: 700px) {
  .sr-records,.sr-records tbody,.sr-records tr { display:block; min-width:0; width:100%; }
  .sr-records thead { position:absolute; clip-path:inset(50%); height:1px; width:1px; overflow:hidden; }
  .sr-records tr { margin-block:var(--ds-space-2); padding:var(--ds-space-2); border:1px solid var(--ds-color-border-subtle); border-radius:var(--r-ctl); }
  .sr-records td { display:grid; grid-template-columns:minmax(0,35%) minmax(0,1fr); gap:var(--ds-space-2); padding:var(--sp-1); text-align:right; border:0; }
  .sr-records td::before { content:attr(data-label); text-align:left; color:var(--ds-color-text-description); }
}
@media(max-width: 760px) {
  .sr-stack .btn,.sr-records .btn { min-height:40px; height:auto; white-space:normal; }
  .sr-ops .btn-primary { min-width:90px; }
}
.sr-revealed { outline:1px solid var(--ds-color-border-input-focus); outline-offset:-1px; scroll-margin-block:1rem; }
.sr-row-primary {
  background: color-mix(in srgb, var(--up) 6%, transparent);
}
.sr-star-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 2px;
  border: 0;
  background: transparent;
  color: var(--warn);
  cursor: pointer;
}
.is-up {
  color: var(--up);
}
.is-down {
  color: var(--down);
}
.sr-aux-box {
  padding: var(--ds-space-3) var(--ds-space-4);
}
.sr-aux-summary {
  cursor: pointer;
  font-size: var(--text-sm);
  font-weight: 500;
}
.sr-aux-body {
  margin-top: var(--ds-space-3);
}
</style>
