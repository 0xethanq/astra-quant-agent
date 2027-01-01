<script setup lang="ts">
/**
 * KpiRibbon.vue · AstraQuant 核心指标仪表盘
 * 账户总权益、盈亏与仓位保护详情
 */
import { computed, ref } from 'vue';
import { Activity, CalendarCheck, ChevronDown, Shield, Wallet } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { dirClass, fmtNum, fmtSigned, fmtPct } from '../../utils/format';
import DataStatus from './DataStatus.vue';
import BaseStat from '../base/BaseStat.vue';

const expanded = ref(false);
const store = useDashboardStore();
const { t } = useI18n();
const { serverBusinessTz } = useTimezone();

const account = computed(() => store.data?.account || ({} as any));
const today = computed(() => (store.data as any)?.today_stats || {});

/* ── 账户总权益：OKX 单所快照 ────────────────────────────────────────────────
 * 系统已收口为 OKX 专用，`/api/all` 的 `account` 段就是 OKX 当前档（模拟盘 /
 * 实盘）的读数，不再有第二家交易所可以混进来。缺值一律按「未知」处理：
 * 显示 `--`，**绝不以 0 冒充未知**。
 * ────────────────────────────────────────────────────────────────────────── */
const totalEquityNum = computed<number | null>(() => {
  const one = Number(account.value.total_eq || 0);
  return one > 0 ? one : null;
});

/** 单位以文本后缀形式给出（读作 "1234.00 U"）—— 绝不用 "$" 前缀冒充币种。 */
const totalEquity = computed(() =>
  totalEquityNum.value === null ? '--' : `${fmtNum(totalEquityNum.value, 2)} U`,
);

const hasTodayNet = computed(() => (today.value.net_realized ?? today.value.total_pnl) != null);
const hasFloatPnl = computed(() => (account.value.pos_upl_total ?? account.value.upl) != null);
const todayNet = computed(() => Number(today.value.net_realized ?? today.value.total_pnl ?? 0));
const todayTrades = computed(() => Number(today.value.win_trades ?? 0) + Number(today.value.loss_trades ?? 0));
const todayWinRate = computed(() => {
  const w = Number(today.value.win_trades ?? 0);
  const n = todayTrades.value;
  return n > 0 ? Math.round((w / n) * 100) : null;
});

const floatPnl = computed(() => Number(account.value.pos_upl_total ?? account.value.upl ?? 0));
const posMargin = computed(() =>
  store.positions.reduce((s, p: any) => s + (Number(p.margin_usdt ?? p.margin ?? 0) || 0), 0),
);
const floatRoi = computed(() =>
  posMargin.value > 0 ? (floatPnl.value / posMargin.value) * 100 : 0,
);

const longCount = computed(() => store.positions.filter((p) => p.side === 'long').length);
const shortCount = computed(() => store.positions.filter((p) => p.side === 'short').length);

const actualMarginUsed = computed(() => {
  if (posMargin.value > 0) return posMargin.value;
  return Number(account.value.total_pos_margin || 0);
});

const marginUsage = computed(() => {
  const eq = totalEquityNum.value;
  if (eq !== null && eq > 0) {
    return Math.round((actualMarginUsed.value / eq) * 1000) / 10;
  }
  return 0;
});

const ocoCoverage = computed(() => {
  const total = store.positions.length;
  if (!total) return { pct: 100, missing: 0 };
  const ok = store.positions.filter((p: any) => p.cloud_oco_verified !== false && p.protectionStatus !== 'unprotected').length;
  return { pct: Math.round((ok / total) * 100), missing: total - ok };
});
</script>

<template>
  <section
    class="portfolio-strip"
    :aria-label="t('dash.matrix.kpi.equity')"
  >
    <div class="equity">
      <BaseStat
        :hero="true"
        :bare="true"
        :label="t('dash.matrix.kpi.equity')"
        :value="totalEquity"
        :hint="totalEquityNum === null ? t('dash.matrix.kpi.equityEmpty') : t('dash.matrix.kpi.equityTip')"
      >
        <template #icon><Wallet :size="16" aria-hidden="true" /></template>
      </BaseStat>
      <img src="../../assets/fay.svg" alt="" class="fay" />
    </div>

    <div class="earnings">
      <div class="metric">
        <CalendarCheck :size="18" aria-hidden="true" />
        <BaseStat
          :bare="true"
          :class="hasTodayNet ? dirClass(todayNet) : ''"
          :label="t('dash.matrix.kpi.todayPnl')"
          :value="hasTodayNet ? fmtSigned(todayNet) : '—'"
          :delta="todayTrades ? `${todayTrades} ${t('common.unitCount')} · ${t('dash.ledger.summary.winRate')} ${todayWinRate}%` : undefined"
          :delta-tone="todayWinRate === null ? 'muted' : todayWinRate >= 50 ? 'up' : 'down'"
          :hint="t('dash.matrix.kpi.todayTipTz', undefined, { tz: serverBusinessTz })"
        />
      </div>
      <div class="metric">
        <Activity :size="18" aria-hidden="true" />
        <BaseStat
          :bare="true"
          :class="hasFloatPnl ? dirClass(floatPnl) : ''"
          :label="t('dash.matrix.kpi.floatPnl')"
          :value="hasFloatPnl ? fmtSigned(floatPnl) : '—'"
          :delta="hasFloatPnl && posMargin > 0 ? `${t('dash.matrix.positions.col.roi')} ${fmtPct(floatRoi)}` : undefined"
          :delta-tone="floatPnl >= 0 ? 'up' : 'down'"
          :hint="t('dash.matrix.kpi.floatTip')"
        />
      </div>
    </div>
    <div class="portfolio-tools">
      <slot />
      <DataStatus class="max-w-full flex-wrap" />
      <button type="button" class="risk-toggle" :class="ocoCoverage.missing ? 'text-[var(--warn)]' : 'text-[var(--ink-2)]'"
        aria-controls="portfolio-details" :aria-expanded="expanded" @click="expanded = !expanded">
        <Shield :size="15" aria-hidden="true" />
        <span>{{ t('nav.workspace.exposure') }}</span>
        <span v-if="ocoCoverage.missing" class="badge badge-warn">
          {{ t('dash.matrix.kpi.missN', undefined, { n: ocoCoverage.missing }) }}
        </span>
        <ChevronDown class="transition-transform" :size="15" :class="{ 'rotate-180': expanded }" aria-hidden="true" />
      </button>
    </div>
    <Transition name="fold">
      <div v-show="expanded" id="portfolio-details" class="grid" :inert="!expanded">
        <div class="min-w-0">
          <div class="risk-grid grid grid-cols-2 sm:grid-cols-3 gap-4">
            <BaseStat
              :bare="true"
              :label="t('dash.matrix.kpi.ls')"
              :value="`${longCount} / ${shortCount}`"
              hint="L / S"
            />

            <BaseStat
              :bare="true"
              :label="t('dash.matrix.kpi.margin')"
              :value="totalEquityNum === null ? '—' : `${fmtNum(marginUsage, 1)}%`"
              :delta="actualMarginUsed > 0 ? `${fmtNum(actualMarginUsed, 2)} U` : '0.00 U'"
              :delta-tone="marginUsage > 70 ? 'down' : marginUsage > 30 ? 'warn' : 'muted'"
              :hint="t('dash.matrix.kpi.marginTip')"
            />

            <BaseStat
              :bare="true"
              :label="t('dash.matrix.kpi.oco')"
              :value="store.positions.length ? `${ocoCoverage.pct}%` : '—'"
              :delta="ocoCoverage.missing ? t('dash.matrix.kpi.missN', undefined, { n: ocoCoverage.missing }) : undefined"
              :delta-tone="ocoCoverage.missing ? 'warn' : 'muted'"
              :hint="t('dash.matrix.kpi.ocoTip')"
            />
          </div>
        </div>
      </div>
    </Transition>
  </section>
</template>

<style scoped>
.portfolio-strip {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--ds-space-3);
}
.equity, .metric {
  position: relative;
  display: flex;
  align-items: center;
  border-radius: var(--r-card);
  box-shadow: var(--ds-shadow-card);
}
.equity {
  --ink-strong: #fff;
  --ink-2: #e1efff;
  --ink-3: #d4e8ff;
  --surface-2: #243d67;
  --line-1: #96b3d8;
  color: var(--ink-3);
  overflow: hidden;
  min-height: 108px;
  padding: var(--ds-space-4) 38% var(--ds-space-4) var(--ds-space-4);
  background: #132647 url('../../assets/polar-sky.svg') center / 100% 100% no-repeat;
}
.equity :deep(.stat-num) {
  font-size: clamp(28px, 2.6vw, 40px);
  letter-spacing: -.04em;
}
.fay {
  position: absolute;
  right: 3%;
  bottom: 0;
  width: 34%;
  max-width: 108px;
  pointer-events: none;
}
.earnings {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: inherit;
}
.metric {
  align-items: flex-start;
  background: var(--ds-panel-image), var(--surface-1);
  border: 1px solid var(--line-1);
  padding: var(--ds-space-2) var(--ds-space-3);
}
.metric > svg {
  display: none;
  color: var(--brand);
  background: var(--brand-bg);
  border-radius: var(--r-ctl);
  padding: var(--ds-space-2);
  box-sizing: content-box;
  flex-shrink: 0;
}
.metric :deep(.up .stat-num) { color: var(--up); }
.metric :deep(.down .stat-num) { color: var(--down); }
.metric :deep(.stat-label > span) { color: var(--ink-2); white-space: normal; }
.portfolio-tools {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
  justify-content: space-between;
}
.risk-toggle {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-4) var(--sp-6);
  border: 1px solid var(--line-1);
  border-radius: var(--r-pill);
  background-color: var(--surface-1);
  cursor: pointer;
  transition: color var(--dur-fast) var(--ease-out), background-color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
}
.risk-toggle:hover {
  color: var(--ink-strong);
  background-color: var(--surface-2);
  border-color: var(--astra-brand-line);
}
#portfolio-details { grid-column: 1 / -1; }
.risk-grid {
  padding: var(--ds-space-4);
  border-radius: var(--r-card);
  border: 1px solid var(--ds-color-border-subtle);
  background: var(--surface-1);
  box-shadow: var(--ds-shadow-card);
}
.portfolio-strip :deep(.stat-label) { justify-content: flex-start; }
.portfolio-strip :deep(.group) { justify-content: flex-start; }
.portfolio-strip :deep(.stat-reading) { align-items: start; flex-direction: column; gap: 4px; }
.portfolio-strip :deep(.num) { white-space: normal; overflow-wrap: anywhere; }
@media (min-width: 900px) {
  .portfolio-strip {
    grid-template-columns: minmax(0, 4fr) minmax(0, 5fr);
    gap: var(--ds-space-4);
  }
  .equity {
    min-height: 136px;
    padding-left: var(--ds-space-5);
  }
  .fay { max-width: 132px; }
  .metric { padding: var(--sp-8); align-items: center; }
  .metric :deep(.stat-reading) { gap: var(--ds-space-2); }
  .metric :deep(.stat-label > span) { font-size: var(--text-xs); }
  .metric :deep(.stat-num) { font-size: var(--text-2xl); }
  .portfolio-tools { gap: var(--ds-space-4); }
}
@media (min-width: 1250px) {
  .metric { justify-content: space-between; gap: var(--ds-space-2); }
  .metric > svg { display: block; order: 1; align-self: flex-start; }
}
</style>
