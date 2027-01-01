<script setup lang="ts">
import FayBanner from '../../components/base/FayBanner.vue';
import ShareLink from '../../components/base/ShareLink.vue';
/**
 * RadarView.vue · AstraQuant AI 投委会决策推演与审计大盘
 * 呈现：决策周期时序流、AI 决策健康中枢、宏观研判流、多模型多空博弈与白盒穿透抽屉
 */
import { computed, onDeactivated, ref } from 'vue';
import {
  ChevronRight,
} from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { symOf } from '../../utils/instId';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { fmtHM, fmtDate, parseTime } from '../../utils/format';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import DirTag from '../../components/base/DirTag.vue';
import ConfBadge from '../../components/base/ConfBadge.vue';
import RadarDrawer from '../../components/dashboard/RadarDrawer.vue';
import CryptoLogo from '../../components/dashboard/CryptoLogo.vue';
import EntryExecutionBadge from '../../components/dashboard/EntryExecutionBadge.vue';
import type { DashboardDecisionCycle, EntryExecutionStatus } from '../../types/dashboard';

const store = useDashboardStore();
const { t } = useI18n();
const { activeTz } = useTimezone();

const history = computed<any[]>(() => {
  const h = (store.data as any)?.ai_brain_history;
  return Array.isArray(h) ? [...h] : [];
});

/** AI 决策健康度 */
const aiHealth = computed<any>(() => (store.data as any)?.ai_health || null);
const decisionAgeText = computed(() => {
  const s = aiHealth.value?.decision_age_seconds;
  if (s == null) return '--';
  return s < 90 ? `${s}s` : s < 5400 ? `${Math.round(s / 60)}min` : `${Math.round(s / 3600 * 10) / 10}h`;
});
const decisionAgeWarn = computed(() => (aiHealth.value?.decision_age_seconds ?? 0) > 900);

const selected = ref<DashboardDecisionCycle | null>(null);
onDeactivated(() => { selected.value = null; });

function timeOf(c: any): Date {
  return parseTime(c.time);
}
function hm(c: any) {
  const d = timeOf(c);
  return Number.isNaN(d.getTime()) ? String(c.time || '').slice(11, 16) : fmtHM(d, activeTz.value);
}
function dayOf(c: any): string {
  const d = timeOf(c);
  const today = new Date();
  const sameDay = fmtDate(d, activeTz.value) === fmtDate(today, activeTz.value);
  return sameDay ? t('dash.news.feed.grouped.today') : fmtDate(d, activeTz.value);
}

/** 按日期分组 */
const grouped = computed(() => {
  const out: { day: string; items: any[] }[] = [];
  for (const c of history.value) {
    const day = dayOf(c);
    if (!out.length || out[out.length - 1].day !== day) out.push({ day, items: [] });
    out[out.length - 1].items.push(c);
  }
  return out;
});

function actionsOf(c: DashboardDecisionCycle) {
  const list: { inst: string; dir: string; conf: number; label?: string; status?: EntryExecutionStatus }[] = [];
  for (const row of c.entry_execution || []) {
    list.push({ inst: row.inst, dir: row.action === 'BUY_LONG' ? 'long' : row.action === 'SELL_SHORT' ? 'short' : 'flat',
      conf: Number(row.confidence ?? 0), status: row.status });
  }
  for (const m of c.position_management || []) {
    const a = String(m.action || '').toUpperCase();
    if (a && a !== 'WAIT' && a !== 'HOLD') {
      const label = a === 'UPDATE_SL' ? t('dash.radar.actions.updateSl') : a === 'CLOSE_MARKET' ? t('dash.radar.actions.close') : a;
      list.push({
        inst: symOf(String(m.instId || '')),
        dir: a.includes('LONG') ? 'long' : a.includes('SHORT') ? 'short' : 'flat',
        conf: Number(m.confidence || 0),
        label,
      });
    }
  }
  for (const o of c.entry_execution?.length ? [] : (c.top_opportunities || [])) {
    const a = String(o.action || '').toUpperCase();
    if (a === 'BUY_LONG' || a === 'SELL_SHORT') {
      list.push({
        inst: symOf(String(o.inst || '')),
        dir: a === 'BUY_LONG' ? 'long' : 'short',
        conf: Number(o.confidence || 0),
        status: 'unknown',
      });
    }
  }
  return list.slice(0, 4);
}
</script>

<template>
  <div class="w-full desk-page">
    <FayBanner scene="orbit">
      <h1>{{ t('dash.radar.title') }}</h1>
    </FayBanner>
    <div class="desk-heading flex items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-3">
        <span class="text-3xs font-mono text-[var(--ink-3)]">
          {{ t('dash.radar.cycles', undefined, { n: history.length }) }}
        </span>
      </div>
      <ShareLink class="lg:order-last" />

      <!-- AI 决策健康状态 -->
      <div v-if="aiHealth" class="flex flex-wrap items-center gap-x-5 gap-y-2 text-3xs font-mono text-[var(--ink-3)]">
        <span class="inline-flex items-center gap-1.5">
          <span>{{ t('dash.radar.health.decisionAge') }}:</span>
          <b class="num" :class="decisionAgeWarn ? 'text-[var(--down)]' : 'text-[var(--up)]'">{{ decisionAgeText }}</b>
        </span>
        <span class="inline-flex items-center gap-1.5">
          <span>{{ t('dash.radar.council.global') }}</span>
          <b :class="aiHealth.council_enabled ? 'text-[var(--up)]' : 'text-[var(--warn)]'">
            {{ aiHealth.council_enabled == null ? '—' : aiHealth.council_enabled ? t('dash.radar.council.on') : t('dash.radar.council.off') }}
          </b>
        </span>
        <span v-if="aiHealth.last_council_status" class="text-[var(--ink-2)]">
          {{ t('dash.radar.council.latest') }} ·
          {{ t(aiHealth.last_council_status.ran ? 'dash.radar.council.done' : 'dash.radar.council.degraded') }}
          <template v-if="aiHealth.last_council_status.duration_ms != null">
            · {{ (aiHealth.last_council_status.duration_ms / 1000).toFixed(1) }}s
          </template>
        </span>
      </div>
    </div>

    <DataGate>
      <!-- 色调分层卡片承载决策时序流 -->
      <div class="dsh-card overflow-hidden">
        <BaseEmpty v-if="!history.length" :text="t('dash.radar.empty')" />
        <div v-else>
          <template v-for="grp in grouped" :key="grp.day">
            <div class="px-4 sm:px-6 py-2 text-xs font-mono font-medium bg-[var(--surface-2)] text-[var(--ink-2)]">
              {{ grp.day }}
            </div>
            <button type="button"
              v-for="c in grp.items"
              :key="c.time"
              class="decision-row group flex w-full cursor-pointer items-start gap-2 sm:gap-5 px-4 sm:px-6 py-4 text-left transition-colors hover:bg-[var(--surface-2)]/50"
              @click="selected = c"
            >
              <!-- 决策时钟 -->
              <div class="decision-time shrink-0 w-12 sm:w-16 pt-0.5">
                <span class="num font-mono text-sm font-bold text-[var(--ink-strong)] block">{{ hm(c) }}</span>
              </div>

              <!-- 研判正文与指令 -->
              <div class="min-w-0 flex-1 max-w-4xl">
                <p class="text-sm text-[var(--ink-1)] leading-body line-clamp-2">
                  {{ c.macro_assessment || t('dash.radar.empty') }}
                </p>

                <!-- 指令与机会 -->
                <div v-if="actionsOf(c).length" class="mt-2.5 flex flex-col gap-1.5">
                  <div
                    v-for="a in actionsOf(c)"
                    :key="a.inst + a.dir + (a.label || '')"
                    class="flex flex-wrap items-center gap-x-2 gap-y-1"
                  >
                    <span class="inline-flex items-center gap-1.5">
                      <CryptoLogo :symbol="a.inst" :size="15" />
                      <span class="num font-mono text-xs font-bold text-[var(--ink-strong)]">{{ a.inst }}</span>
                    </span>
                    <span v-if="a.label" class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-medium text-[var(--accent)] bg-[var(--accent-bg)]">{{ a.label }}</span>
                    <DirTag v-else :dir="a.dir" />
                    <ConfBadge v-if="a.conf > 0" :value="a.conf" />
                    <EntryExecutionBadge v-if="a.status" :status="a.status" />
                  </div>
                </div>
              </div>

              <!-- 右侧箭头 -->
              <div class="shrink-0 self-center text-[var(--ink-3)] transition-transform group-hover:translate-x-0.5 group-hover:text-[var(--ink-strong)]">
                <ChevronRight class="h-4 w-4" />
              </div>
            </button>
          </template>
        </div>
      </div>

      <!-- 决策审计抽屉 -->
      <RadarDrawer :cycle="selected" @close="selected = null" />
    </DataGate>
  </div>
</template>

<style scoped>
.decision-row + .decision-row { border-top: 1px solid var(--line-2); }
@media (min-width: 640px) {
  .decision-time {
    align-self: stretch;
    position: relative;
    border-right: 1px solid var(--astra-brand-line);
  }
  .decision-time::after {
    content: '';
    position: absolute;
    right: -4px;
    top: var(--sp-5);
    width: 7px;
    height: 7px;
    border-radius: var(--r-pill);
    background: var(--brand);
    box-shadow: 0 0 0 4px var(--brand-bg);
  }
}
</style>
