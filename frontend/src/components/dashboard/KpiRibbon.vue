<script setup lang="ts">
/**
 * KpiRibbon.vue · AstraQuant 核心指标仪表盘
 * 纯净低饱和黑白/深灰主题，分层卡片结构，呈现 OKX 账户总权益、走势、浮亏与防线
 */
import { computed, ref } from 'vue';
import { ChevronDown } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { fmtNum, fmtSigned, fmtPct } from '../../utils/format';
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
    <div class="min-w-0">
      <BaseStat
        :hero="true"
        :bare="true"
        :label="t('dash.matrix.kpi.equity')"
        :value="totalEquity"
        :hint="totalEquityNum === null ? t('dash.matrix.kpi.equityEmpty') : t('dash.matrix.kpi.equityTip')"
      />
    </div>

    <div class="earnings">
      <BaseStat
        :bare="true"
        :label="t('dash.matrix.kpi.todayPnl')"
        :value="hasTodayNet ? fmtSigned(todayNet) : '—'"
        :delta="todayTrades ? `${todayTrades} ${t('common.unitCount')} · ${todayWinRate}%` : undefined"
        :delta-tone="todayWinRate === null ? 'muted' : todayWinRate >= 50 ? 'up' : 'down'"
        :hint="t('dash.matrix.kpi.todayTipTz', undefined, { tz: serverBusinessTz })"
      />

      <BaseStat
        :bare="true"
        :label="t('dash.matrix.kpi.floatPnl')"
        :value="hasFloatPnl ? fmtSigned(floatPnl) : '—'"
        :delta="hasFloatPnl && posMargin > 0 ? fmtPct(floatRoi) : undefined"
        :delta-tone="floatPnl >= 0 ? 'up' : 'down'"
        :hint="t('dash.matrix.kpi.floatTip')"
      />
    </div>
    <button type="button" class="risk-toggle" :class="ocoCoverage.missing ? 'text-[var(--warn)]' : 'text-[var(--ink-2)]'"
      aria-controls="portfolio-details" :aria-expanded="expanded" @click="expanded = !expanded">
      <span>{{ t('nav.workspace.exposure') }}</span>
      <span v-if="ocoCoverage.missing" class="badge badge-warn">
        {{ t('dash.matrix.kpi.missN', undefined, { n: ocoCoverage.missing }) }}
      </span>
      <ChevronDown class="transition-transform" :size="15" :class="{ 'rotate-180': expanded }" aria-hidden="true" />
    </button>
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
  grid-template-columns: minmax(0, 1fr) auto;
  gap: var(--ds-space-3);
  align-items: center;
  padding-block: var(--ds-space-2) var(--ds-space-4);
}
.earnings {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--ds-space-4);
}
.risk-toggle {
  grid-area: 1 / 2;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: end;
  gap: var(--ds-space-1);
  padding: var(--ds-space-2) 0;
  cursor: pointer;
}
.risk-toggle:hover { color: var(--ink-strong); }
#portfolio-details { grid-column: 1 / -1; }
.risk-grid {
  padding: var(--ds-space-4);
  border-radius: var(--r-card);
  background: var(--surface-1);
}
.portfolio-strip :deep(.stat-label) { justify-content: flex-start; }
.portfolio-strip :deep(.group) { justify-content: flex-start; }
.portfolio-strip :deep(.stat-reading) { align-items: start; flex-direction: column; gap: 4px; }
.portfolio-strip :deep(.num) { white-space: normal; overflow-wrap: anywhere; }
.portfolio-strip > div:first-child :deep(.num) { font-size: clamp(24px, 2.4vw, 36px); }
@media (min-width: 900px) {
  .portfolio-strip {
    grid-template-columns: minmax(240px, 1fr) minmax(0, 1.6fr) auto;
    column-gap: var(--ds-space-5);
    align-items: start;
  }
  .earnings { grid-column: 2; min-height: 80px; }
  .risk-toggle { grid-area: 1 / 3; align-self: center; }
}
@media (max-width: 480px) {
  .risk-toggle { max-width: 100px; font-size: var(--text-3xs); }
}
</style>
