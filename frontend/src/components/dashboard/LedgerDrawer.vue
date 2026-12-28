<script setup lang="ts">
/**
 * LedgerDrawer.vue · AstraQuant 单笔订单全生命周期穿透抽屉
 * 穿透展示：开平仓生命周期轨迹、费用精细构成、多维度盈亏归因、AI 委员会席位采纳溯源
 */
import { computed, ref, watch } from 'vue';
import { RouterLink } from 'vue-router';
import { fmtDateTime, fmtNum, fmtSigned, fmtPct, fmtPrice, fmtUsdt, dirClass, cleanReason, parseTime } from '../../utils/format';
import { formatLedgerDuration, normalizeSideCode, resolveExitReasonKey, resolveStrategyKey } from '../../utils/ledgerFormat';
import { pairLabel } from '../../utils/instId';
import { useApi } from '../../composables/useApi';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { useAuthStore } from '../../stores/auth';
import {
  Coins,
  Landmark,
  Activity,
} from 'lucide-vue-next';
import BaseDrawer from '../base/BaseDrawer.vue';
import DirTag from '../base/DirTag.vue';
import CryptoLogo from './CryptoLogo.vue';

const props = defineProps<{ trade: any | null }>();
const emit = defineEmits<{ (e: 'close'): void }>();
const { t } = useI18n();
const { activeTz } = useTimezone();
const { api } = useApi();
const auth = useAuthStore();

const traceDetail = ref<Record<string, any> | null>(null);
watch(
  [() => props.trade?.position_uid, () => auth.token],
  async ([rawUid, token], _, onCleanup) => {
    traceDetail.value = null;
    const uid = String(rawUid || '').trim();
    if (!uid || !token) return;
    let current = true;
    onCleanup(() => { current = false; });
    try {
      const detail = await api(`/api/v1/admin/strategy-workbench/trace/positions/${encodeURIComponent(uid)}`);
      if (current) traceDetail.value = detail;
    } catch {
      // Older ledger entries may have only the attribution fields on the trade itself.
    }
  },
  { immediate: true },
);

const x = computed(() => props.trade || {});
const holding = computed(() => x.value.status === 'holding');

const tracePos = computed<Record<string, any>>(() => traceDetail.value?.position || {});
const traceItem = computed<Record<string, any>>(() => traceDetail.value?.open_item || {});
const attrData = computed(() => {
  const versionId = tracePos.value.strategy_version_id || x.value.strategy_version || x.value.strategy_version_id || '';
  const strategyMode = tracePos.value.strategy_mode || x.value.strategy_mode || '';
  const exitPolicy = tracePos.value.exit_policy || x.value.strategy_exit_policy || x.value.exit_policy || '';
  const setupType = tracePos.value.entry_setup_type || traceItem.value.setup_type || x.value.playbook || '';
  const thesisObj = tracePos.value.thesis_card || traceItem.value.thesis_card || x.value.thesis_card;
  const thesisText = typeof thesisObj === 'string'
    ? thesisObj
    : (thesisObj?.summary || thesisObj?.thesis || thesisObj?.entry || '');
  const mfeR = tracePos.value.mfe_r ?? x.value.mfe_r;
  const maeR = tracePos.value.mae_r ?? x.value.mae_r;
  const giveBackR = tracePos.value.give_back_r ?? x.value.give_back_r;
  const exitEfficiency = tracePos.value.exit_efficiency_pct ?? x.value.exit_efficiency_pct;
  const entrySlip = tracePos.value.entry_slippage_bps ?? x.value.entry_slippage_bps;
  const exitSlip = tracePos.value.exit_slippage_bps ?? x.value.exit_slippage_bps;
  const rejectReason = traceItem.value.reject_reason || x.value.gate_reason || x.value.reject_reason || '';
  const cycleId = tracePos.value.open_cycle_id || x.value.open_cycle_id || x.value.cycle_id || '';
  return {
    versionId,
    strategyMode,
    exitPolicy,
    setupType,
    thesisText,
    guard: x.value.profit_guard,
    mfeR,
    maeR,
    giveBackR,
    exitEfficiency,
    entrySlip,
    exitSlip,
    rejectReason,
    cycleId,
    hasAny: Boolean(
      versionId || strategyMode || exitPolicy || setupType || thesisText
      || x.value.profit_guard || mfeR != null || maeR != null || giveBackR != null || exitEfficiency != null
      || entrySlip != null || exitSlip != null || rejectReason || cycleId,
    ),
  };
});

const askAgentTo = computed(() => {
  const uid = String(x.value.position_uid || tracePos.value.position_uid || '').trim();
  if (uid) {
    return { path: '/admin/agent', query: { position_uid: uid } };
  }
  return {
    path: '/admin/agent',
    query: {
      label: t('dash.ledger.attribution.askAgentLabel', undefined, { sym: pairLabel(x.value.inst || ''), dir: formatSideLabel(x.value) }),
      prompt: t('dash.ledger.attribution.askAgentPrompt', undefined, {
        sym: String(x.value.inst || ''),
        dir: formatSideLabel(x.value),
        reason: formatExitReason(x.value),
        pnl: fmtSigned(x.value.net_pnl),
      }),
    },
  };
});

/** 投委会席位名查表（与雷达抽屉共用 dash.radar.seat.*，未登记 id 原样回显） */
const SEAT_TEXT_KEY: Record<string, string> = {
  trader_trend: 'dash.radar.seat.traderTrend',
  trader_momentum: 'dash.radar.seat.traderMomentum',
  trader_quant: 'dash.radar.seat.traderQuant',
  cio: 'dash.radar.seat.cio',
  REJECT_ALL: 'dash.radar.seat.rejectAll',
};
function seatLabel(id: unknown): string {
  const raw = String(id ?? '');
  const key = SEAT_TEXT_KEY[raw];
  return key ? t(key, raw) : raw;
}

const councilNote = computed(() => {
  const cc = x.value.council;
  if (!cc || !holding.value) return '';
  if (!cc.ran) return t('dash.ledger.council.degraded');
  const seat = seatLabel(cc.adopted_role);
  return seat ? t('dash.ledger.council.adopted', undefined, { seat }) : t('dash.ledger.council.ran');
});

function feeAbs(v: unknown): string {
  if (v === null || v === undefined || v === '') return '--';
  const n = Number(v);
  return Number.isNaN(n) ? '--' : fmtNum(Math.abs(n), 4);
}

function feeSigned(v: unknown): string {
  const a = feeAbs(v);
  if (a === '--') return '--';
  // 0 值不加负号，避免渲染为 -0.0000
  return Number(a.replace(/,/g, '')) === 0 ? a : `-${a}`;
}

/* —— 数理快照可观测性（证据纪律）——
 * 与台账表格同源：后端逐单判定的 snapshot_observability。
 * PRICE_ONLY / NONE = 数理快照不可观测 —— 抽屉必须把「本笔未记录哪些量」和
 * 「禁止倒推编造」讲清楚，而不是留白（留白会被误读成「没有异常」）。 */
const obsTag = computed<string>(() => {
  const v = String(x.value?.snapshot_observability || 'NONE').toUpperCase();
  return ['DYNAMICS_OBSERVED', 'PARTIAL', 'PRICE_ONLY', 'NONE'].includes(v) ? v : 'NONE';
});
const obsUnobservable = computed(() => obsTag.value === 'NONE' || obsTag.value === 'PRICE_ONLY');

const isScaleOut = computed(() => {
  const row = x.value;
  if (row?.is_scale_out_leg === true) return true;
  if (row?.is_scale_out_leg === false) return false;
  return (holding.value && Number(row?.scale_out_phase || 0) >= 1)
    || String(row?.action_type || '').includes('分批')
    || String(row?.side || '').includes('分批')
    || String(row?.exit_reason || '').includes('分批');
});
const obsLabel = computed(() => {
  if (obsTag.value === 'DYNAMICS_OBSERVED') return t('dash.ledger.observability.observed');
  if (obsTag.value === 'PARTIAL') return t('dash.ledger.observability.partial');
  if (obsTag.value === 'PRICE_ONLY') return t('dash.ledger.observability.priceOnly');
  return t('dash.ledger.observability.none');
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

function formatStrategy(row: any): string {
  if (!row) return '--';
  const resolved = resolveStrategyKey(row);
  return resolved.key ? t(resolved.key) : (resolved.raw || 'Momentum');
}

function formatSideLabel(row: any): string {
  const code = normalizeSideCode(row);
  if (code === 'long') return t('common.dir.long');
  if (code === 'short') return t('common.dir.short');
  return String(row?.side || '');
}

const snap = computed<Record<string, any> | null>(() => {
  const s = x.value?.entry_snapshot || x.value?.signal_snapshot || x.value?.snapshot;
  return s && typeof s === 'object' ? s : null;
});

const cells = computed(() => [
  { label: t('dash.ledger.col.entry'), value: fmtPrice(x.value.open_px), cls: 'text-[var(--ink-strong)]' },
  { label: t('dash.ledger.col.exit'), value: holding.value ? t('status.running') : fmtPrice(x.value.close_px), cls: holding.value ? 'text-[var(--ink-3)]' : 'text-[var(--ink-strong)]' },
  { label: t('dash.matrix.positions.col.margin'), value: fmtNum(x.value.margin, 2) + ' U', cls: 'text-[var(--ink-strong)]' },
  {
    // 统一展示名义价值（保证金 × 杠杆），保证跨币种量纲可比
    label: t('dash.ledger.col.qty'),
    value: (() => {
      const m = Number(x.value.margin);
      const lv = Number(String(x.value.lever ?? '').replace('x', ''));
      if (!Number.isFinite(m) || m <= 0) return '--';
      if (!Number.isFinite(lv) || lv <= 0) return '--';
      return fmtNum(m * lv, 2) + ' U';
    })(),
    cls: 'text-[var(--ink-strong)]',
  },
  { label: t('dash.ledger.lifecycle.grossPnl'), value: fmtSigned(x.value.gross_pnl), cls: dirClass(x.value.gross_pnl) },
  { label: t('dash.ledger.lifecycle.netPnl'), value: fmtSigned(x.value.net_pnl), cls: dirClass(x.value.net_pnl) },
  { label: t('dash.ledger.col.roi'), value: fmtPct(x.value.roi_pct), cls: dirClass(x.value.roi_pct) },
  { label: t('dash.ledger.col.fees'), value: feeSigned(x.value.fee), cls: feeSigned(x.value.fee) === '--' ? 'text-[var(--ink-3)]' : 'text-[var(--down)]' },
]);
</script>

<template>
  <BaseDrawer
    :open="!!trade"
    width="580px"
    :title="t('dash.ledger.lifecycle.title', undefined, { sym: pairLabel(x.inst || ''), dir: formatSideLabel(x) })"
    :subtitle="`${formatStrategy(x)}${x.lever ? ' · ' + x.lever : ''}${councilNote ? ' · ' + councilNote : ''}`"
    @close="emit('close')"
  >
    <div class="divide-y divide-[var(--line-1)]">
      <!-- 订单状态与生命周期总览 -->
      <div class="pb-4">
        <div class="flex items-center justify-between gap-2 pb-2.5">
          <div class="flex items-center gap-2">
            <CryptoLogo :symbol="x.inst" :size="20" />
            <span class="text-sm font-bold font-mono text-[var(--ink-strong)]">{{ x.inst }}</span>
            <DirTag :dir="x.side_code || x.side" />
            <span
              v-if="x.lever"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-semibold"
              style="background-color: var(--surface-3); color: var(--ink-2)"
            >
              {{ x.lever }}
            </span>
          </div>
          <div class="flex items-center gap-1.5">
            <span
              v-if="isScaleOut"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-semibold text-[var(--accent)] bg-[var(--accent-bg)]"
            >
              {{ t('dash.ledger.scaleOutBadge') }}
            </span>
            <span
              class="rounded-xs px-1.5 py-0.5 text-3xs font-semibold uppercase"
              :class="holding ? 'text-[var(--warn)] bg-[var(--warn-bg)]' : 'text-[var(--ink-2)] bg-[var(--surface-3)]'"
            >
              {{ holding ? t('status.running') : t('dash.ledger.status.closed') }}
            </span>
          </div>
        </div>

        <!-- 生命周期时间线 -->
        <div class="mt-2 grid grid-cols-2 gap-3 text-xs">
          <div>
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.lifecycle.open') }}</span>
            <span class="num font-mono font-medium text-[var(--ink-1)] mt-0.5 block">{{ fmtDateTime(x.open_time, activeTz) }}</span>
          </div>
          <div>
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.lifecycle.close') }}</span>
            <span class="num font-mono font-medium text-[var(--ink-1)] mt-0.5 block">{{ holding ? '--' : fmtDateTime(x.close_time, activeTz) }}</span>
          </div>
          <div>
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.col.hold') }}</span>
            <span class="num font-mono font-medium text-[var(--ink-1)] mt-0.5 block">{{ formatDuration(x) }}</span>
          </div>
          <div>
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.col.exitReason') }}</span>
            <span class="text-[var(--ink-1)] mt-0.5 block leading-snug font-medium">{{ formatExitReason(x) }}</span>
          </div>
        </div>
      </div>

      <!-- 数理快照可观测性（证据纪律：明确标注「不可观测」，严禁倒推编造） -->
      <div class="py-4 space-y-2.5">
        <div class="flex items-center justify-between gap-2">
          <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] flex items-center gap-1.5">
            <Activity class="h-3 w-3 text-[var(--accent)]" />
            {{ t('dash.ledger.observability.title') }}
          </h4>
          <span
            class="rounded-xs px-1.5 py-0.5 text-3xs font-semibold"
            :class="obsUnobservable
              ? 'text-[var(--ink-2)] bg-[var(--surface-3)]'
              : 'text-[var(--up)] bg-[var(--up-bg)]'"
          >
            {{ obsLabel }}
          </span>
        </div>

        <template v-if="obsUnobservable">
          <p class="text-3xs leading-body text-[var(--ink-2)]">
            {{ t('dash.ledger.observability.missingFields') }}
          </p>
        </template>

        <template v-else-if="snap">
          <p class="text-3xs text-[var(--ink-3)] leading-body">
            {{ t('dash.ledger.observability.observedDesc') }}
          </p>

          <!-- 因子状态徽章带（7 梯队因子状态枚举） -->
          <div
            v-if="snap.macd_momentum_state || snap.rsi_zone || snap.oi_price_quadrant || snap.funding_crowding"
            class="flex flex-wrap items-center gap-1.5 pt-0.5"
          >
            <span
              v-if="snap.macd_momentum_state"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium text-[var(--up)] bg-[var(--up-bg)]"
            >
              MACD: {{ snap.macd_momentum_state }}
            </span>
            <span
              v-if="snap.rsi_zone"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium text-[var(--accent)] bg-[var(--surface-3)]"
            >
              RSI: {{ snap.rsi_zone }}
            </span>
            <span
              v-if="snap.macd_divergence && snap.macd_divergence !== 'NONE'"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--ink-2)] bg-[var(--surface-3)]"
            >
              {{ t('dash.ledger.observability.macdDivergence') }}: {{ snap.macd_divergence }}
            </span>
            <span
              v-if="snap.oi_price_quadrant"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--ink-2)] bg-[var(--surface-3)]"
            >
              {{ t('dash.ledger.observability.oiQuadrant') }}: {{ snap.oi_price_quadrant }}
            </span>
            <span
              v-if="snap.funding_crowding"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--ink-2)] bg-[var(--surface-3)]"
            >
              {{ t('dash.ledger.observability.fundingCrowding') }}: {{ snap.funding_crowding }}
            </span>
            <span
              v-if="snap.value_area_position"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--ink-2)] bg-[var(--surface-3)]"
            >
              {{ snap.value_area_position }}
            </span>
          </div>

          <!-- 7 梯队因子网格 -->
          <div class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-2.5 pt-1">
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.macdHist') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.macd_hist)">
                {{ snap.macd_hist != null ? fmtNum(snap.macd_hist, 4) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.macdAccel') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.macd_accel)">
                {{ snap.macd_accel != null ? fmtNum(snap.macd_accel, 4) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.rsi1h') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.rsi_1h != null ? fmtNum(snap.rsi_1h, 1) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.cvd1h') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.cvd_1h_usd)">
                {{ snap.cvd_1h_usd != null ? fmtUsdt(snap.cvd_1h_usd, 0) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.takerRatio') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.taker_buy_sell_ratio != null ? fmtNum(snap.taker_buy_sell_ratio, 3) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.obi') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.obi_pct)">
                {{ snap.obi_pct != null ? fmtNum(snap.obi_pct, 1) + '%' : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.vwapBias') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.vwap_bias_pct)">
                {{ snap.vwap_bias_pct != null ? fmtNum(snap.vwap_bias_pct, 2) + '%' : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.vpvrPoc') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.vpvr_poc != null ? fmtPrice(snap.vpvr_poc) : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.fundingRate') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.funding_rate_pct != null ? fmtNum(snap.funding_rate_pct, 4) + '%' : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.oiChange') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block" :class="dirClass(snap.oi_chg_1h_pct)">
                {{ snap.oi_chg_1h_pct != null ? fmtNum(snap.oi_chg_1h_pct, 3) + '%' : '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.eliteDivergence') }}</span>
              <span class="num font-mono font-bold text-2xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.elite_divergence || '--' }}
              </span>
            </div>
            <div class="py-1">
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.observability.basisAnnualized') }}</span>
              <span class="num font-mono font-bold text-xs mt-0.5 block text-[var(--ink-strong)]">
                {{ snap.basis_annualized_pct != null ? fmtNum(snap.basis_annualized_pct, 3) + '%' : '--' }}
              </span>
            </div>
          </div>
        </template>
      </div>

      <!-- 8 核心财务指标矩阵 -->
      <div class="py-4">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] mb-2">
          {{ t('dash.ledger.lifecycle.metricsTitle') }}
        </h4>
        <div class="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-4">
          <div
            v-for="c in cells"
            :key="c.label"
            class="py-1"
          >
            <p class="text-3xs text-[var(--ink-3)] truncate">{{ c.label }}</p>
            <p class="num font-mono mt-0.5 text-xs font-bold" :class="c.cls">{{ c.value }}</p>
          </div>
        </div>
      </div>

      <!-- 费用构成明细 -->
      <div class="py-4">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] mb-2 flex items-center gap-1.5">
          <Coins class="h-3 w-3 text-[var(--accent)]" />
          {{ t('dash.ledger.lifecycle.feesBreak') }}
        </h4>
        <dl class="space-y-1.5 text-xs">
          <div v-if="x.open_fee !== null && x.open_fee !== undefined" class="flex justify-between items-center">
            <dt class="text-[var(--ink-3)]">{{ t('dash.ledger.lifecycle.makerFee') }} (Open)</dt>
            <dd class="num font-mono" :class="feeAbs(x.open_fee) === '--' ? 'text-[var(--ink-3)]' : 'text-[var(--down)]'">
              {{ feeAbs(x.open_fee) }}
            </dd>
          </div>
          <div v-if="x.close_fee !== null && x.close_fee !== undefined" class="flex justify-between items-center">
            <dt class="text-[var(--ink-3)]">{{ t('dash.ledger.lifecycle.takerFee') }} (Close)</dt>
            <dd class="num font-mono" :class="feeAbs(x.close_fee) === '--' ? 'text-[var(--ink-3)]' : 'text-[var(--down)]'">
              {{ feeAbs(x.close_fee) }}
            </dd>
          </div>
          <div v-if="x.funding_fee !== undefined" class="flex justify-between items-center">
            <dt class="text-[var(--ink-3)]">{{ t('dash.ledger.fundingTag') }} (Funding Fee)</dt>
            <dd
              class="num font-mono"
              :class="Math.abs(Number(x.funding_fee || 0)) < 0.00005 ? 'text-[var(--ink-3)]' : (Number(x.funding_fee || 0) >= 0 ? 'text-[var(--up)]' : 'text-[var(--down)]')"
            >
              {{ Math.abs(Number(x.funding_fee || 0)) < 0.00005 ? '0.0000' : `${Number(x.funding_fee || 0) > 0 ? '+' : ''}${fmtNum(x.funding_fee, 4)}` }}
            </dd>
          </div>
          <div class="flex justify-between items-center border-t pt-2" style="border-color: var(--line-1)">
            <dt class="font-bold text-[var(--ink-1)]">{{ t('dash.ledger.lifecycle.totalFees') }}</dt>
            <dd class="num font-mono font-bold" :class="feeAbs(x.fee) === '--' ? 'text-[var(--ink-3)]' : 'text-[var(--down)]'">
              {{ feeAbs(x.fee) }}
            </dd>
          </div>
        </dl>
      </div>

      <!-- 投委会溯源与策略信息 -->
      <div v-if="x.council || x.strategy" class="pt-4">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] mb-2 flex items-center gap-1.5">
          <Landmark class="h-3 w-3 text-[var(--accent)]" />
          {{ t('dash.ledger.councilSource') }}
        </h4>
        <div class="space-y-2 text-xs">
          <div class="flex items-center justify-between">
            <span class="text-[var(--ink-3)]">{{ t('dash.ledger.execStrategy') }}</span>
            <span class="font-mono font-semibold text-[var(--ink-1)]">{{ formatStrategy(x) }}</span>
          </div>
          <div v-if="x.council?.adopted_role" class="flex items-center justify-between">
            <span class="text-[var(--ink-3)]">{{ t('dash.ledger.adoptedSeat') }}</span>
            <span class="font-mono font-semibold text-[var(--up)]">
              {{ seatLabel(x.council.adopted_role) }}
            </span>
          </div>
          <div v-if="councilNote" class="border-l-2 border-[var(--line-2)] pl-3 text-3xs text-[var(--ink-2)]">
            {{ councilNote }}
          </div>
        </div>
      </div>

      <!-- 全链路策略与执行归因 -->
      <div v-if="attrData.hasAny" class="pt-4 space-y-2.5">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)]">
          {{ t('dash.ledger.attribution.title') }}
        </h4>
        <div class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-2.5 text-xs">
          <div v-if="attrData.versionId">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.strategyVersion') }}</span>
            <span class="font-mono font-semibold text-[var(--ink-strong)]">{{ String(attrData.versionId).slice(0, 12) }}</span>
          </div>
          <div v-if="attrData.strategyMode">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.strategyMode') }}</span>
            <span class="font-mono text-[var(--ink-1)]">{{ attrData.strategyMode }}</span>
          </div>
          <div v-if="attrData.exitPolicy">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.exitPolicy') }}</span>
            <span class="font-mono text-[var(--ink-1)]">{{ attrData.exitPolicy }}</span>
          </div>
          <div v-if="attrData.setupType">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.setupType') }}</span>
            <span class="font-mono text-[var(--ink-1)]">{{ attrData.setupType }}</span>
          </div>
          <div v-if="attrData.mfeR != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.mfeR') }}</span>
            <span class="font-mono num text-[var(--up)]">{{ fmtNum(attrData.mfeR, 2) }}R</span>
          </div>
          <div v-if="attrData.maeR != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.maeR') }}</span>
            <span class="font-mono num text-[var(--down)]">{{ fmtNum(attrData.maeR, 2) }}R</span>
          </div>
          <template v-if="attrData.guard?.peak_s">
            <div>
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.markPeak') }}</span>
              <span class="font-mono num">{{ fmtNum(attrData.guard.peak_r, 2) }}R · {{ fmtDateTime(attrData.guard.peak_s * 1000, activeTz) }}</span>
            </div>
            <div>
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.peakIdle') }}</span>
              <span class="font-mono num">{{ formatLedgerDuration({ duration_seconds: attrData.guard.idle_s }, t) }}</span>
            </div>
            <div>
              <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.peakToExit') }}</span>
              <span class="font-mono num">{{ formatLedgerDuration({ duration_seconds: x.peak_to_exit_s }, t) }}</span>
            </div>
          </template>
          <div v-if="attrData.giveBackR != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.giveBackR') }}</span>
            <span class="font-mono num text-[var(--ink-1)]">{{ fmtNum(attrData.giveBackR, 2) }}R</span>
          </div>
          <div v-if="attrData.exitEfficiency != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.exitEfficiency') }}</span>
            <span class="font-mono num text-[var(--ink-strong)]">{{ fmtNum(attrData.exitEfficiency, 1) }}%</span>
          </div>
          <div v-if="attrData.entrySlip != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.entrySlippage') }}</span>
            <span class="font-mono num text-[var(--ink-1)]">{{ fmtNum(attrData.entrySlip, 2) }} bps</span>
          </div>
          <div v-if="attrData.exitSlip != null">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.exitSlippage') }}</span>
            <span class="font-mono num text-[var(--ink-1)]">{{ fmtNum(attrData.exitSlip, 2) }} bps</span>
          </div>
          <div v-if="attrData.cycleId">
            <span class="text-3xs text-[var(--ink-3)] block">{{ t('dash.ledger.attribution.cycleId') }}</span>
            <RouterLink
              v-if="auth.isAuthenticated"
              :to="{ name: 'admin-logs-decisions', query: { cycle_id: String(attrData.cycleId) } }"
              class="font-mono text-[var(--ink-1)] underline"
              @click="emit('close')"
            >{{ String(attrData.cycleId).slice(0, 14) }}</RouterLink>
            <span v-else class="font-mono text-[var(--ink-1)]">{{ String(attrData.cycleId).slice(0, 14) }}</span>
          </div>
        </div>
        <p v-if="attrData.thesisText" class="text-3xs text-[var(--ink-2)]">
          {{ t('dash.ledger.attribution.thesis') }}: {{ attrData.thesisText }}
        </p>
        <p v-if="attrData.rejectReason" class="text-3xs text-[var(--warn)]">
          {{ t('dash.ledger.attribution.rejectReason') }}: {{ attrData.rejectReason }}
        </p>
      </div>
    </div>

    <template v-if="auth.isAuthenticated && props.trade" #footer>
      <RouterLink :to="askAgentTo" class="btn btn-primary btn-sm" @click="emit('close')">
        {{ t('dash.ledger.attribution.askAgent') }}
      </RouterLink>
    </template>
  </BaseDrawer>
</template>
