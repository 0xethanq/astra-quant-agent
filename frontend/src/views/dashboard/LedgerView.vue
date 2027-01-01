<script setup lang="ts">
import FayBanner from '../../components/base/FayBanner.vue';
/**
 * LedgerView.vue · AstraQuant 交易台账与订单生命周期中枢
 * 包含：汇总指标 HUD、多维实时筛选工具栏、高密度等宽订单流表格、生命周期穿透抽屉与底层巡检日志
 */
import { computed, ref, watch, onActivated, onDeactivated } from 'vue';
import { Download, ScrollText, Landmark, Zap, Database, RefreshCw } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useLedgerPage, type LedgerFilter } from '../../composables/useLedgerPage';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { fmtNum, fmtSigned, fmtPct, fmtPrice, arrow, dirClass, cleanReason, fmtDate, fmtDateTime, getTzOffsetLabel, parseTime } from '../../utils/format';
import { formatLedgerDuration, normalizeSideCode, resolveExitReasonKey, resolveStrategyKey } from '../../utils/ledgerFormat';
import TimeAgo from '../../components/base/TimeAgo.vue';
import BaseStat from '../../components/base/BaseStat.vue';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import BaseSegmented from '../../components/base/BaseSegmented.vue';
import BaseCollapse from '../../components/base/BaseCollapse.vue';
import BasePager from '../../components/base/BasePager.vue';
import DirTag from '../../components/base/DirTag.vue';
import CryptoLogo from '../../components/dashboard/CryptoLogo.vue';
import LedgerDrawer from '../../components/dashboard/LedgerDrawer.vue';
import { useToast } from '../../composables/useToast';

const store = useDashboardStore();
const { t } = useI18n();
const { activeTz } = useTimezone();
const toast = useToast();

const reviewKeys = ['today', 'yesterday', 'week', 'last_week'] as const;
type PeriodKey = typeof reviewKeys[number];
const { snapshot, committed, loading: loadingFull, failed, errorStatus, cached, canExport, load, exportRows, dispose } = useLedgerPage();
const reviews = computed(() => snapshot.value?.reviews);
const period = ref<PeriodKey>('week');
const review = computed(() => reviews.value?.periods[period.value]);
const allTimeScope = computed(() => !!committed.value.all_time);
const eraResetTime = computed(() => {
  const reset = snapshot.value?.era_reset_time;
  const time = reset && parseTime(reset);
  return time && time.getTime() > Date.UTC(2026, 0, 1) ? reset : '';
});
const priorEra = computed(() => snapshot.value?.prior_era_summary);
const allTimeSummary = computed(() => snapshot.value?.all_time_summary);
const detail = ref<any>(null);
const rows = computed(() => snapshot.value?.trades ?? []);
const pageCount = computed(() => Math.max(1, Math.ceil((snapshot.value?.total ?? 0) / 20)));
const summary = computed(() => snapshot.value?.summary);
const fundingSum = computed(() => summary.value?.funding_fee ?? 0);
const fundingIncome = computed(() => summary.value?.income ?? 0);
const fundingExpense = computed(() => summary.value?.expense ?? 0);
const decisions = computed(() => summary.value ? summary.value.wins + summary.value.losses : 0);
const winRate = computed(() => decisions.value ? 100 * summary.value!.wins / decisions.value : null);

function change(values: Partial<LedgerFilter>) {
  detail.value = null;
  void load({ ...committed.value, page: 1, ...values });
}
function toggleScope() {
  change({ all_time: Number(!allTimeScope.value), inst: 'all' });
}
function field<K extends keyof LedgerFilter>(key: K) {
  return computed({
    get: () => committed.value[key],
    set: (value: LedgerFilter[K]) => change(key === 'mode' ? { [key]: value, inst: 'all' } : { [key]: value }),
  });
}
const page = field('page');
const fMode = field('mode');
const fStatus = field('status');
const fSide = field('side');
const fResult = field('result');
const fInst = field('inst');
const modeOptions = computed(() => [
  { value: 'current', label: t('dash.ledger.current') + (fMode.value === 'current' ? ' · ' + (snapshot.value?.mode === 'live' ? t('dash.ledger.modeLive') : t('dash.ledger.modeDemo')) : '') },
  { value: 'live', label: t('dash.ledger.modeLive') },
  { value: 'demo', label: t('dash.ledger.modeDemo') },
  { value: 'all', label: t('dash.ledger.modeAll') },
]);
const instOptions = computed(() => [{ value: 'all', label: t('common.all') },
  ...(snapshot.value?.instruments ?? []).map(value => ({ value, label: value }))]);

function sideNorm(row: any) {
  return normalizeSideCode(row);
}

let timer: ReturnType<typeof setInterval>;
function refresh() {
  if (!document.hidden && !loadingFull.value) void load();
}
onActivated(() => {
  refresh();
  timer = setInterval(refresh, 15_000);
  document.addEventListener('visibilitychange', refresh);
});
onDeactivated(() => {
  detail.value = null;
  clearInterval(timer);
  document.removeEventListener('visibilitychange', refresh);
  dispose();
});
watch(snapshot, () => {
  const selected = detail.value;
  if (!selected) return;
  detail.value = selected.id ? rows.value.find(row => row.id === selected.id &&
    row.venue === selected.venue && row.environment === selected.environment &&
    row.account_mode === selected.account_mode) ?? null : null;
});

function formatExitReason(row: any): string {
  if (!row) return '--';
  const resolved = resolveExitReasonKey(row);
  if (!resolved) return cleanReason(row.exit_reason);
  if (resolved.key) return t(resolved.key);
  return cleanReason(resolved.raw || row.exit_reason);
}

function formatDuration(row: any): string {
  return formatLedgerDuration(row, t, { parseTime });
}

function formatRowTime(row: any): string {
  if (!row) return '--';
  const ts = row.status === 'holding' ? (row.open_time || row.close_time) : (row.close_time || row.open_time);
  const formatted = fmtDateTime(ts, activeTz.value);
  return formatted === '--' ? '--' : formatted.slice(5, 16);
}

function formatStrategy(row: any): string {
  if (!row) return '--';
  const resolved = resolveStrategyKey(row);
  return resolved.key ? t(resolved.key) : (resolved.raw || '--');
}

async function exportCsv() {
  let trades;
  try {
    trades = await exportRows();
  } catch {
    toast.err(t('dash.ledger.loadFailed'));
    refresh();
    return;
  }
  if (!trades) return;
  const head = ['inst', 'venue', 'account_mode', 'side', 'lever', 'open_time', 'open_px', 'close_time', 'close_px', 'margin', 'fee', 'funding_fee', 'net_pnl', 'roi_pct', 'duration', 'exit_reason', 'strategy'];
  const lines = [head.join(',')];
  for (const x of trades) {
    lines.push(head.map((k) => {
      let val: unknown = x[k] ?? '';
      if (k === 'open_time' || k === 'close_time') {
        const formatted = x[k] ? fmtDateTime(x[k], activeTz.value) : '';
        val = formatted && formatted !== '--' ? `${formatted} ${getTzOffsetLabel(x[k], activeTz.value)}` : '';
      } else if (k === 'side') {
        val = sideNorm(x) !== 'flat' ? sideNorm(x) : (x.side ?? '');
      } else if (k === 'duration') {
        val = formatDuration(x);
      } else if (k === 'exit_reason') {
        val = formatExitReason(x);
      } else if (k === 'strategy') {
        val = formatStrategy(x);
      }
      const text = String(val);
      const safeText = /^[=+@\t\r]/.test(text) ? `'${text}` : text;
      return `"${safeText.replaceAll('"', '""')}"`;
    }).join(','));
  }
  const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `astra-ledger-${fmtDate(new Date(), activeTz.value)}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
  toast.ok(t('dash.ledger.exported'));
}

/* 历史台账行的场所字段（只读降级）。
 * 系统已收口为 OKX 专用：台账**不再提供场所筛选**，也不维护所名表。
 * 但历史行里可能留有早期场所的原始值 —— 一律原样透出、绝不抛错、绝不删除。 */
function venueLabel(v: unknown): string {
  const raw = String(v ?? '').trim();
  if (!raw) return '';
  return raw.toLowerCase() === 'okx' ? 'OKX' : raw;
}

/* —— 数理快照可观测性（证据纪律） ——
 * 标签由后端逐单给出（只认该笔自带的快照证据，绝不回填/推算）。
 * DYNAMICS_OBSERVED = 动力学链完整，可作数理因果归因；
 * PARTIAL          = 只可引用 entry_snapshot 中实际非空的字段；
 * PRICE_ONLY/NONE  = 数理快照不可观测 —— 前台必须明确标注，严禁对
 *                    v/a/j/I、能量积分、偏离面积积分、延续/击穿概率、
 *                    VaR/CVaR 作任何因果陈述（字段缺失本身也不是证据）。 */
const OBS_TAGS = ['DYNAMICS_OBSERVED', 'PARTIAL', 'PRICE_ONLY', 'NONE'] as const;
type ObsTag = (typeof OBS_TAGS)[number];

function obsTag(x: any): ObsTag {
  const v = String(x?.snapshot_observability || 'NONE').toUpperCase();
  return ((OBS_TAGS as readonly string[]).includes(v) ? v : 'NONE') as ObsTag;
}
function obsLabel(x: any): string {
  const tag = obsTag(x);
  if (tag === 'DYNAMICS_OBSERVED') return t('dash.ledger.observability.observed');
  if (tag === 'PARTIAL') return t('dash.ledger.observability.partial');
  if (tag === 'PRICE_ONLY') return t('dash.ledger.observability.priceOnly');
  return t('dash.ledger.observability.none');
}
function obsBadge(x: any): string {
  const tag = obsTag(x);
  if (tag === 'DYNAMICS_OBSERVED') return t('dash.ledger.observability.badgeObserved');
  if (tag === 'PARTIAL') return t('dash.ledger.observability.badgePartial');
  if (tag === 'PRICE_ONLY') return t('dash.ledger.observability.badgePriceOnly');
  return t('dash.ledger.observability.badgeNone');
}
function obsToneCls(x: any): string {
  const tag = obsTag(x);
  if (tag === 'DYNAMICS_OBSERVED') return 'text-[var(--up)] bg-[var(--up-bg)]';
  if (tag === 'PARTIAL') return 'text-[var(--warn)] bg-[var(--warn-bg)]';
  return 'text-[var(--ink-3)] bg-[var(--surface-2)]';
}

function isScaleOutRow(row: any): boolean {
  if (row?.is_scale_out_leg === true) return true;
  if (row?.is_scale_out_leg === false) return false;
  const isHolding = String(row?.status || '').toLowerCase() === 'holding';
  return (isHolding && Number(row?.scale_out_phase || 0) >= 1)
    || String(row?.exit_reason || '').includes('分批')
    || String(row?.side || '').includes('分批')
    || String(row?.action_type || '').includes('分批');
}

/** 当前筛选集的确定性可观测性审计（宿主统计，非模型推断）。 */
const snapshotAudit = computed(() => {
  const counts: Record<ObsTag, number> = { DYNAMICS_OBSERVED: 0, PARTIAL: 0, PRICE_ONLY: 0, NONE: 0 };
  for (const x of rows.value) counts[obsTag(x)] += 1;
  return { ...counts, total: rows.value.length, unobservable: counts.PRICE_ONLY + counts.NONE };
});

</script>

<template>
  <div class="w-full desk-page">
    <FayBanner scene="city">
      <h1>{{ t('dash.ledger.title') }}</h1>
    </FayBanner>
    <div class="desk-heading flex items-center justify-between gap-2">
      <div class="flex flex-col gap-1 text-3xs text-[var(--ink-3)]" role="status" aria-live="polite">
        <template v-if="snapshot">
          <span class="num">
            <strong :class="allTimeScope ? 'text-[var(--warn)]' : 'text-[var(--ink-1)]'">{{ allTimeScope ? t('dash.ledger.scopeAllBadge') : t('dash.ledger.scopeCycleBadge') }}</strong>
            · {{ t('dash.ledger.countRecords', undefined, { a: snapshot.total, b: snapshot.scope_total }) }}
          </span>
          <span v-if="snapshot.updated_at">
            {{ t('dash.ledger.updated') }}
            <TimeAgo class="sm:hidden" :time="snapshot.updated_at" />
            <span class="hidden sm:inline">{{ fmtDateTime(snapshot.updated_at, activeTz) }}</span>
          </span>
        </template>
        <span v-if="loadingFull">{{ t('dash.shell.gateLoading') }}</span>
        <span v-if="failed && snapshot" class="text-[var(--warn)]">{{ t('dash.ledger.stale') }}</span>
        <span v-else-if="cached">{{ t('dash.ledger.cached') }}</span>
        <span v-if="snapshot && snapshot.health !== 'ok'" class="text-[var(--warn)]">{{ t('dash.ledger.healthWarning') }} · {{ t(`dash.ledger.health.${snapshot.health}`) }}</span>
        <span v-if="snapshot?.unlabeled">{{ t('dash.ledger.unlabeled', undefined, { n: snapshot.unlabeled }) }}</span>
      </div>

      <div class="ms-auto flex items-center gap-1">
        <button type="button" class="btn btn-quiet btn-icon sm:w-auto sm:px-2"
          :title="allTimeScope ? t('dash.ledger.loadCycleHistory') : t('dash.ledger.loadAllHistory')"
          :disabled="loadingFull" @click="toggleScope">
          <Database :size="16" aria-hidden="true" />
          <span class="sr-only sm:not-sr-only">{{ allTimeScope ? t('dash.ledger.loadCycleHistory') : t('dash.ledger.loadAllHistory') }}</span>
        </button>
        <button type="button" class="btn btn-quiet btn-icon sm:w-auto sm:px-2"
          :title="t('dash.ledger.exportCsv')" :disabled="!canExport" @click="exportCsv">
          <Download :size="16" aria-hidden="true" />
          <span class="sr-only sm:not-sr-only">{{ t('dash.ledger.exportCsv') }}</span>
        </button>
        <button v-if="snapshot || loadingFull" type="button" class="btn btn-quiet btn-icon"
          :title="t(failed ? 'dash.shell.gateRetry' : 'common.refresh')"
          :aria-label="t(failed ? 'dash.shell.gateRetry' : 'common.refresh')"
          :disabled="loadingFull" @click="refresh">
          <RefreshCw :size="14" class="shrink-0" :class="{ 'animate-spin': loadingFull }" aria-hidden="true" />
        </button>
      </div>
    </div>

    <div v-if="!snapshot && !loadingFull && failed" class="mb-4">
      <div role="alert" class="state-block is-error">
        <p class="state-title">
          {{ store.notice === 'setup' ? t('dash.ledger.setupNeededTitle') : t('dash.ledger.serviceUnavailableTitle') }}
        </p>
        <p class="state-desc">
          <template v-if="store.notice === 'setup'">
            {{ t('dash.ledger.setupNeededDesc') }}{{ errorStatus ? ` (HTTP ${errorStatus})` : '' }}
          </template>
          <template v-else-if="errorStatus">
            {{ t('dash.ledger.serviceUnavailableDesc', undefined, { status: errorStatus }) }}
          </template>
          <template v-else>
            {{ t('dash.ledger.loadFailed') }}
          </template>
        </p>
        <div class="mt-2 flex flex-wrap items-center justify-center gap-2">
          <button class="btn btn-primary btn-sm" type="button" :disabled="loadingFull" @click="refresh">
            {{ t('dash.shell.gateRetry') }}
          </button>
          <RouterLink v-if="store.notice === 'setup'" to="/admin/account#exchange-credentials" class="btn btn-ghost btn-sm">
            {{ t('dash.ledger.openAccountSetup') }}
          </RouterLink>
          <RouterLink to="/admin/system/health" class="btn btn-ghost btn-sm">
            {{ t('dash.ledger.openHealthCenter') }}
          </RouterLink>
        </div>
      </div>
    </div>
    <template v-if="snapshot && summary">
      <!-- 透明策略纪元披露条：不删除、不隐藏旧版历史，并列说明起算时间与旧版归档摘要 -->
      <div
        v-if="eraResetTime && ((priorEra && priorEra.closed_count > 0) || allTimeScope)"
        class="mb-5 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-[var(--line-1)] bg-[var(--surface-2)] px-3.5 py-2.5 text-2xs font-mono text-[var(--ink-2)]"
      >
        <span v-if="!allTimeScope">
          {{ t('dash.ledger.eraCycleNotice', undefined, { since: fmtDateTime(eraResetTime, activeTz) }) }}
        </span>
        <span v-else>
          {{ t('dash.ledger.eraAllNotice', undefined, { n: allTimeSummary?.closed_count ?? snapshot.total, since: fmtDateTime(eraResetTime, activeTz) }) }}
        </span>
        <span
          v-if="!allTimeScope && priorEra && priorEra.closed_count > 0"
          class="font-semibold"
          :class="priorEra.net_pnl >= 0 ? 'up' : 'down'"
        >
          {{ t('dash.ledger.eraPriorArchive', undefined, { n: priorEra.closed_count, pnl: fmtSigned(priorEra.net_pnl) }) }}
        </span>
      </div>

      <!-- 台账汇总（保持 BaseStat delta-tone 契约） -->
      <div class="desk-summary mb-6 grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-x-4 gap-y-4">
        <BaseStat :bare="true" :label="t('dash.ledger.summary.total')" :value="fmtNum(summary.closed_count, 0)" />
        <BaseStat
          :bare="true"
          :label="t('dash.ledger.summary.winRate')"
          :value="winRate != null ? fmtNum(winRate, 1) + '%' : '--'"
          :delta="`${summary.wins} / ${decisions}`"
          delta-tone="muted"
        />
        <BaseStat :bare="true" :label="t('dash.ledger.summary.net')" :value="fmtSigned(summary.net_pnl)" />
        <BaseStat :bare="true" :label="t('dash.ledger.summary.fees')" :value="summary.fees ? `-${fmtNum(summary.fees, 2)}` : fmtNum(0, 2)" />
        <BaseStat
          :bare="true"
          :label="t('dash.ledger.summary.fundingNet')"
          :value="fmtSigned(fundingSum)"
          :delta="`${fundingIncome ? '+' + fmtNum(fundingIncome, 2) : fmtNum(0, 2)} / ${fundingExpense ? '-' + fmtNum(fundingExpense, 2) : fmtNum(0, 2)}`"
          :delta-tone="fundingSum >= 0 ? 'up' : 'down'"
          :hint="t('dash.ledger.summary.fundingNetHint')"
        />
        <BaseStat
          :bare="true"
          :label="t('dash.ledger.summary.pf')"
          :value="summary.profit_factor != null ? fmtNum(summary.profit_factor, 2) : '--'"
          :delta="t('dash.ledger.summary.pfSource', undefined, { n: summary.closed_count })"
          delta-tone="muted"
          :hint="t('dash.ledger.summary.tipPf')"
        />
      </div>

      <p class="mb-4 text-xs text-[var(--ink-2)]">
        {{ t('dash.ledger.breakdown', undefined, { wins: summary.wins, losses: summary.losses, scratch: summary.scratch }) }}
        <span v-if="snapshot.holding_count"> · {{ t('dash.ledger.unrealized') }} {{ fmtSigned(summary.unrealized) }} USDT</span>
      </p>
      <div
        v-if="snapshotAudit.unobservable > 0"
        class="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 text-3xs font-mono"
      >
        <span
          v-if="snapshotAudit.unobservable"
          class="rounded-xs px-2 py-0.5 font-medium"
          style="color: var(--ink-2); background-color: var(--surface-2)"
        >
          {{ t('dash.ledger.observability.unobservable', undefined, { n: snapshotAudit.unobservable, total: snapshotAudit.total }) }}
        </span>
      </div>

      <!-- 色调分层台账卡片 -->
      <details v-if="review" class="card mb-4 p-4 overflow-x-auto">
        <summary class="cursor-pointer">{{ t('dash.ledger.reviewTitle') }}</summary>
        <div class="flex items-center flex-wrap gap-2 my-3">
          <select v-model="period" class="field" :aria-label="t('dash.ledger.reviewTitle')">
            <option v-for="key in reviewKeys" :key="key" :value="key">{{ t(`dash.ledger.periods.${key}`) }}</option>
          </select>
          <span class="mono">{{ review.start }} {{ snapshot.timezone }}</span>
          <span>{{ t('dash.ledger.reviewScope', undefined, { count: reviews?.excluded ?? 0 }) }}</span>
        </div>
        <table v-if="review.rows.length" class="table" :aria-label="t('dash.ledger.reviewTitle')">
          <thead><tr>
            <th scope="col">{{ t('dash.ledger.reviewGroup') }}</th>
            <th scope="col">{{ t('dash.ledger.reviewContext') }}</th>
            <th scope="col">{{ t('dash.ledger.reviewWins') }}</th>
            <th scope="col">{{ t('dash.ledger.reviewNet') }}</th>
            <th scope="col">{{ t('dash.ledger.summary.fees') }} (USDT)</th>
          </tr></thead>
          <tbody>
            <tr v-for="row in review.rows" :key="JSON.stringify([row.venue, row.mode, row.symbol, row.side, row.regime, row.exit, row.source])">
              <th scope="row">{{ venueLabel(row.venue) }} · {{ row.mode }} · {{ row.symbol }} · {{ row.side }}</th>
              <td>{{ row.regime }} · {{ row.exit }} ({{ row.source }})</td>
              <td class="mono">{{ row.wins }} / {{ row.trades }}</td>
              <td class="mono">{{ row.net }}</td>
              <td class="mono">{{ row.fees ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else>{{ t('dash.ledger.reviewEmpty') }}</p>
      </details>

      <div class="dsh-card overflow-hidden">
        <!-- 筛选栏 -->
        <header :inert="loadingFull" class="dsh-card-header flex flex-wrap items-center justify-between gap-2">
          <div class="ledger-filters flex flex-wrap items-center gap-2">
            <BaseSegmented
              v-model="fStatus"
              :label="t('dash.ledger.col.status')"
              :options="[
                { value: 'all', label: t('common.all') },
                { value: 'closed', label: t('dash.ledger.status.closed') },
                { value: 'holding', label: t('status.running') },
              ]"
            />
            <BaseSegmented
              v-model="fSide"
              :label="t('dash.ledger.filters.dir')"
              :options="[
                { value: 'all', label: t('common.all') },
                { value: 'long', label: t('common.dir.long') },
                { value: 'short', label: t('common.dir.short') },
              ]"
            />
            <BaseSegmented
              v-model="fResult"
              :label="t('dash.ledger.filters.result')"
              :options="[
                { value: 'all', label: t('common.all') },
                { value: 'win', label: t('dash.ledger.filters.results.win') },
                { value: 'scratch', label: t('dash.ledger.filters.results.scratch') },
                { value: 'loss', label: t('dash.ledger.filters.results.loss') },
              ]"
            />
          </div>

          <div class="flex flex-wrap items-center gap-2 w-full sm:w-auto sm:ms-auto">
            <select
              v-model="fMode"
              :aria-label="t('dash.ledger.filters.mode')" 
              class="min-w-0 max-w-full h-9 rounded border border-[var(--line-1)] px-2.5 text-3xs transition-colors focus:outline-none focus:border-[var(--ds-color-border-input-focus)] focus:ring-1 focus:ring-[var(--ds-color-border-input-focus)]"
              style="background-color: var(--surface-2); color: var(--ink-1)"
            >
              <option v-for="mo in modeOptions" :key="mo.value" :value="mo.value">{{ mo.label }}</option>
            </select>

            <select
              v-model="fInst"
              :aria-label="t('dash.ledger.filters.symbol')" 
              class="min-w-0 max-w-full h-9 rounded border border-[var(--line-1)] px-2.5 text-3xs transition-colors focus:outline-none focus:border-[var(--ds-color-border-input-focus)] focus:ring-1 focus:ring-[var(--ds-color-border-input-focus)]"
              style="background-color: var(--surface-2); color: var(--ink-1)"
            >
              <option v-for="o in instOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </div>
        </header>

        <!-- 数据为空 -->
        <BaseEmpty v-if="!snapshot.total" :text="t('dash.ledger.empty')" />

        <!-- 数据表 -->
        <template v-else>
          <div class="overflow-x-auto">
            <table class="table w-full" :aria-label="t('dash.ledger.title')">
              <thead>
                <tr>
                  <th scope="col" class="min-w-[180px]">{{ t('dash.ledger.col.symbol') }}</th>
                  <th scope="col" class="col-num min-w-[100px]">{{ t('dash.ledger.col.entry') }} / {{ t('dash.ledger.col.exit') }}</th>
                  <th scope="col" class="col-num min-w-[90px]">{{ t('dash.ledger.col.pnl') }}</th>
                  <th scope="col" class="col-num min-w-[85px]">{{ t('dash.ledger.col.fees') }}</th>
                  <th scope="col" class="min-w-[65px]">{{ t('dash.ledger.col.hold') }}</th>
                  <th scope="col" class="max-w-[180px]">{{ t('dash.ledger.col.exitReason') }}</th>
                  <th scope="col" class="text-right min-w-[95px]">{{ t('dash.ledger.col.time') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(x, index) in rows"
                  :key="JSON.stringify([x.environment, x.account_mode, x.venue, x.id ?? index])"
                  class="clickable transition-colors hover:bg-[var(--surface-2)]"
                  tabindex="0"
                  @click="detail = x"
                  @keydown.enter="detail = x"
                  @keydown.space.prevent="detail = x"
                >
                  <td>
                    <div class="flex items-center gap-1.5 flex-wrap">
                      <CryptoLogo :symbol="x.inst" :size="16" />
                      <span class="num font-mono font-semibold text-sm text-[var(--ink-strong)]">{{ x.inst }}</span>
                      <DirTag :dir="x.side_code || x.side" />
                      <span v-if="fMode === 'all'" class="text-3xs text-[var(--ink-2)]">{{ x.environment || x.account_mode || '—' }}</span>
                      <span
                        v-if="x.lever"
                        class="rounded px-1.5 py-0.5 text-3xs font-mono"
                        style="background-color: var(--surface-2); color: var(--ink-2)"
                      >
                        {{ x.lever }}
                      </span>
                    </div>
                    <div
                      v-if="(x.venue && String(x.venue).toLowerCase() !== 'okx') || x.council || obsTag(x) !== 'DYNAMICS_OBSERVED' || isScaleOutRow(x)"
                      class="mt-1 flex items-center gap-1 flex-wrap"
                    >
                      <span
                        v-if="x.venue && String(x.venue).toLowerCase() !== 'okx'"
                        class="rounded px-1 py-0.5 text-3xs font-mono font-semibold"
                        style="background-color: var(--surface-2); color: var(--ink-3)"
                      >
                        {{ venueLabel(x.venue) }}
                      </span>
                      <span
                        v-if="x.council?.ran"
                        class="dsh-pill !h-5 !px-1 text-3xs"
                        :title="x.council.adopted_role ? t('dash.ledger.council.adopted', undefined, { seat: x.council.adopted_role }) : t('dash.ledger.council.ran')"
                      >
                        <Landmark class="w-3 h-3" />
                      </span>
                      <span
                        v-else-if="x.council"
                        class="dsh-pill !h-5 !px-1 text-3xs"
                        :title="t('dash.ledger.council.degraded')"
                      >
                        <Zap class="w-3 h-3" />
                      </span>
                      <!-- 数理快照异常标记：仅在快照不完整时提示，全部观测到时保持行面干净 -->
                      <span
                        v-if="obsTag(x) !== 'DYNAMICS_OBSERVED'"
                        class="rounded px-1.5 py-0.5 text-3xs font-medium"
                        :class="obsToneCls(x)"
                        :title="`${obsLabel(x)} · ${t('dash.ledger.observability.missingFields')} ${t('dash.ledger.observability.noBackfill')}`"
                      >
                        {{ obsBadge(x) }}
                      </span>
                      <!-- 分批止盈状态徽章 -->
                      <span
                        v-if="isScaleOutRow(x)"
                        class="rounded px-1.5 py-0.5 text-3xs font-mono font-medium text-[var(--accent)] bg-[var(--accent-bg)]"
                        :title="t('dash.ledger.scaleOutTitle')"
                      >
                        {{ t('dash.ledger.scaleOutShort') }}
                      </span>
                    </div>
                  </td>
                  <td class="col-num font-mono">
                    <span class="block text-xs font-medium text-[var(--ink-strong)]">{{ fmtPrice(x.open_px) }}</span>
                    <span class="block text-3xs" :class="x.status === 'holding' ? 'text-[var(--accent)] font-medium' : 'text-[var(--ink-3)]'">
                      {{ x.status === 'holding' ? t('status.running') : fmtPrice(x.close_px) }}
                    </span>
                  </td>
                  <td class="col-num font-mono" :class="dirClass(x.net_pnl)">
                    <span class="block font-medium">{{ arrow(x.net_pnl) }} {{ fmtSigned(x.net_pnl) }}</span>
                    <span class="block text-3xs text-[var(--ink-3)]">{{ fmtPct(x.roi_pct) }}</span>
                  </td>
                  <td class="col-num font-mono text-[var(--ink-2)]">
                    <span class="whitespace-nowrap">{{ fmtNum(Math.abs(Number(x.fee) || 0), 2) }}</span>
                    <span
                      v-if="Math.abs(Number(x.funding_fee || 0)) >= 0.005"
                      class="block text-3xs whitespace-nowrap"
                      :class="Number(x.funding_fee) >= 0 ? 'text-[var(--up)]' : 'text-[var(--down)]'"
                    >
                      {{ t('dash.ledger.fundingTag') }} {{ Number(x.funding_fee) >= 0 ? '+' : '' }}{{ fmtNum(x.funding_fee, 2) }}
                    </span>
                  </td>
                  <td class="num font-mono text-3xs text-[var(--ink-2)]">{{ formatDuration(x) }}</td>
                  <td class="text-3xs text-[var(--ink-2)] max-w-48 truncate" :title="formatExitReason(x)">
                    {{ formatExitReason(x) }}
                  </td>
                  <td class="num font-mono text-3xs text-right text-[var(--ink-3)]">
                    {{ formatRowTime(x) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="border-t border-[var(--line-3)] p-3.5">
            <BasePager :inert="loadingFull" v-model:page="page" :page-count="pageCount" :total="snapshot.total" />
          </div>
        </template>
      </div>

      <!-- 巡检日志 -->
      <div class="mt-6">
        <BaseCollapse>
          <template #head>
            <span class="flex items-center gap-2 text-sm font-semibold text-[var(--ink-strong)]">
              <ScrollText class="h-3.5 w-3.5 text-[var(--accent)]" />
              {{ t('dash.ledger.logs.title') }}
            </span>
          </template>
          <div class="scroll-y max-h-80 p-2">
            <BaseEmpty v-if="!store.logs.length" :text="t('dash.ledger.logs.empty')" />
            <pre
              v-else
              class="py-1 font-mono text-3xs leading-body whitespace-pre-wrap select-text"
              tabindex="0"
              style="color: var(--ink-2)"
            >{{ store.logs.join('\n') }}</pre>
          </div>
        </BaseCollapse>
      </div>

      <!-- 订单生命周期穿透抽屉 -->
      <LedgerDrawer :trade="detail" @close="detail = null" />
    </template>
  </div>
</template>

<style scoped>
.ledger-filters { max-width: 100%; }
.ledger-filters :deep(.seg) { max-width: 100%; overflow-x: auto; }
@media (max-width: 639px) {
  .ledger-filters { width: 100%; }
  .ledger-filters :deep(.seg) { width: 100%; }
  .ledger-filters :deep(.seg-tab) { flex: 1 0 auto; min-height: 34px; }
}
</style>
