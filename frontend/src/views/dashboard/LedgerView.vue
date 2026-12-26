<script setup lang="ts">
/**
 * LedgerView.vue · AstraQuant 交易台账与订单生命周期中枢
 * 包含：汇总指标 HUD、多维实时筛选工具栏、高密度等宽订单流表格、生命周期穿透抽屉与底层巡检日志
 */
import { computed, ref, watch, onMounted } from 'vue';
import { Download, ScrollText, Landmark, Zap, Database } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { fmtNum, fmtSigned, fmtPct, fmtPrice, arrow, dirClass, cleanReason, fmtDate, fmtDateTime, getTzOffsetLabel, parseTime } from '../../utils/format';
import { formatLedgerDuration, normalizeSideCode, resolveExitReasonKey, resolveStrategyKey } from '../../utils/ledgerFormat';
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
type ReviewRow = { regime: string; exit: string; source: string; venue: string; mode: string; symbol: string; side: string; net: string; fees: string | null; wins: number; trades: number };
const reviews = ref<{ excluded: number; periods: Record<PeriodKey, { start: string; rows: ReviewRow[] }> }>();
const period = ref<PeriodKey>('week');
const review = computed(() => reviews.value?.periods[period.value]);
const fullTrades = ref<any[]>([]);
const fullLoaded = ref<boolean>(false);
const loadingFull = ref<boolean>(false);
const allTimeScope = ref<boolean>(false);
const eraResetTime = ref<string>('');
const priorEra = ref<{ closed_count: number; net_pnl: number; wins: number; losses: number } | null>(null);
const allTimeSummary = ref<{ closed_count: number; net_pnl: number; wins: number; losses: number } | null>(null);

async function loadFullLedger(requestAll = false) {
  if (loadingFull.value) return;
  loadingFull.value = true;
  try {
    const res = await fetch(`/api/v1/public/ledger?all_time=${requestAll ? 1 : 0}`, {
      signal: AbortSignal.timeout(30_000),
    });
    const json = res.ok ? await res.json() : null;
    if (!Array.isArray(json?.trades)) {
      toast.err(t('dash.ledger.loadFailed'));
      return;
    }
    const resetAt = typeof json.era_reset_time === 'string' ? parseTime(json.era_reset_time) : null;
    const changed = allTimeScope.value !== requestAll;
    allTimeScope.value = requestAll;
    reviews.value = json.reviews;
    fullTrades.value = json.trades;
    fullLoaded.value = true;
    eraResetTime.value = resetAt && resetAt.getTime() > Date.UTC(2026, 0, 1) ? json.era_reset_time : '';
    priorEra.value = json.prior_era_summary ?? null;
    allTimeSummary.value = json.all_time_summary ?? null;
    if (changed) {
      const count = json.closed_count ?? fullTrades.value.length;
      toast.ok(requestAll
        ? t('dash.ledger.loadedAll', undefined, { n: count })
        : t('dash.ledger.loadedCycle', undefined, { n: count }));
    }
  } catch {
    toast.err(t('dash.ledger.loadNetworkError'));
  } finally {
    loadingFull.value = false;
  }
}

function toggleScope() {
  void loadFullLedger(!allTimeScope.value);
}

onMounted(() => { void loadFullLedger(); });

const all = computed<any[]>(() => (fullLoaded.value ? fullTrades.value : ((store.data as any)?.trades || [])));
const perf = computed<any>(() => (store.data as any)?.performance || {});

/* —— 筛选状态 —— */
const fMode = ref<'all' | 'live' | 'demo'>('all');
const fStatus = ref<'all' | 'closed' | 'holding'>('closed');
const fSide = ref<'all' | 'long' | 'short'>('all');
const fResult = ref<'all' | 'win' | 'loss'>('all');
const fInst = ref('all');

const modeOptions = computed(() => [
  { value: 'all', label: t('dash.ledger.modeAll') },
  { value: 'live', label: t('dash.ledger.modeLive') },
  { value: 'demo', label: t('dash.ledger.modeDemo') },
]);

const instOptions = computed(() => {
  const set = new Set<string>(all.value.map((x) => x.inst));
  return [{ value: 'all', label: t('common.all') }, ...Array.from(set).sort().map((s) => ({ value: s, label: s }))];
});

function sideNorm(row: any): 'long' | 'short' | 'flat' {
  return normalizeSideCode(row);
}

const filtered = computed(() =>
  all.value.filter((x) => {
    if (fMode.value !== 'all') {
      const m = String(x.account_mode || x.environment || 'live').toLowerCase();
      if (fMode.value === 'live' && !m.includes('live')) return false;
      if (fMode.value === 'demo' && !m.includes('demo')) return false;
    }
    if (fStatus.value === 'closed' && x.status === 'holding') return false;
    if (fStatus.value === 'holding' && x.status !== 'holding') return false;
    if (fSide.value !== 'all' && sideNorm(x) !== fSide.value) return false;
    if (fResult.value === 'win' && !(Number(x.net_pnl) > 0)) return false;
    if (fResult.value === 'loss' && !(Number(x.net_pnl) <= 0)) return false;
    if (fInst.value !== 'all' && x.inst !== fInst.value) return false;
    return true;
  }),
);

/* —— 分页与重置 —— */
const page = ref(1);
const PAGE = 20;
const pageCount = computed(() => Math.max(1, Math.ceil(filtered.value.length / PAGE)));

watch([fMode, fStatus, fSide, fResult, fInst], () => { page.value = 1; });
watch(filtered, () => { if (page.value > pageCount.value) page.value = pageCount.value; });
const rows = computed(() => filtered.value.slice((page.value - 1) * PAGE, page.value * PAGE));

/* —— 统计指标 —— */
const netSum = computed(() => filtered.value.reduce((s, x) => s + (Number(x.net_pnl) || 0), 0));
const feeSum = computed(() => filtered.value.reduce((s, x) => s + Math.abs(Number(x.fee) || 0), 0));
const fundingSum = computed(() => filtered.value.reduce((s, x) => s + (Number(x.funding_fee) || 0), 0));
const fundingIncome = computed(() => filtered.value.reduce((s, x) => s + Math.max(0, Number(x.funding_fee) || 0), 0));
const fundingExpense = computed(() => filtered.value.reduce((s, x) => s + Math.abs(Math.min(0, Number(x.funding_fee) || 0)), 0));
const wins = computed(() => filtered.value.filter((x) => Number(x.net_pnl) > 0).length);
const winRate = computed(() => (filtered.value.length ? Math.round((wins.value / filtered.value.length) * 1000) / 10 : null));
const scopeProfitFactor = computed<number | null>(() => {
  if (!fullLoaded.value) {
    return perf.value.profit_factor != null ? Number(perf.value.profit_factor) : null;
  }
  const closedRows = filtered.value.filter((x) => String(x.status || '').toLowerCase() !== 'holding');
  if (!closedRows.length) return null;
  const grossWin = closedRows.reduce((s, x) => s + Math.max(0, Number(x.net_pnl) || 0), 0);
  const grossLoss = closedRows.reduce((s, x) => s + Math.abs(Math.min(0, Number(x.net_pnl) || 0)), 0);
  if (grossLoss <= 0) return grossWin > 0 ? 99.99 : null;
  return Math.round((grossWin / grossLoss) * 100) / 100;
});

const detail = ref<any>(null);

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

function exportCsv() {
  const head = ['inst', 'venue', 'account_mode', 'side', 'lever', 'open_time', 'open_px', 'close_time', 'close_px', 'margin', 'fee', 'funding_fee', 'net_pnl', 'roi_pct', 'duration', 'exit_reason', 'strategy'];
  const lines = [head.join(',')];
  for (const x of filtered.value) {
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
      return `"${String(val).replaceAll('"', '""')}"`;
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
  for (const x of filtered.value) counts[obsTag(x)] += 1;
  return { ...counts, total: filtered.value.length, unobservable: counts.PRICE_ONLY + counts.NONE };
});

/** /api/all 台账截断披露（存在省略时显式提示条数，绝不静默截断） */
const truncation = computed<{ kept: number; total: number } | null>(() => {
  const o = (store.data as any)?._meta?.omitted?.trades;
  const kept = Number(o?.kept);
  const total = Number(o?.total);
  if (!Number.isFinite(kept) || !Number.isFinite(total) || kept >= total) return null;
  return { kept, total };
});
</script>

<template>
  <div class="w-full">
    <!-- 无边框舒展页头 -->
    <div class="mb-6 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div class="flex items-baseline gap-3 flex-wrap">
        <h1 class="text-2xl font-semibold tracking-tight text-[var(--ink-strong)]">
          {{ t('dash.ledger.title') }}
        </h1>
        <span class="text-3xs font-mono text-[var(--ink-3)]">
          <span :class="allTimeScope ? 'text-[var(--warn)]' : 'text-[var(--ds-color-brand)]'">{{ allTimeScope ? t('dash.ledger.scopeAllBadge') : t('dash.ledger.scopeCycleBadge') }}</span>
          · {{ t('dash.ledger.countRecords', undefined, { a: filtered.length, b: all.length }) }}
        </span>
      </div>

      <div class="flex items-center gap-1.5">
        <button
          type="button"
          class="btn btn-quiet btn-sm text-3xs font-mono cursor-pointer inline-flex items-center gap-1.5 rounded-md transition-colors"
          :title="allTimeScope ? t('dash.ledger.loadCycleHistory') : t('dash.ledger.loadAllHistory')"
          :disabled="loadingFull"
          @click="toggleScope"
        >
          <Database class="h-3.5 w-3.5 text-[var(--ink-3)]" :class="{ 'animate-spin': loadingFull }" />
          <span>{{ allTimeScope ? t('dash.ledger.loadCycleHistory') : t('dash.ledger.loadAllHistory') }}</span>
        </button>

        <button type="button"
          class="btn btn-quiet btn-sm text-3xs font-mono cursor-pointer inline-flex items-center gap-1.5 rounded-md transition-colors"
          :disabled="!filtered.length"
          @click="exportCsv"
        >
          <Download class="h-3.5 w-3.5 text-[var(--ds-color-brand)]" />
          <span>{{ t('dash.ledger.exportCsv') }}</span>
        </button>
      </div>
    </div>

    <DataGate>
      <details v-if="review" class="card mb-4 p-4 overflow-x-auto">
        <summary class="cursor-pointer">{{ t('dash.ledger.reviewTitle') }}</summary>
        <div class="flex items-center flex-wrap gap-2 my-3">
          <select v-model="period" class="field" :aria-label="t('dash.ledger.reviewTitle')">
            <option v-for="key in reviewKeys" :key="key" :value="key">{{ t(`dash.ledger.periods.${key}`) }}</option>
          </select>
          <span class="mono">{{ review.start }} UTC</span>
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
      <!-- 透明策略纪元披露条：不删除、不隐藏旧版历史，并列说明起算时间与旧版归档摘要 -->
      <div
        v-if="eraResetTime && ((priorEra && priorEra.closed_count > 0) || allTimeScope)"
        class="mb-5 flex flex-col sm:flex-row sm:items-center justify-between gap-2 rounded-md border border-[var(--line-1)] bg-[var(--surface-2)] px-3.5 py-2.5 text-2xs font-mono text-[var(--ink-2)]"
      >
        <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span v-if="!allTimeScope">
            {{ t('dash.ledger.eraCycleNotice', undefined, { since: fmtDateTime(eraResetTime, activeTz) }) }}
          </span>
          <span v-else>
            {{ t('dash.ledger.eraAllNotice', undefined, { n: allTimeSummary?.closed_count ?? filtered.length, since: fmtDateTime(eraResetTime, activeTz) }) }}
          </span>
          <span
            v-if="!allTimeScope && priorEra && priorEra.closed_count > 0"
            class="font-semibold"
            :class="priorEra.net_pnl >= 0 ? 'up' : 'down'"
          >
            {{ t('dash.ledger.eraPriorArchive', undefined, { n: priorEra.closed_count, pnl: fmtSigned(priorEra.net_pnl) }) }}
          </span>
        </div>
        <button
          type="button"
          class="btn btn-quiet btn-sm shrink-0 text-3xs font-mono cursor-pointer"
          :disabled="loadingFull"
          @click="toggleScope"
        >
          {{ allTimeScope ? t('dash.ledger.eraViewCycleAction') : t('dash.ledger.eraViewAllAction') }}
        </button>
      </div>

      <!-- 开放式无边框 6 指标 HUD（保持 BaseStat delta-tone 契约） -->
      <div class="mb-6 grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-x-8 gap-y-4">
        <BaseStat :bare="true" :label="t('dash.ledger.summary.total')" :value="fmtNum(filtered.length, 0)" />
        <BaseStat
          :bare="true"
          :label="t('dash.ledger.summary.winRate')"
          :value="winRate != null ? fmtNum(winRate, 1) + '%' : '--'"
          :delta="`${wins} / ${filtered.length}`"
          delta-tone="muted"
        />
        <BaseStat :bare="true" :label="t('dash.ledger.summary.net')" :value="fmtSigned(netSum)" />
        <BaseStat :bare="true" :label="t('dash.ledger.summary.fees')" :value="feeSum ? `-${fmtNum(feeSum, 2)}` : fmtNum(0, 2)" />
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
          :value="scopeProfitFactor != null ? fmtNum(scopeProfitFactor, 2) : '--'"
          :delta="t('dash.ledger.summary.pfSource', undefined, { n: filtered.length })"
          delta-tone="muted"
          :hint="t('dash.ledger.summary.tipPf')"
        />
      </div>

      <!-- 数理快照异常或截断提示 -->
      <div
        v-if="truncation || snapshotAudit.unobservable > 0"
        class="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 text-3xs font-mono"
      >
        <span
          v-if="truncation"
          class="rounded-xs px-2 py-0.5 font-medium"
          style="color: var(--warn, var(--ink-2)); background-color: var(--surface-2)"
          :title="t('dash.ledger.truncatedHint', undefined, { kept: truncation.kept })"
        >
          {{ t('dash.ledger.truncated', undefined, { kept: truncation.kept, total: truncation.total }) }}
        </span>
        <span
          v-if="snapshotAudit.unobservable"
          class="rounded-xs px-2 py-0.5 font-medium"
          style="color: var(--ink-2); background-color: var(--surface-2)"
        >
          {{ t('dash.ledger.observability.unobservable', undefined, { n: snapshotAudit.unobservable, total: snapshotAudit.total }) }}
        </span>
      </div>

      <!-- 色调分层台账卡片 -->
      <div class="dsh-card overflow-hidden">
        <!-- 筛选栏 -->
        <header class="dsh-card-header flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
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
                { value: 'loss', label: t('dash.ledger.filters.results.loss') },
              ]"
            />
          </div>

          <div class="flex flex-wrap items-center gap-2 ms-auto">
            <select
              v-model="fMode"
              :aria-label="t('dash.ledger.filters.mode')" 
              class="h-8 rounded border border-[var(--line-1)] px-2.5 text-3xs transition-colors focus:outline-none focus:border-[var(--ds-color-border-input-focus)] focus:ring-1 focus:ring-[var(--ds-color-border-input-focus)]"
              style="background-color: var(--surface-2); color: var(--ink-1)"
              @change="page = 1"
            >
              <option v-for="mo in modeOptions" :key="mo.value" :value="mo.value">{{ mo.label }}</option>
            </select>

            <select
              v-model="fInst"
              :aria-label="t('dash.ledger.filters.symbol')" 
              class="h-8 rounded border border-[var(--line-1)] px-2.5 text-3xs transition-colors focus:outline-none focus:border-[var(--ds-color-border-input-focus)] focus:ring-1 focus:ring-[var(--ds-color-border-input-focus)]"
              style="background-color: var(--surface-2); color: var(--ink-1)"
              @change="page = 1"
            >
              <option v-for="o in instOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </div>
        </header>

        <!-- 数据为空 -->
        <BaseEmpty v-if="!filtered.length" :text="t('dash.ledger.empty')" />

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
                  v-for="x in rows"
                  :key="x.id"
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
            <BasePager v-model:page="page" :page-count="pageCount" :total="filtered.length" />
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
    </DataGate>
  </div>
</template>
