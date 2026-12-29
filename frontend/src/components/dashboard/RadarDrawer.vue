<script setup lang="ts">
/**
 * RadarDrawer.vue · AstraQuant 决策白盒透视抽屉
 * 包含：宏观综合研判、机会与持仓调度、投委会多模型博弈流（各交易员提案/辩论/CIO终审）与原始 JSON
 */
import { computed, ref, watch } from 'vue';
import { fmtDateTime, fmtPrice } from '../../utils/format';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { Scale, Activity, Zap, Landmark } from 'lucide-vue-next';
import BaseDrawer from '../base/BaseDrawer.vue';
import BaseTabs from '../base/BaseTabs.vue';
import BaseCodeBlock from '../base/BaseCodeBlock.vue';
import BaseEmpty from '../base/BaseEmpty.vue';
import DirTag from '../base/DirTag.vue';
import ConfBadge from '../base/ConfBadge.vue';
import CryptoLogo from './CryptoLogo.vue';
import EntryExecutionBadge from './EntryExecutionBadge.vue';
import { useDashboardStore } from '../../stores/dashboard';
import type { DashboardDecisionCycle, EntryExecution } from '../../types/dashboard';

const props = defineProps<{ cycle: DashboardDecisionCycle | null }>();
const emit = defineEmits<{ (e: 'close'): void }>();

const { t } = useI18n();
const { activeTz } = useTimezone();
const tab = ref('macro');

const store = useDashboardStore();
const c = computed<Partial<DashboardDecisionCycle>>(() => {
  const selected = props.cycle;
  if (!selected) return {};
  return store.data?.ai_brain_history?.find(row => row.time === selected.time && row.policy_hash === selected.policy_hash) ?? selected;
});

function promptChars(row: any): number | null {
  const text = row?.ai_last_prompt;
  if (typeof text === 'string' && text.length > 0) return text.length;
  const chars = row?.ai_last_prompt_chars;
  return typeof chars === 'number' && chars > 0 ? chars : null;
}

const opps = computed<any[]>(() => c.value.top_opportunities || []);
const execution = computed<EntryExecution[]>(() => c.value.entry_execution || []);

function isOmittedOpp(o: any): boolean {
  return o?.decision_source === 'omitted';
}

function isActionableOpp(o: any): boolean {
  return dirOf(o?.action) !== 'flat';
}

function hasQuotePrices(o: any): boolean {
  return isActionableOpp(o)
    || Number(o?.target_entry_price ?? o?.entry_price ?? 0) > 0
    || Number(o?.stop_loss_price ?? 0) > 0
    || Number(o?.take_profit_price ?? 0) > 0;
}

function oppSortRank(o: any): number {
  if (isActionableOpp(o)) return 0;
  if (o?.gate_blocked) return 1;
  if (!isOmittedOpp(o)) return 2;
  return 3;
}

const sortedOpps = computed<any[]>(() => (
  [...opps.value].sort((a, b) => oppSortRank(a) - oppSortRank(b))
));

const omittedCount = computed<number>(() => (
  opps.value.filter(isOmittedOpp).length
));

function opportunityReason(o: any): string {
  if (isOmittedOpp(o)) return t('dash.radar.omittedFallbackReason');
  if (o?.gate_blocked) return o.gate_reason || o.reason || o.reasoning || '--';
  return o?.model_reason || o?.reason || o?.reasoning || '--';
}

function executionFor(opportunity: any): EntryExecution | undefined {
  return execution.value.find(row => row.instId === opportunity.instId);
}

function executionReasonText(row: EntryExecution): string {
  const rawReason = String(row.reason || '').trim();
  const code = String(row.reason_code || '').trim();
  if (code) {
    const mapped = t(`dash.radar.execution.reason.${code}`, '');
    if (mapped) return rawReason && rawReason !== code ? `${mapped} (${rawReason})` : mapped;
  }
  if (rawReason && /^[a-z0-9_]+$/.test(rawReason)) {
    const mapped = t(`dash.radar.execution.reason.${rawReason}`, '');
    if (mapped) return `${mapped} (${rawReason})`;
  }
  return rawReason || code;
}
const posMgmt = computed<any[]>(() => c.value.position_management || []);
const transcript = computed(() => c.value.council_transcript);
const councilStatus = computed<any>(() => c.value.council_status || null);

/* 席位显示名查表（未知 id 原样回显） */
const SEAT_KEYS: Record<string, string> = {
  trader_trend: 'dash.radar.seat.traderTrend',
  trader_momentum: 'dash.radar.seat.traderMomentum',
  trader_quant: 'dash.radar.seat.traderQuant',
  cio: 'dash.radar.seat.cio',
  REJECT_ALL: 'dash.radar.seat.rejectAll',
};
function seatLabel(id: any): string {
  const s = String(id || '');
  return SEAT_KEYS[s] ? t(SEAT_KEYS[s]) : (s || '');
}

const advisorList = computed<any[]>(() => Object.values(transcript.value?.advisors || {}));
const arbitrator = computed(() => transcript.value?.arbitrator ?? transcript.value?.cio);
const v3VetoReviews = computed<Array<{ id: string; verdict: string; reason: string; scale?: number }>>(() => {
  const raw = transcript.value?.veto_reviews ?? arbitrator.value?.veto_reviews ?? c.value?.veto_reviews;
  if (!raw || typeof raw !== 'object') return [];
  const entries = Array.isArray(raw)
    ? raw.map((item: any, idx: number) => [String(item?.candidate_id || item?.instId || idx), item] as const)
    : Object.entries(raw);
  return entries
    .filter(([, v]) => v && typeof v === 'object')
    .map(([id, v]: readonly [string, any]) => ({
      id,
      verdict: String(v.verdict || v.action || '').toLowerCase(),
      reason: String(v.reason || v.summary || ''),
      scale: typeof v.risk_scale === 'number' ? v.risk_scale : undefined,
    }));
});
function v3VerdictBadge(verdict: string): { label: string; cls: string } {
  if (verdict === 'approve' || verdict === 'pass') {
    return { label: t('dash.radar.v3Verdict.approve'), cls: 'text-[var(--up)] bg-[var(--up-bg)]' };
  }
  if (verdict === 'halve' || verdict === 'reduce') {
    return { label: t('dash.radar.v3Verdict.halve'), cls: 'text-[var(--warn)] bg-[var(--warn-bg)]' };
  }
  return { label: t('dash.radar.v3Verdict.veto'), cls: 'text-[var(--down)] bg-[var(--down-bg)]' };
}
const modeLabel = computed(() => {
  if (transcript.value?.v3_veto_mode || councilStatus.value?.v3_veto_mode) return t('dash.radar.council.veto');
  const mode = transcript.value?.consensus_mode ?? councilStatus.value?.consensus_mode;
  if (mode === 'debate') return t('dash.radar.council.debate');
  if (mode === 'cross_examination') return t('dash.radar.council.cross');
  if (mode === 'standard') return t('dash.radar.council.standard');
  return councilStatus.value?.ran === false ? t('dash.radar.council.degraded') : '—';
});

const tabs = computed(() => {
  const items = [
    { key: 'macro', label: t('dash.radar.detail.macro') },
    { key: 'quotes', label: t('dash.radar.detail.quotes'), count: opps.value.length + posMgmt.value.length },
    { key: 'execution', label: t('dash.radar.execution.title'), count: execution.value.length },
  ];
  if (transcript.value || councilStatus.value) items.push({ key: 'council', label: t('dash.radar.council.title') });
  items.push({ key: 'raw', label: t('dash.radar.detail.raw') });
  return items;
});

watch(() => props.cycle?.time, () => { tab.value = execution.value.length ? 'execution' : 'macro'; });
watch(tabs, (items) => {
  const keys = items.map((i) => i.key);
  if (!keys.includes(tab.value)) tab.value = 'macro';
});

function dirOf(a: string): 'long' | 'short' | 'flat' {
  const u = String(a).toUpperCase();
  return u.includes('LONG') ? 'long' : u.includes('SHORT') ? 'short' : 'flat';
}

function posStatusBadge(status?: string): { label: string; class: string } | null {
  const s = String(status || '').toLowerCase();
  if (s === 'executed') {
    return { label: t('dash.radar.posMgmtStatus.executed'), class: 'text-[var(--up)] bg-[var(--up-bg)]' };
  }
  if (s === 'blocked') {
    return { label: t('dash.radar.posMgmtStatus.blocked'), class: 'text-[var(--warn)] bg-[var(--warn-bg)]' };
  }
  if (s === 'failed') {
    return { label: t('dash.radar.posMgmtStatus.failed'), class: 'text-[var(--down)] bg-[var(--down-bg)]' };
  }
  return null;
}

function posActionBadge(action: string): { label: string; class: string } {
  const a = String(action || '').toUpperCase();
  if (a === 'UPDATE_SL') {
    return { label: t('dash.radar.posAction.updateSl'), class: 'text-[var(--accent)] bg-[var(--accent-bg)]' };
  }
  if (a === 'CLOSE_MARKET') {
    return { label: t('dash.radar.posAction.closeMarket'), class: 'text-[var(--warn)] bg-[var(--warn-bg)]' };
  }
  if (a === 'HOLD') {
    return { label: t('dash.radar.posAction.hold'), class: 'text-[var(--ink-2)] bg-[var(--surface-3)]' };
  }
  if (a === 'SCALE_OUT' || a === 'PARTIAL_TP') {
    return { label: t('dash.radar.posAction.scaleOut'), class: 'text-[var(--up)] bg-[var(--up-bg)]' };
  }
  return { label: a || '—', class: 'text-[var(--ink-3)] bg-[var(--surface-3)]' };
}
</script>

<template>
  <BaseDrawer
    :open="!!cycle"
    width="680px"
    :title="t('dash.radar.detail.title', undefined, { t: fmtDateTime(cycle?.time, activeTz) })"
    :subtitle="cycle?.policy_version || 'AstraQuant Multi-Agent System'"
    @close="emit('close')"
  >
    <BaseTabs
      v-model="tab"
      base-id="radar-detail"
      :items="tabs"
      :label="t('dash.radar.detail.tabsAria')"
      class="mb-3.5"
    />

    <!-- 1. 宏观综合研判 -->
    <div
      v-if="tab === 'macro'"
      id="radar-detail-panel-macro"
      role="tabpanel"
      tabindex="0"
      aria-labelledby="radar-detail-tab-macro"
      class="space-y-3"
    >
      <!-- 委员会运行状态 -->
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="councilStatus?.ran"
          class="dsh-pill text-[var(--up)] border-[var(--up-line)] bg-[var(--up-bg)]"
        >
          <Landmark class="w-3 h-3" /> {{ t('dash.radar.council.done') }} · {{ ((councilStatus.duration_ms || 0) / 1000).toFixed(1) }}s
        </span>
        <span
          v-else-if="councilStatus"
          class="dsh-pill text-[var(--warn)] border-[var(--warn-line)] bg-[var(--warn-bg)]"
          :title="String(councilStatus.reason || '')"
        >
          <Zap class="w-3 h-3" /> {{ t('dash.radar.council.degraded') }}
        </span>
      </div>

      <p
        v-if="councilStatus && !councilStatus.ran && councilStatus.reason"
        class="border-l-2 border-[var(--warn)] bg-[var(--warn-bg)] pl-3 py-2 text-xs leading-body text-[var(--warn)]"
      >
        {{ t('dash.radar.council.reason') }}{{ t('common.punct.colon') }}{{ councilStatus.reason }}
      </p>

      <!-- 宏观综述 -->
      <div class="pt-3 border-t border-[var(--line-1)] text-xs leading-body text-[var(--ink-1)]">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] mb-2">{{ t('dash.radar.macroReview') }}</h4>
        <p class="whitespace-pre-wrap font-sans text-xs leading-body">{{ c.macro_assessment || '--' }}</p>

        <p v-if="promptChars(c)" class="num font-mono text-3xs text-[var(--ink-3)] mt-3 border-t pt-2" style="border-color: var(--line-1)">
          {{ t('dash.shell.peek.chars', undefined, { n: promptChars(c) ?? 0 }) }} · {{ t('dash.shell.peek.title') }}
          <span v-if="c.ai_last_prompt_elided">{{ t('common.punct.parenOpen') }}{{ t('dash.radar.detail.promptElided') }}{{ t('common.punct.parenClose') }}</span>
        </p>
      </div>
    </div>

    <!-- 2. 机会与持仓调度 -->
    <div
      v-else-if="tab === 'quotes'"
      id="radar-detail-panel-quotes"
      role="tabpanel"
      tabindex="0"
      aria-labelledby="radar-detail-tab-quotes"
      class="divide-y divide-[var(--line-1)]"
    >
      <!-- 持仓管理指令 -->
      <div v-if="posMgmt.length" class="pb-4 space-y-2">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] flex items-center gap-1.5">
          <Activity class="h-3 w-3 text-[var(--accent)]" />
          {{ t('dash.radar.posMgmt') }}
        </h4>
        <div class="divide-y divide-[var(--line-1)]">
          <div
            v-for="p in posMgmt"
            :key="p.instId"
            class="py-3 first:pt-0 last:pb-0 space-y-1.5"
          >
            <div class="flex items-center justify-between">
              <div class="flex items-center gap-2">
                <span class="font-mono font-bold text-xs text-[var(--ink-strong)]">{{ p.instId }}</span>
                <span class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium" :class="posActionBadge(p.action).class">
                  {{ posActionBadge(p.action).label }}
                </span>
                <span
                  v-if="posStatusBadge(p.execution_status)"
                  class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium"
                  :class="posStatusBadge(p.execution_status)!.class"
                >
                  {{ posStatusBadge(p.execution_status)!.label }}
                </span>
                <ConfBadge :value="p.confidence" />
              </div>
              <span v-if="p.suggested_sl_price > 0" class="text-3xs font-mono text-[var(--down)]">
                SL: {{ fmtPrice(p.suggested_sl_price) }}
              </span>
              <span v-else class="text-3xs font-mono text-[var(--ink-3)]">{{ p.action }}</span>
            </div>
            <p class="text-xs text-[var(--ink-2)] leading-body">{{ p.reason || p.reasoning || '--' }}</p>
            <p
              v-if="p.execution_reason && p.execution_status && p.execution_status !== 'executed'"
              class="text-3xs font-mono text-[var(--warn)] leading-body"
            >
              {{ p.execution_reason }}
            </p>
          </div>
        </div>
      </div>

      <!-- 潜力机会 Top -->
      <div v-if="opps.length" class="pt-4 first:pt-0 space-y-2">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)] flex items-center gap-1.5">
          <Zap class="h-3 w-3 text-[var(--accent)]" />
          {{ t('dash.radar.opportunities') }}
        </h4>
        <p
          v-if="omittedCount > 0"
          class="border-l-2 border-[var(--warn)] bg-[var(--warn-bg)] pl-3 py-2 text-xs leading-body text-[var(--warn)]"
        >
          {{ t('dash.radar.omittedSummary', undefined, { n: omittedCount, total: opps.length }) }}
        </p>
        <div class="divide-y divide-[var(--line-1)]">
          <div
            v-for="o in sortedOpps"
            :key="o.instId || o.inst"
            class="py-3.5 first:pt-0 last:pb-0 space-y-2"
          >
            <div class="flex items-center justify-between">
              <div class="flex flex-wrap items-center gap-2">
                <CryptoLogo :symbol="o.inst" :size="16" />
                <span class="font-mono font-bold text-xs text-[var(--ink-strong)]">{{ o.inst }}</span>
                <span
                  v-if="isOmittedOpp(o)"
                  class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium text-[var(--warn)] bg-[var(--warn-bg)]"
                >
                  {{ t('dash.radar.sourceOmitted') }}
                </span>
                <DirTag v-else :dir="dirOf(o.action)" />
                <span
                  v-if="o.gate_blocked"
                  class="rounded-xs px-1.5 py-0.5 text-3xs font-mono font-medium text-[var(--down)] bg-[var(--down-bg)]"
                >
                  {{ t('dash.radar.sourceGateBlocked') }}
                </span>
                <ConfBadge v-if="!isOmittedOpp(o)" :value="o.confidence" />
                <span
                  v-if="o.scale_out_tp && isActionableOpp(o)"
                  class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-medium text-[var(--accent)] bg-[var(--accent-bg)]"
                >
                  {{ t('dash.radar.scaleOutTag') }}
                </span>
              </div>
              <span
                v-if="isActionableOpp(o) && (o.suggested_leverage || o.leverage)"
                class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--ink-2)] bg-[var(--surface-3)]"
              >
                {{ o.suggested_leverage || (o.leverage + 'x') }}
              </span>
            </div>

          <p class="text-xs text-[var(--ink-2)] leading-body">{{ opportunityReason(o) }}</p>
          <button
            v-if="executionFor(o) || isActionableOpp(o) || o.gate_blocked"
            type="button"
            class="inline-flex items-center gap-1.5 text-3xs text-[var(--ink-3)]"
            @click="tab = 'execution'"
          >
            {{ t('dash.radar.execution.title') }}
            <EntryExecutionBadge :status="executionFor(o)?.status ?? 'unknown'" />
          </button>

          <!-- 挂单点位：仅存在开仓建议或有效报价时展示，避免观望/未作答行刷屏空白点位 -->
          <div
            v-if="hasQuotePrices(o) && o.scale_out_tp"
            class="grid grid-cols-4 gap-2 pt-2 text-3xs font-mono"
          >
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.entry') }}</span>
              <span class="font-bold text-[var(--ink-1)]">{{ fmtPrice(o.target_entry_price ?? o.entry_price) }}</span>
            </div>
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.stopLoss') }}</span>
              <span class="font-bold text-[var(--down)]">{{ fmtPrice(o.stop_loss_price) }}</span>
            </div>
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.scaleOutTp') }}</span>
              <span class="font-bold text-[var(--up)]">{{ fmtPrice(o.scale_out_tp) }}</span>
            </div>
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.finalTp') }}</span>
              <span class="font-bold text-[var(--up)]">{{ fmtPrice(o.take_profit_price) }}</span>
            </div>
          </div>
          <div
            v-else-if="hasQuotePrices(o)"
            class="grid grid-cols-3 gap-2 pt-2 text-3xs font-mono"
          >
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.entry') }}</span>
              <span class="font-bold text-[var(--ink-1)]">{{ fmtPrice(o.target_entry_price ?? o.entry_price) }}</span>
            </div>
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.stopLoss') }}</span>
              <span class="font-bold text-[var(--down)]">{{ fmtPrice(o.stop_loss_price) }}</span>
            </div>
            <div>
              <span class="text-[var(--ink-3)] block">{{ t('dash.radar.takeProfit') }}</span>
              <span class="font-bold text-[var(--up)]">{{ fmtPrice(o.take_profit_price) }}</span>
            </div>
          </div>
          </div>
        </div>
      </div>

      <BaseEmpty v-if="!opps.length && !posMgmt.length" :text="t('dash.radar.empty')" />
    </div>

    <div
      v-else-if="tab === 'execution'"
      id="radar-detail-panel-execution"
      role="tabpanel"
      tabindex="0"
      aria-labelledby="radar-detail-tab-execution"
      class="divide-y divide-[var(--line-1)]"
    >
      <BaseEmpty v-if="!execution.length" :text="t('dash.radar.execution.noRecords')" />
      <article v-for="row in execution" :key="row.instId" class="py-3.5 first:pt-0 last:pb-0 space-y-2">
        <header class="flex flex-wrap items-center gap-2">
          <CryptoLogo :symbol="row.inst" :size="16" />
          <strong class="font-mono text-xs text-[var(--ink-strong)]">{{ row.inst }}</strong>
          <DirTag v-if="dirOf(row.action) !== 'flat'" :dir="dirOf(row.action)" />
          <EntryExecutionBadge :status="row.status" />
        </header>
        <p v-if="row.reason || row.reason_code" class="text-xs leading-body break-words text-[var(--ink-2)]">
          {{ executionReasonText(row) }}
        </p>
        <dl v-if="row.order_id" class="grid grid-cols-2 sm:grid-cols-3 gap-2 text-3xs font-mono">
          <div>
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.orderType') }}</dt>
            <dd>{{ row.order_type ? t(`dash.radar.execution.type.${row.order_type}`, row.order_type) : '—' }}</dd>
          </div>
          <div>
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.fillSize') }}</dt>
            <dd>{{ row.filled_size ?? '—' }}</dd>
          </div>
          <div v-if="row.average_price">
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.averagePrice') }}</dt>
            <dd>{{ fmtPrice(row.average_price) }}</dd>
          </div>
          <div v-if="row.entry_price != null && row.order_type !== 'market'">
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.limitPrice') }}</dt>
            <dd>{{ fmtPrice(row.entry_price) }}</dd>
          </div>
          <div v-if="row.stop_loss != null">
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.initialStop') }}</dt>
            <dd>{{ fmtPrice(row.stop_loss) }}</dd>
          </div>
          <div v-if="row.take_profit != null">
            <dt class="text-[var(--ink-3)]">{{ t('dash.radar.execution.initialTarget') }}</dt>
            <dd>{{ fmtPrice(row.take_profit) }}</dd>
          </div>
        </dl>
        <footer v-if="row.order_id" class="flex flex-wrap gap-x-4 text-3xs text-[var(--ink-3)]">
          <span>{{ t('dash.radar.execution.orderId', undefined, { id: row.order_id }) }}</span>
          <span v-if="row.checked_at">{{ t('dash.radar.execution.lastVerified', undefined, { time: fmtDateTime(row.checked_at, activeTz) }) }}</span>
        </footer>
      </article>
    </div>

    <!-- 3. 投委会博弈纪要 -->
    <div
      v-else-if="tab === 'council'"
      id="radar-detail-panel-council"
      role="tabpanel"
      tabindex="0"
      aria-labelledby="radar-detail-tab-council"
      class="space-y-3"
    >
      <div class="flex items-center justify-between border-b pb-2" style="border-color: var(--line-1)">
        <span class="text-xs font-bold uppercase tracking-wider text-[var(--ink-strong)]">
          {{ modeLabel }}
        </span>
        <span
          v-if="councilStatus?.duration_ms"
          class="text-3xs font-mono text-[var(--ink-3)]"
        >
          {{ t('dash.radar.totalTime', undefined, { n: (councilStatus.duration_ms / 1000).toFixed(2) }) }}
        </span>
      </div>

      <p v-if="!councilStatus?.ran && councilStatus?.reason" class="text-xs">{{ councilStatus.reason }}</p>
      <p v-if="transcript?.budget_guard?.degraded" class="text-xs text-[var(--warn)]">{{ t('dash.radar.council.budget') }}</p>
      <!-- CIO 仲裁决议 -->
      <div v-if="arbitrator" class="pl-3.5 py-1" style="border-style: none none none solid; border-color: var(--accent); border-width: 1px">
        <div class="flex items-center justify-between mb-2">
          <div class="flex items-center gap-2">
            <Scale class="h-4 w-4 text-[var(--accent)]" />
            <span class="text-xs font-bold text-[var(--ink-strong)]">{{ t('dash.radar.cioVerdict') }}</span>
            <span
              v-if="transcript?.adopted_role"
              class="rounded-xs px-1.5 py-0.5 text-3xs font-mono text-[var(--up)] bg-[var(--up-bg)]"
            >
              {{ t('dash.radar.adopted', undefined, { role: seatLabel(transcript.adopted_role) }) }}
            </span>
          </div>
          <span v-if="arbitrator.model_used" class="text-3xs font-mono">{{ arbitrator.model_used }}</span>
          <ConfBadge v-if="arbitrator.confidence != null" :value="arbitrator.confidence" />
        </div>
        <p class="text-xs text-[var(--ink-1)] leading-body whitespace-pre-wrap">{{ arbitrator.reasoning || arbitrator.summary || '--' }}</p>
      </div>

      <!-- V3 候选风控逐条裁决 -->
      <div v-if="v3VetoReviews.length" class="pt-3 border-t border-[var(--line-1)] space-y-2">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)]">{{ t('dash.radar.v3ReviewsTitle') }}</h4>
        <div class="divide-y divide-[var(--line-1)]">
          <div
            v-for="rv in v3VetoReviews"
            :key="rv.id"
            class="py-2 first:pt-0 last:pb-0 space-y-1"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="font-mono text-xs font-semibold text-[var(--ink-strong)]">{{ rv.id }}</span>
              <span
                class="rounded-xs px-1.5 py-0.5 text-3xs font-mono"
                :class="v3VerdictBadge(rv.verdict).cls"
              >
                {{ v3VerdictBadge(rv.verdict).label }}
              </span>
            </div>
            <p v-if="rv.reason" class="text-xs text-[var(--ink-2)] leading-body whitespace-pre-wrap">{{ rv.reason }}</p>
          </div>
        </div>
      </div>

      <!-- 各交易员提案列表 -->
      <div v-if="advisorList.length" class="pt-3 border-t border-[var(--line-1)] space-y-2">
        <h4 class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)]">{{ t('dash.radar.seatsIndependent') }}</h4>
        <div class="divide-y divide-[var(--line-1)]">
          <div
            v-for="adv in advisorList"
            :key="adv.role_id || adv.name"
            class="py-3.5 first:pt-0 last:pb-0 space-y-2"
          >
            <div class="flex items-center justify-between">
              <div class="flex items-center gap-2">
                <span class="font-mono font-bold text-xs text-[var(--ink-strong)]">{{ seatLabel(adv.role_id || adv.name) }}</span>
                <span v-if="adv.model_used" class="text-3xs font-mono text-[var(--ink-3)]">({{ adv.model_used }})</span>
                <span v-if="adv.status === 'error'" role="alert" class="text-3xs px-1.5 py-0.5 rounded-xs bg-[var(--down-bg)] text-[var(--down)]">{{ t('dash.radar.statusDegraded') }}</span>
                <DirTag v-if="adv.action" :dir="dirOf(adv.action)" />
                <ConfBadge v-if="adv.confidence" :value="adv.confidence" />
              </div>
              <span v-if="adv.inst" class="text-3xs font-mono text-[var(--ink-2)]">{{ adv.inst }}</span>
            </div>
            <!-- 优先展示方案正文 content，若无则展示 reasoning/view -->
            <div v-if="adv.status === 'error'" role="alert" class="text-xs text-[var(--down)] border-l-2 border-[var(--down)] pl-3 py-1 leading-body whitespace-pre-wrap">
              {{ adv.content || '--' }}
            </div>
            <div v-else class="space-y-1.5">
              <p v-if="adv.content" class="text-xs text-[var(--ink-1)] leading-body whitespace-pre-wrap font-mono select-text">{{ adv.content }}</p>
              <p v-else-if="adv.reasoning || adv.view" class="text-xs text-[var(--ink-2)] leading-body whitespace-pre-wrap">{{ adv.reasoning || adv.view }}</p>
              <p v-else class="text-xs text-[var(--ink-3)] leading-body">--</p>
              <details v-if="adv.content && adv.reasoning" class="text-3xs text-[var(--ink-3)] pt-1 cursor-pointer">
                <summary class="hover:text-[var(--accent)] select-none">{{ t('dash.radar.viewReasoning') }}</summary>
                <div class="mt-1 pl-3 border-l-2 border-[var(--line-1)] text-xs text-[var(--ink-2)] leading-body whitespace-pre-wrap">{{ adv.reasoning }}</div>
              </details>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 4. 原始记录 -->
    <div
      v-else-if="tab === 'raw'"
      id="radar-detail-panel-raw"
      role="tabpanel"
      tabindex="0"
      aria-labelledby="radar-detail-tab-raw"
    >
      <BaseCodeBlock :code="JSON.stringify(c, null, 2)" />
    </div>
  </BaseDrawer>
</template>
