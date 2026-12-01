<script setup lang="ts">
/**
 * PositionsOrdersPanel.vue · AstraQuant 实盘持仓与挂单面板
 * 侧栏/工位双向联动，低饱和黑白/深灰主题，高密度表格与清晰订单状态（OKX 专用）
 */
import { computed, ref } from 'vue';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { fmtNum, fmtSigned, fmtPct, fmtPrice, arrow } from '../../utils/format';
import { ShieldCheck, ShieldAlert } from 'lucide-vue-next';
import BaseSegmented from '../base/BaseSegmented.vue';
import BaseEmpty from '../base/BaseEmpty.vue';
import DirTag from '../base/DirTag.vue';
import TimeAgo from '../base/TimeAgo.vue';
import CryptoLogo from './CryptoLogo.vue';

const props = defineProps<{ scrollInside?: boolean }>();

const emit = defineEmits<{ (e: 'pick-symbol', instId: string): void }>();

const store = useDashboardStore();
const { t } = useI18n();

const tab = ref<'positions' | 'orders'>('positions');

const positions = computed(() => store.positions);
const orders = computed(() => store.pendingOrders);

function posPnl(p: any): number {
  return Number(p.upl ?? 0);
}
function posRoi(p: any): number {
  return Number(p.roi_pct ?? p.uplRatio ?? 0);
}
function ocoOk(p: any): boolean {
  return p.cloud_oco_verified !== false && p.protectionStatus !== 'unprotected';
}
/** 孤儿腿候选数（可归因：本方标签或台账同向同量已平记录）——**只报告**，撤销是显式运营动作。 */
function orphanCandidates(p: any): number {
  const o = p?.protectionOrphans;
  const sym = String(p?.name || p?.base || '').toUpperCase();
  const list = o && o.readable ? (o.attributed || []) : [];
  return (sym ? list.filter((x: any) => String(x.symbol || '').toUpperCase() === sym) : (o && o.readable ? o.attributed || [] : [])).length;
}
/** 归属不可判定的孤儿腿数（按纪律一律不碰）。 */
function orphanUnattributed(p: any): number {
  const o = p?.protectionOrphans;
  const sym = String(p?.name || p?.base || '').toUpperCase();
  const list = o && o.readable ? (o.unattributed || []) : [];
  return (sym ? list.filter((x: any) => String(x.symbol || '').toUpperCase() === sym) : (o && o.readable ? o.unattributed || [] : [])).length;
}
/** 方向或量与任何持仓都对不上的腿数（方向不符的不计覆盖；量不符的仍计覆盖）。 */
function orphanMismatch(p: any): number {
  const o = p?.protectionOrphans;
  if (!o || !o.readable) return 0;
  const sym = String(p?.name || p?.base || '').toUpperCase();
  const filterList = (arr: any[]) => sym ? arr.filter((x: any) => String(x.symbol || '').toUpperCase() === sym) : arr;
  return filterList(o.sideMismatch || []).length + filterList(o.sizeMismatch || []).length;
}
/** 读到了但认不出的腿数（认不出类型 + 行解析不了）：**不计入覆盖** ⇒ 覆盖可能被低估。 */
function orphanUnclassified(p: any): number {
  const o = p?.protectionOrphans;
  if (!o || !o.readable) return 0;
  return (o.foreignCount || 0) + (o.unparsedCount || 0);
}
/** 读腿失败 ⇒ 不可判定（**不是**没有孤儿腿）。 */
function orphanReadFailed(p: any): boolean {
  return !!p?.protectionOrphans && p.protectionOrphans.readable === false;
}
/** 保护腿触发价类型 → 短标签（`''` = 没有该类腿/后端未给 ⇒ **不显示**，不编）。 */
function slTriggerType(p: any): string {
  const v = String(p?.protectionSlTriggerPxType ?? '').toLowerCase();
  if (v === 'mark') return t('dash.matrix.positions.triggerMark');
  if (v === 'last') return t('dash.matrix.positions.triggerLast');
  if (v === 'index') return t('dash.matrix.positions.triggerIndex');
  // 认不出的原始码一律原样透传（历史台账遗留的旧场所字面量也在内）——本仓不猜其映射
  if (v.startsWith('price_type:')) return v;
  if (v === 'unknown') return t('dash.matrix.positions.triggerUnknown');
  return '';
}
/** 悬停说明：为什么这件事重要（`last` 一根插针就能提前打掉保护）。 */
function slTriggerTypeHint(p: any): string {
  const v = String(p?.protectionSlTriggerPxType ?? '').toLowerCase();
  if (v === 'mark') return t('dash.matrix.positions.triggerMarkHint');
  if (v === 'last') return t('dash.matrix.positions.triggerLastHint');
  if (v === 'index') return t('dash.matrix.positions.triggerIndexHint');
  if (v.startsWith('price_type:')) return t('dash.matrix.positions.triggerRawCodeHint');
  if (v === 'unknown') return t('dash.matrix.positions.triggerUnknownHint');
  return '';
}
function orderDir(o: any): 'long' | 'short' {
  return String(o.posSide || (o.side === 'buy' ? 'long' : 'short')).toLowerCase() as any;
}
function symOf(x: { instId?: string; name?: string }): string {
  return x.name || String(x.instId || '').split('-')[0];
}
function getTp1(p: any): string | null {
  if (p?.scaleOutTp) return String(p.scaleOutTp);
  const desc = String(p?.stageDesc || '');
  const m = desc.match(/TP1:\s*([0-9.]+)/i);
  return m ? m[1] : null;
}

/** 计算持仓当前标记价在 SL→TP 区间内的归一化进度（0% 止损位 → 100% 止盈位）。 */
function priceProgressPct(p: any): { pct: number; entryPct: number | null } | null {
  const sl = Number(p?.exchangeSl ?? p?.displayStop);
  const tp = Number(p?.exchangeTp ?? p?.displayTakeProfit);
  const mark = Number(p?.markPx ?? p?.last);
  if (!Number.isFinite(sl) || !Number.isFinite(tp) || !Number.isFinite(mark) || sl <= 0 || tp <= 0 || mark <= 0) {
    return null;
  }
  const isShort = String(p?.side || '').toLowerCase() === 'short';
  if ((!isShort && tp <= sl) || (isShort && sl <= tp)) return null;
  const span = tp - sl;
  if (span === 0) return null;
  const pct = Math.max(0, Math.min(100, ((mark - sl) / span) * 100));
  const entry = Number(p?.avgPx);
  const entryPct = Number.isFinite(entry) && entry > 0
    ? Math.max(2, Math.min(98, ((entry - sl) / span) * 100))
    : null;
  return { pct, entryPct };
}

/**
 * 挂单规模一律用**保证金**（USDT），后端是唯一权威。
 *
 * 后端按 OKX 合约面值与杠杆算好后放进 `margin_usdt`（见
 * `dashboard_payload/order_view.py`）。前端**绝不**自己维护
 * 面值表：那种表一旦与池子漂移，屏幕上就会出现凭空捏造的保证金数字。
 *
 * 2026-09-28 用户拍板：全系统不再用「张」——各币种的合约面值算法都不一样
 * （BTC 一张 0.01 币、XRP 一张 100 币），原生数量既不能跨币种比，量纲也不统一。
 * 故**取不到就显示 `--`，不再回落原生数量**
 * （回落会让同一个面板上不同币种显示不同量纲，正是本次要根治的混乱）。
 */
function orderMargin(o: any): number {
  const m = Number(o?.margin_usdt);
  return Number.isFinite(m) && m > 0 ? m : 0;
}

function orderMarginText(o: any): string {
  const m = orderMargin(o);
  return m > 0 ? `${fmtNum(m, 2)}U` : '--';
}

function orderTooltipText(o: any): string {
  const m = orderMargin(o);
  if (m <= 0) return '--';
  const n = Number(o?.notional_usdt);
  const parts = [`${t('dash.matrix.orders.col.qty')} ${fmtNum(m, 2)}U`];
  if (Number.isFinite(n) && n > 0) {
    parts.push(`${t('dash.matrix.orders.col.notional')} ${fmtNum(n, 2)}U`);
  }
  return parts.join(' · ');
}
</script>

<template>
  <div
    class="pop-panel dsh-card flex flex-col overflow-hidden"
    :class="props.scrollInside ? 'h-full' : ''"
  >
    <!-- 面板头部：持仓 / 挂单选项卡 -->
    <header class="dsh-card-header flex flex-col sm:flex-row sm:items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <BaseSegmented
          v-model="tab"
          :label="t('dash.matrix.positionsOrders.tabsAria')"
          :options="[
            { value: 'positions', label: `${t('dash.matrix.positions.tab')} ${positions.length}` },
            { value: 'orders', label: `${t('dash.matrix.orders.tab')} ${orders.length}` },
          ]"
        />
        <span v-if="tab === 'positions' && !positions.length" class="text-3xs text-[var(--ink-3)] hidden sm:block">
          {{ t('dash.matrix.positions.aiManaged') }}
        </span>
      </div>

    </header>

    <!-- 持仓列表 -->
    <div v-if="tab === 'positions'" class="flex-1 min-h-0 overflow-x-auto" :class="props.scrollInside ? 'overflow-y-auto' : ''">
      <BaseEmpty v-if="!positions.length" :text="t('dash.matrix.positions.empty')" />
      <div v-else>
        <!-- 窄容器卡片列表 -->
        <div class="pop-narrow space-y-2.5 px-3 pb-4">
          <div
            v-for="p in positions"
            :key="'m-' + p.instId + p.side"
            class="clickable dsh-card-sub px-3.5 py-3 border-l-2 flex flex-col gap-2"
            :class="p.side === 'long' ? 'border-l-[var(--up)]' : 'border-l-[var(--down)]'"
            :title="t('dash.matrix.chart.pickHint')"
            tabindex="0"
            @click="emit('pick-symbol', p.instId)"
            @keydown.enter="emit('pick-symbol', p.instId)"
            @keydown.space.prevent="emit('pick-symbol', p.instId)"
          >
            <!-- 头部：标的名称、Logo、方向、杠杆、交易所与模式、盈亏主视觉 -->
            <div class="flex items-center justify-between gap-2">
              <div class="flex items-center gap-1.5 flex-wrap">
                <CryptoLogo :symbol="symOf(p)" :size="20" />
                <span class="num font-mono font-bold text-sm text-[var(--ink-strong)]">{{ symOf(p) }}</span>
                <DirTag :dir="p.side" />
                <span class="font-mono text-xs font-semibold text-[var(--ink-2)]">{{ p.lever }}x</span>
              </div>
              <div class="text-right shrink-0">
                <span class="text-sm font-bold font-mono tracking-tight block" :class="posPnl(p) >= 0 ? 'text-[var(--up)]' : 'text-[var(--down)]'">
                  {{ arrow(posPnl(p)) }} {{ fmtSigned(posPnl(p)) }}
                </span>
                <span class="text-3xs font-mono font-medium text-[var(--ink-3)]">
                  {{ fmtPct(posRoi(p)) }}
                </span>
              </div>
            </div>

            <!-- 数据栏：保证金、均价 -->
            <div class="flex items-center justify-between text-xs font-mono text-[var(--ink-2)]">
              <div class="flex items-center gap-1.5">
                <span class="text-3xs text-[var(--ink-3)]">{{ t('dash.matrix.positions.col.margin') }}</span>
                <span class="font-medium text-[var(--ink-strong)]">{{ p.margin_usdt ? `${fmtNum(p.margin_usdt, 2)}U` : '--' }}</span>
              </div>
              <div class="flex items-center gap-1.5">
                <span class="text-3xs text-[var(--ink-3)]">{{ t('dash.matrix.positions.col.entry') }}</span>
                <span class="font-medium text-[var(--ink-strong)]">{{ fmtPrice(p.avgPx) }}</span>
              </div>
            </div>

            <!-- 底栏：止损与止盈阶梯、保护状态（防超宽换行） -->
            <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-3xs font-mono text-[var(--ink-2)]">
              <div class="flex items-center gap-1 whitespace-nowrap">
                <span class="text-[var(--down)] font-medium whitespace-nowrap" :title="slTriggerTypeHint(p)">
                  SL {{ fmtPrice(p.exchangeSl ?? p.displayStop) }}
                </span>
              </div>
              <div class="flex items-center gap-2 whitespace-nowrap">
                <span v-if="getTp1(p)" class="text-[var(--up)] font-medium whitespace-nowrap">TP1 {{ fmtPrice(getTp1(p)) }}</span>
                <span class="text-[var(--up)] font-medium whitespace-nowrap">
                  {{ getTp1(p) ? 'TP2' : 'TP' }} {{ fmtPrice(p.exchangeTp ?? p.displayTakeProfit) }}
                </span>
                <span
                  v-if="(p.scaleOutPhase ?? 0) >= 1"
                  class="rounded px-1.5 py-0.5 text-4xs font-mono font-semibold border text-[var(--up)] border-[var(--up-line)] bg-[var(--up-bg)]"
                  :title="t('dash.matrix.positions.scaleOutTitle')"
                >
                  {{ t('dash.matrix.positions.scaleOutPill') }}
                </span>
                <span
                  v-if="ocoOk(p)"
                  class="inline-flex items-center text-[var(--up)] ml-0.5"
                  :title="t('dash.matrix.positions.ocoOk')"
                >
                  <ShieldCheck class="h-3.5 w-3.5" />
                </span>
                <span
                  v-else
                  class="inline-flex items-center text-[var(--warn)] ml-0.5"
                  :title="t('dash.matrix.positions.ocoMissHint')"
                >
                  <ShieldAlert class="h-3.5 w-3.5" />
                </span>
              </div>
            </div>

            <!-- SL -> TP 区间视觉进度条 -->
            <div
              v-if="priceProgressPct(p)"
              class="relative h-1 w-full rounded-full bg-[var(--surface-2)] overflow-hidden"
              aria-hidden="true"
            >
              <div
                class="h-full rounded-full transition-all"
                :class="posPnl(p) >= 0 ? 'bg-[var(--up)]' : 'bg-[var(--down)]'"
                :style="{ width: `${priceProgressPct(p)!.pct}%` }"
              />
              <span
                v-if="priceProgressPct(p)!.entryPct !== null"
                class="absolute top-0 bottom-0 w-0.5 bg-[var(--ink-strong)] opacity-60"
                :style="{ left: `${priceProgressPct(p)!.entryPct}%` }"
              />
            </div>
          </div>
        </div>

        <!-- 宽容器表格（面板 >=660px 时才出；独立外层容器杜绝 .table 优先级冲突） -->
        <div class="pop-wide">
          <table class="table pop-table w-full" :aria-label="t('dash.matrix.positions.title')">
        <thead>
          <tr>
            <th scope="col" class="min-w-[140px]">{{ t('dash.matrix.positions.col.symbol') }}</th>
            <th scope="col" class="col-num min-w-[85px]">{{ t('dash.matrix.positions.col.entry') }} / {{ t('dash.matrix.positions.col.mark') }}</th>
            <th scope="col" class="col-num min-w-[75px]">{{ t('dash.matrix.positions.col.lev') }} / {{ t('dash.matrix.positions.col.margin') }}</th>
            <th scope="col" class="col-num min-w-[85px]">{{ t('dash.matrix.positions.col.pnl') }}</th>
            <th scope="col" class="col-num min-w-[85px]">{{ t('dash.matrix.positions.col.sl') }} / {{ t('dash.matrix.positions.col.tp') }}</th>
            <th scope="col" class="text-center min-w-[50px]">{{ t('dash.matrix.positions.col.oco') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="p in positions"
            :key="p.instId + p.side"
            class="clickable transition-colors hover:bg-[var(--surface-2)]"
            :title="t('dash.matrix.chart.pickHint')"
            tabindex="0"
            @click="emit('pick-symbol', p.instId)"
            @keydown.enter="emit('pick-symbol', p.instId)"
            @keydown.space.prevent="emit('pick-symbol', p.instId)"
          >
            <td>
              <div class="flex items-center gap-1.5 flex-wrap">
                <CryptoLogo :symbol="symOf(p)" :size="16" />
                <span class="num font-mono font-semibold text-xs text-[var(--ink-strong)]">{{ symOf(p) }}</span>
                <DirTag :dir="p.side" />
                <span
                  v-if="(p.scaleOutPhase ?? 0) >= 1"
                  class="rounded px-1.5 py-0.5 text-3xs font-mono font-semibold border text-[var(--up)] border-[var(--up-line)] bg-[var(--up-bg)]"
                  :title="t('dash.matrix.positions.scaleOutTitle')"
                >
                  {{ t('dash.matrix.positions.scaleOutPill') }}
                </span>
              </div>
              <p
                v-if="p.stageDesc"
                class="text-3xs leading-tight mt-0.5 truncate max-w-[170px]"
                :class="(p.scaleOutPhase ?? 0) >= 1 ? 'text-[var(--up)] font-medium' : 'text-[var(--ink-3)]'"
                :title="p.stageDesc"
              >{{ p.stageDesc }}</p>
            </td>
            <td class="col-num font-mono">
              <span class="block text-xs font-medium text-[var(--ink-strong)]">{{ fmtPrice(p.avgPx) }}</span>
              <span class="block text-3xs text-[var(--ink-3)]">{{ fmtPrice(p.markPx ?? p.last) }}</span>
            </td>
            <td class="col-num font-mono">
              <span class="block text-xs font-bold text-[var(--ink-strong)]">{{ p.lever }}x</span>
              <span class="block text-3xs text-[var(--ink-2)] font-medium">{{ p.margin_usdt ? `${fmtNum(p.margin_usdt, 2)}U` : '--' }}</span>
            </td>
            <td class="col-num font-mono" :class="posPnl(p) >= 0 ? 'up' : 'down'">
              <span class="block text-xs font-semibold">{{ arrow(posPnl(p)) }} {{ fmtSigned(posPnl(p)) }}</span>
              <span class="text-3xs block" :class="posPnl(p) >= 0 ? 'text-[var(--up)]' : 'text-[var(--down)]'">{{ fmtPct(posRoi(p)) }}</span>
            </td>
            <td class="col-num font-mono text-3xs">
              <span class="down block">
                SL {{ fmtPrice(p.exchangeSl ?? p.displayStop) }}
                <span
                  v-if="slTriggerType(p)"
                  class="text-3xs text-[var(--ink-2)]"
                  :title="slTriggerTypeHint(p)"
                >· {{ slTriggerType(p) }}</span>
              </span>
              <span v-if="getTp1(p)" class="up block font-medium" :title="p.stageDesc || t('dash.matrix.positions.scaleOutTitle')">
                TP1 {{ fmtPrice(getTp1(p)) }}
              </span>
              <span class="up block" :class="getTp1(p) ? 'text-[var(--ink-2)]' : ''">
                {{ getTp1(p) ? 'TP2' : 'TP' }} {{ fmtPrice(p.exchangeTp ?? p.displayTakeProfit) }}
              </span>
            </td>
            <td class="text-center">
              <span
                v-if="orphanCandidates(p) > 0"
                class="inline-flex items-center gap-1 text-3xs text-[var(--warn,#f59e0b)]"
                :title="t('dash.matrix.positions.orphanHint')"
              >⚠ {{ t('dash.matrix.positions.orphanPill') }} {{ orphanCandidates(p) }}</span>
              <span
                v-else-if="orphanUnattributed(p) > 0 || orphanReadFailed(p)"
                class="inline-flex items-center gap-1 text-3xs text-[var(--ink-2)]"
                :title="orphanReadFailed(p)
                  ? t('dash.matrix.positions.orphanReadFailHint')
                  : t('dash.matrix.positions.orphanUnknownHint')"
              >{{ t('dash.matrix.positions.orphanUnknownPill') }}</span>
              <span
                v-if="orphanUnclassified(p) > 0"
                class="inline-flex items-center gap-1 text-3xs text-[var(--ink-2)]"
                :title="t('dash.matrix.positions.unclassifiedHint')"
              >{{ t('dash.matrix.positions.unclassifiedPill') }} {{ orphanUnclassified(p) }}</span>
              <span
                v-if="orphanMismatch(p) > 0"
                class="inline-flex items-center gap-1 text-3xs text-[var(--ink-2)]"
                :title="t('dash.matrix.positions.mismatchHint')"
              >{{ t('dash.matrix.positions.mismatchPill') }} {{ orphanMismatch(p) }}</span>
              <span
                v-if="ocoOk(p)"
                class="inline-flex items-center gap-1 text-3xs text-[var(--up)]"
                :title="t('dash.matrix.positions.ocoOk')"
              >
                <ShieldCheck class="h-3.5 w-3.5" />
                <span class="hidden sm:inline">{{ t('dash.matrix.positions.ocoOk') }}</span>
              </span>
              <span
                v-else
                class="inline-flex items-center gap-1 text-3xs text-[var(--warn)]"
                :title="t('dash.matrix.positions.ocoMissHint')"
              >
                <ShieldAlert class="h-3.5 w-3.5" />
                <span class="hidden sm:inline">{{ t('dash.matrix.positions.ocoMiss') }}</span>
              </span>
            </td>
          </tr>
        </tbody>
      </table>
        </div>
      </div>
    </div>

    <!-- 挂单列表 -->
    <div v-else class="flex-1 min-h-0 overflow-x-auto" :class="props.scrollInside ? 'overflow-y-auto' : ''">
      <BaseEmpty v-if="!orders.length" :text="t('dash.matrix.orders.empty')" />
      <div v-else>
        <!-- 窄容器卡片挂单列表 -->
        <div class="pop-narrow space-y-2.5 px-3 pb-4">
          <div
            v-for="o in orders"
            :key="'mo-' + o.ordId"
            class="clickable dsh-card-sub px-3.5 py-3 flex flex-col gap-1.5"
            :title="t('dash.matrix.chart.pickHint')"
            tabindex="0"
            @click="emit('pick-symbol', o.instId)"
            @keydown.enter="emit('pick-symbol', o.instId)"
            @keydown.space.prevent="emit('pick-symbol', o.instId)"
          >
            <div class="flex items-center justify-between gap-1.5">
              <div class="flex items-center gap-1.5 flex-wrap">
                <CryptoLogo :symbol="symOf(o)" :size="18" />
                <span class="num font-mono font-bold text-sm text-[var(--ink-strong)]">{{ symOf(o) }}</span>
                <DirTag :dir="orderDir(o)" />
                <span class="font-mono text-xs font-bold text-[var(--ink-strong)]">{{ o.lever || '3x' }}</span>
              </div>
              <span class="inline-block whitespace-nowrap rounded px-1.5 py-0.5 text-3xs bg-[var(--surface-2)] text-[var(--ink-2)]">
                {{ o.state === 'live' ? t('status.waiting') : o.state }}
              </span>
            </div>

            <div class="grid grid-cols-2 gap-2 pt-1">
              <div>
                <span class="text-4xs text-[var(--ink-3)] block">{{ t('dash.matrix.orders.col.price') }}</span>
                <span class="text-sm font-bold font-mono text-[var(--ink-strong)]">{{ fmtPrice(o.px) }}</span>
              </div>
              <div class="text-right">
                <span class="text-4xs text-[var(--ink-3)] block">{{ t('dash.matrix.orders.col.qty') }}</span>
                <span class="text-xs font-mono text-[var(--ink-strong)] font-semibold">{{ orderMarginText(o) }}</span>
              </div>
            </div>

            <div class="flex items-center justify-between text-3xs font-mono pt-1 text-[var(--ink-2)]">
              <div class="flex items-center gap-2">
                <span class="text-[var(--down)] font-medium">SL {{ o.slTriggerPx ? fmtPrice(o.slTriggerPx) : (o.sl_px && String(o.sl_px) !== '--' ? fmtPrice(o.sl_px) : '--') }}</span>
                <span class="text-[var(--up)] font-medium">TP {{ o.tpTriggerPx ? fmtPrice(o.tpTriggerPx) : (o.tp_px && String(o.tp_px) !== '--' ? fmtPrice(o.tp_px) : '--') }}</span>
              </div>
              <span class="pop-col-time text-3xs text-[var(--ink-3)]">
                <TimeAgo :time="Number(o.cTime) || o.cTime" />
              </span>
            </div>
          </div>
        </div>

        <div class="pop-wide">
          <table class="table pop-table w-full" :aria-label="t('dash.matrix.orders.title')">
        <thead>
          <tr>
            <th scope="col" class="min-w-[140px]">{{ t('dash.matrix.orders.col.symbol') }}</th>
            <th scope="col" class="col-num min-w-[85px]">{{ t('dash.matrix.orders.col.price') }}</th>
            <th scope="col" class="col-num min-w-[75px]">{{ t('dash.matrix.orders.col.qty') }} / {{ t('dash.matrix.positions.col.lev') }}</th>
            <th scope="col" class="col-num min-w-[85px]">{{ t('dash.matrix.orders.col.sl') }} / {{ t('dash.matrix.orders.col.tp') }}</th>
            <th scope="col" class="pop-col-time text-right min-w-[80px]">{{ t('dash.matrix.orders.col.placed') }}</th>
            <th scope="col" class="text-center min-w-[60px]">{{ t('dash.matrix.orders.col.state') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="o in orders"
            :key="o.ordId"
            class="clickable transition-colors hover:bg-[var(--surface-2)]"
            :title="t('dash.matrix.chart.pickHint')"
            tabindex="0"
            @click="emit('pick-symbol', o.instId)"
            @keydown.enter="emit('pick-symbol', o.instId)"
            @keydown.space.prevent="emit('pick-symbol', o.instId)"
          >
            <td>
              <div class="flex items-center gap-1.5 flex-wrap">
                <CryptoLogo :symbol="symOf(o)" :size="16" />
                <span class="num font-mono font-semibold text-xs text-[var(--ink-strong)]">{{ symOf(o) }}</span>
                <DirTag :dir="orderDir(o)" />
              </div>
            </td>
            <td class="col-num font-mono text-xs font-semibold text-[var(--ink-strong)]">
              {{ fmtPrice(o.px) }}
            </td>
            <td class="col-num font-mono">
              <span class="block text-xs font-medium text-[var(--ink-strong)]" :title="orderTooltipText(o)">
                {{ orderMarginText(o) }}
              </span>
              <span class="block text-3xs text-[var(--ink-2)]">{{ o.lever || '3x' }}</span>
            </td>
            <td class="col-num font-mono text-3xs">
              <span class="down block">SL {{ o.slTriggerPx ? fmtPrice(o.slTriggerPx) : (o.sl_px && String(o.sl_px) !== '--' ? fmtPrice(o.sl_px) : '--') }}</span>
              <span class="up block">TP {{ o.tpTriggerPx ? fmtPrice(o.tpTriggerPx) : (o.tp_px && String(o.tp_px) !== '--' ? fmtPrice(o.tp_px) : '--') }}</span>
            </td>
            <td class="pop-col-time text-3xs text-right text-[var(--ink-3)]">
              <TimeAgo :time="Number(o.cTime) || o.cTime" />
            </td>
            <td class="text-center">
              <span class="inline-block whitespace-nowrap rounded px-1.5 py-0.5 text-3xs border border-[var(--line-1)] bg-[var(--surface-2)] text-[var(--ink-2)]">
                {{ o.state === 'live' ? t('status.waiting') : o.state }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
        </div>
      </div>
      <p v-if="orders.length" class="text-3xs text-[var(--ink-3)] border-t px-3.5 py-2" style="border-color: var(--line-1)">
        {{ t('dash.matrix.orders.aiManaged') }}
      </p>
    </div>
  </div>
</template>

<style scoped>
.pop-panel {
  container-type: inline-size;
}

.pop-table {
  table-layout: auto;
}

.pop-table th,
.pop-table td {
  padding-left: var(--sp-3);
  padding-right: var(--sp-3);
}

@container (max-width: 480px) {
  .pop-col-time {
    display: none;
  }
  .pop-table th,
  .pop-table td {
    padding-left: var(--sp-2);
    padding-right: var(--sp-2);
  }
}

/* =========================================================================
   窄/宽两套呈现，按**容器宽度**切换（不是视口宽度）
   -------------------------------------------------------------------------
   症状（本次修复）：本面板恒为 xl 栅格的 4/12 栏 —— 1600px 视口下只有
   436px 宽，2560px 视口下也仅约 664px。而六列持仓表按 `table-layout: auto`
   自然宽约 630px，于是**表格恒宽于容器**：`.overflow-x-auto` 把它变成横向
   滚动条，最右侧的「未实现盈亏」「止损/止盈」「云端防线」三列落在可视区之外
   —— 首屏看不到盈亏与保护价，这是主工位上的功能性缺陷，不只是观感问题。

   根因不是列宽不够，是**切换判据选错了维度**：原实现用视口断点
   （`sm:hidden` / `hidden sm:block`，640px 视口）。视口 ≥640px 就出表格，
   可面板宽度由**栅格**决定、与视口并不同步 —— 1600px 视口照样只有 436px。
   本组件早已声明 `container-type: inline-size`，容器查询才是正确判据。

   阈值 660px：六列（min-width 合计 520 + 左右各 12px 内边距 ×6 = 664）刚好容纳。
   ========================================================================= */
.pop-narrow {
  display: none;
}
.pop-wide {
  display: none;
}

@container (max-width: 659px) {
  .pop-narrow {
    display: block;
  }
}
@container (min-width: 660px) {
  .pop-wide {
    display: block;
  }
}
</style>
