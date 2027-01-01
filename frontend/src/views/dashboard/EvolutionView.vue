<script setup lang="ts">
import FayBanner from '../../components/base/FayBanner.vue';
import { watchPostEffect } from 'vue';
import { useRoute } from 'vue-router';
import ShareLink from '../../components/base/ShareLink.vue';
/**
 * EvolutionView.vue · AstraQuant 模型自进化与复盘认知中枢
 * 包含：自进化复盘 HUD 状态带、诊断归因与行动决策树、确定性数理快照可观测性审计、核心黄金心法库与长期认知记忆流
 */
import { computed } from 'vue';
import {
  FileText,
} from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { fmtNum, fmtDateTime } from '../../utils/format';
import ReviewNotes from '../../components/dashboard/ReviewNotes.vue';
import BaseStat from '../../components/base/BaseStat.vue';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import BaseCollapse from '../../components/base/BaseCollapse.vue';
import { resolveEvolutionStatus } from '../../utils/evolutionStatus';

const store = useDashboardStore();
const { t } = useI18n();
const { activeTz } = useTimezone();

const review = computed<any>(() => (store.data as any)?.review || {});

const statusResolved = computed(() =>
  resolveEvolutionStatus(review.value.change_status, review.value.llm_error)
);

const statusMeta = computed(() => {
  const r = statusResolved.value;
  let label = '--';
  if (r.category === 'EVOLVED') label = t('dash.evolution.hud.statuses.CHANGED');
  else if (r.category === 'NO_CHANGE') label = t('dash.evolution.hud.statuses.NO_CHANGE');
  else if (r.category === 'RUNNING') label = t('dash.evolution.hud.statuses.RUNNING');
  else if (r.category === 'FAILED') label = t('dash.evolution.hud.statuses.FAILED');
  else if (r.category === 'UNKNOWN') label = r.key;

  return {
    cls: r.hudClass,
    textCls: r.hudTextClass,
    label,
  };
});

function reviewNote(it: any) {
  if (typeof it === 'string') {
    const match = it.match(/^【([^】]+)】\s*([\s\S]+)$/) ?? it.match(/^([^：]{1,24})：\s*([\s\S]+)$/);
    return match ? { title: match[1], body: match[2] } : { title: '', body: it };
  }
  return { title: it?.dimension || it?.title || '', body: insightText(it) };
}

const insights = computed(() => {
  const list = review.value.diagnosis_insights || review.value.insights;
  return Array.isArray(list) ? list.map(reviewNote) : [];
});

function insightText(it: any): string {
  const direct = it?.observation || it?.detail || it?.text || it?.action || it?.analysis
    || it?.content || it?.finding || it?.summary || it?.description || it?.reason;
  if (direct) return String(direct);
  if (it && typeof it === 'object') {
    return Object.entries(it)
      .filter(([, v]) => v !== null && v !== undefined && typeof v !== 'object')
      .map(([k, v]) => `${k}: ${v}`)
      .join(t('dash.evolution.itemSep'));
  }
  return String(it ?? '');
}

const actions = computed<any[]>(() => review.value.actions_taken || []);
const snapAudit = computed<any>(() => review.value.snapshot_audit || null);
// 证据链可观测性指标（由后端从 snapshot_audit 派生，缺失时隐藏对应模块）
const evidenceEntryCoverage = computed<number | null>(() => {
  const v = review.value.evidence_coverage_pct;
  return typeof v === 'number' ? v : null;
});
const evidenceExitCoverage = computed<number | null>(() => {
  const v = review.value.exit_cause_coverage_pct;
  return typeof v === 'number' ? v : null;
});
const evidenceGaps = computed<string[]>(() => {
  const list = review.value.evidence_gap_reasons;
  return Array.isArray(list) ? list.filter((g: any) => typeof g === 'string' && g) : [];
});
const hasEvidenceChain = computed(
  () => evidenceEntryCoverage.value !== null || evidenceExitCoverage.value !== null,
);

function actText(a: any): string {
  if (typeof a === 'string') return a;
  if (a && typeof a === 'object') {
    const body = a.action || a.text || a.content || a.summary || a.description;
    if (body)
      return a.action_type
        ? t('dash.evolution.actText', undefined, { type: a.action_type, text: body })
        : String(body);
    return Object.entries(a)
      .filter(([, v]) => v !== null && v !== undefined && typeof v !== 'object')
      .map(([k, v]) => `${k}: ${v}`)
      .join(t('dash.evolution.itemSep'));
  }
  return String(a ?? '');
}

const rules = computed(() => {
  const list = review.value.core_lessons;
  return Array.isArray(list) ? list.map(reviewNote) : [];
});

const md = computed(() => (store.data as any)?.ai_trading_memory_md || '');
const route = useRoute();
watchPostEffect(() => {
  if (hasEvidenceChain.value && route.path === '/review' && route.hash === '#evidence') {
    document.getElementById('evidence')?.scrollIntoView({ block: 'center' });
  }
});
</script>

<template>
  <div class="w-full desk-page">
    <FayBanner scene="forest">
      <h1>{{ t('dash.evolution.title') }}</h1>
    </FayBanner>
    <div class="desk-heading flex items-center justify-between gap-3">
      <span v-if="statusMeta.label !== '--'" class="text-xs font-medium" :class="statusMeta.textCls">
        <span class="sr-only">{{ t('dash.evolution.hud.status') }}</span>
        {{ statusMeta.label }}
      </span>
      <ShareLink class="ms-auto" />
    </div>

    <DataGate>
      <div class="desk-summary mb-6 grid grid-cols-2 lg:grid-cols-4 gap-x-4 gap-y-4">
        <BaseStat
          :bare="true"
          :label="t('dash.evolution.hud.at')"
          :value="review.timestamp ? fmtDateTime(review.timestamp, activeTz).slice(5, 16) : '--'"
        />
        <BaseStat
          :bare="true"
          :label="t('dash.evolution.hud.sample')"
          :value="review.total_trades != null ? `${fmtNum(review.total_trades, 0)} ${t('common.unitCount')}` : '--'"
        />
        <BaseStat
          :bare="true"
          :label="t('dash.evolution.hud.winRate')"
          :value="review.win_rate != null ? fmtNum(review.win_rate, 1) + '%' : '--'"
        />
        <BaseStat
          :bare="true"
          :label="t('dash.evolution.hud.pf')"
          :value="review.profit_factor != null ? fmtNum(review.profit_factor, 2) : '--'"
          :delta="(review.profit_factor ?? 0) >= 1 ? t('common.ge') + ' 1' : undefined"
          :delta-tone="(review.profit_factor ?? 0) >= 1 ? 'up' : 'down'"
          :hint="t('dash.ledger.summary.tipPf')"
        />
      </div>

      <!-- 双列色调卡片排布：左 7 诊断与证据 / 右 5 黄金心法与记忆 -->
      <div class="grid grid-cols-1 xl:grid-cols-12 gap-4 items-start">
        <!-- 左列 (7) -->
        <div class="xl:col-span-7 space-y-6">
          <!-- 诊断归因流 -->
          <section class="dsh-card p-4 sm:p-5 space-y-3">
            <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)]">
              {{ t('dash.evolution.insights.title') }}
            </h2>

            <BaseEmpty v-if="!insights.length" :text="t('dash.evolution.insights.empty')" />

            <ReviewNotes v-else :items="insights" />
          </section>

          <!-- 自进化行动项 -->
          <section v-if="actions.length" class="dsh-card p-4 sm:p-5 space-y-3">
            <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)]">
              {{ t('dash.evolution.actions.title') }}
            </h2>

            <div class="divide-y divide-[var(--line-3)]">
              <div
                v-for="(a, idx) in actions"
                :key="idx"
                class="py-3.5 first:pt-1 last:pb-0 flex items-start gap-2.5 max-w-3xl"
              >
                <span class="mt-2 h-1.5 w-1.5 rounded-full bg-[var(--accent)] shrink-0" aria-hidden="true" />
                <p class="text-sm text-[var(--ink-1)] leading-body flex-1">{{ actText(a) }}</p>
              </div>
            </div>
          </section>

          <!-- 证据链健康度 -->
          <section v-if="hasEvidenceChain" id="evidence" class="dsh-card p-4 sm:p-5 space-y-4">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)]">
                {{ t('dash.evolution.evidenceChainTitle') }}
              </h2>
              <ShareLink anchor="evidence" />
            </div>
            <div class="grid grid-cols-2 gap-4">
              <div v-if="evidenceEntryCoverage !== null" class="py-1">
                <div class="text-3xs font-mono text-[var(--ink-3)]">{{ t('dash.evolution.evidenceEntryCoverage') }}</div>
                <div class="text-xl font-bold font-mono text-[var(--ink-strong)] mt-1">{{ evidenceEntryCoverage }}%</div>
              </div>
              <div v-if="evidenceExitCoverage !== null" class="py-1">
                <div class="text-3xs font-mono text-[var(--ink-3)]">{{ t('dash.evolution.evidenceExitCoverage') }}</div>
                <div class="text-xl font-bold font-mono text-[var(--ink-strong)] mt-1">{{ evidenceExitCoverage }}%</div>
              </div>
            </div>
            <div class="text-xs text-[var(--ink-2)] space-y-1 max-w-3xl">
              <div class="font-mono text-3xs font-semibold text-[var(--ink-3)] uppercase">{{ t('dash.evolution.evidenceGapsTitle') }}</div>
              <div v-if="!evidenceGaps.length" class="text-[var(--ink-2)]">
                {{ t('dash.evolution.evidenceNoGaps') }}
              </div>
              <div v-for="(gap, i) in evidenceGaps" :key="i" class="flex gap-2">
                <span class="text-[var(--accent)]">-</span>
                <span>{{ gap }}</span>
              </div>
            </div>
          </section>

          <!-- 确定性数理快照审计 -->
          <section v-if="snapAudit" class="dsh-card p-4 sm:p-5 space-y-3">
            <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)]">
              {{ t('dash.evolution.snapshotAuditTitle') }}
            </h2>
            <div class="divide-y divide-[var(--line-3)] text-3xs font-mono text-[var(--ink-2)] max-w-2xl">
              <div v-for="(v, k) in snapAudit" :key="k" class="flex justify-between py-2.5 first:pt-1 last:pb-0">
                <span class="text-[var(--ink-3)]">{{ k }}</span>
                <span class="font-semibold text-[var(--ink-1)]">{{ v }}</span>
              </div>
            </div>
          </section>
        </div>

        <!-- 右列 (5) -->
        <div class="xl:col-span-5 space-y-6">
          <!-- 黄金心法库 -->
          <section class="dsh-card p-4 sm:p-5 space-y-3">
            <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)]">
              {{ t('dash.evolution.memory.title') }}
            </h2>

            <BaseEmpty v-if="!rules.length" :text="t('dash.evolution.memory.empty')" />

            <ReviewNotes v-else :items="rules" />
          </section>

          <!-- 全量自进化认知记忆 Markdown -->
          <div class="dsh-card p-4" v-if="md">
            <BaseCollapse>
              <template #head>
                <span class="flex items-center gap-2 text-sm font-semibold text-[var(--ink-strong)]">
                  <FileText class="h-3.5 w-3.5 text-[var(--accent)]" />
                  {{ t('dash.evolution.memory.dev') }}
                </span>
              </template>
              <div class="pt-1 pb-2">
                <pre
                  class="font-mono text-3xs leading-body whitespace-pre-wrap select-text max-h-96 overflow-y-auto"
                  tabindex="0"
                  style="color: var(--ink-2)"
                >{{ md }}</pre>
              </div>
            </BaseCollapse>
          </div>
        </div>
      </div>
    </DataGate>
  </div>
</template>
