<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useInsights } from '../insights/useInsights';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { fmtDateTime } from '../../../utils/format';
import { changedSettings, formatSettingValue, reviewJobs, reviewMatches, reviewVerdictBadgeClass, type StrategyReview, type RecordedReview, type WorkbenchPayload } from './workbenchLogic';

const props = defineProps<{ state: WorkbenchPayload; candidate: string; labJobId?: string; recorded?: RecordedReview; canPublish?: boolean; busy?: boolean }>();
const emit = defineEmits<{ refresh: []; publish: [review: StrategyReview] }>();
const { api } = useApi();
const { t } = useI18n();
const { activeTz } = useTimezone();
const jobs = computed(() => reviewJobs(props.state.replays, props.state.account_scope, props.candidate, props.state.active_version));
const {call, label, error: evidenceError} = useInsights();
const related = ref<Array<{id:string, models:string[], calls:number}>>([]);
let request = 0;
watch([() => props.state.account_scope, () => props.candidate], () => { request++; related.value = []; });
async function evaluations(event:Event) {
  if (!(event.target as HTMLDetailsElement).open) return;
  const current = ++request;
  const data = await call('lab');
  if (current === request) related.value = data?.runs.filter((r:{state:string,versions?:string[]}) =>
    r.state === 'complete' && r.versions?.includes(props.candidate)) ?? [];
}
const selected = ref('');
const jobId = computed(() => jobs.value.find(run => run.id === selected.value)?.id || jobs.value[0]?.id || '');
const loaded = ref<StrategyReview>();
const review = computed(() => props.recorded || loaded.value);
const failed = ref(false);
const metrics = [
  ['total_return_pct', 'workbenchNet', '%'], ['max_drawdown_pct', 'workbenchDrawdown', '%'],
  ['total_trades', 'workbenchTrades', ''], ['fees_usdt', 'workbenchFees', ' USDT'],
  ['estimated_cost_usd', 'workbenchModelCost', ''],
] as const;

function handoffText(mode?: string) {
  const code = String(mode || '').trim();
  if (!code) return '—';
  const key = `admin.strategy.handoffLabel.${code}`;
  const label = t(key);
  return label === key ? code : label;
}

watch([() => props.state, () => props.candidate, jobId, () => props.labJobId], async ([state, candidate, id, labId], _, onCleanup) => {
  if (props.recorded) return;
  let current = true;
  onCleanup(() => { current = false; });
  loaded.value = undefined;
  failed.value = false;
  const query = new URLSearchParams({ candidate });
  if (id) query.set('job_id', id);
  if (labId) query.set('lab_job_id', labId);
  try {
    const result = await api<StrategyReview>(`/api/v1/admin/strategy-workbench/review?${query}`);
    if (!current) return;
    if ((result.lab_job_id || '') === (labId || '') && reviewMatches(result, state.account_scope, state.active_version, candidate, id)) loaded.value = result;
    else failed.value = true;
  } catch {
    if (current) failed.value = true;
  }
}, { immediate: true });
</script>

<template>
  <section class="review" :aria-label="t('admin.strategy.reviewTitle')" :aria-busy="!review && !failed">
    <div class="flex flex-wrap items-center gap-2">
      <h3>{{ t('admin.strategy.reviewTitle') }}</h3>
      <span v-if="review?.verdict" class="badge" :class="reviewVerdictBadgeClass(review.verdict.status)">
        {{ t(`admin.strategy.reviewVerdict.${review.verdict.status}`) }}
      </span>
      <button v-if="!recorded" :disabled="busy" class="btn btn-ghost btn-sm" type="button" @click="emit('refresh')">{{ t('common.refresh') }}</button>
    </div>
    <label v-if="!recorded && jobs.length">
      {{ t('admin.strategy.workbenchBacktest') }}
      <select :disabled="busy" class="field" :aria-label="t('admin.strategy.workbenchBacktest')" :value="jobId" @change="selected = ($event.target as HTMLSelectElement).value">
        <option v-for="run in jobs" :key="run.id" :value="run.id">
          {{ run.request.start }} → {{ run.request.end }} · {{ run.id.slice(0, 8) }}
        </option>
      </select>
    </label>
    <p v-if="failed" role="alert">{{ t('admin.strategy.reviewError') }}</p>
    <template v-else-if="review">
      <div class="pair">
        <div v-for="(version, index) in [review.baseline, review.candidate]" :key="index" class="tile">
          <small>{{ t(index ? 'admin.strategy.reviewCandidate' : 'admin.strategy.workbenchActive') }}</small>
          <template v-if="version">
            <strong>{{ version.name }} · {{ version.mode }}</strong>
            <code>{{ version.id }}</code>
            <span v-if="version.source.package_id">{{ version.source.package_id }} · {{ version.source.package_version }}</span>
            <span v-if="version.source.signature_status">{{ t('admin.strategy.reviewImported') }} · {{ t(`admin.strategy.hubSignature.${version.source.signature_status}`) }}</span>
          </template>
          <strong v-else>{{ t('admin.strategy.reviewFirst') }}</strong>
        </div>
      </div>
      <details :key="candidate" @toggle.self="evaluations">
        <summary>{{ label('reviewRuns') }}</summary>
        <p v-if="evidenceError" role="alert">{{ evidenceError }}</p>
        <p v-else-if="!related.length">{{ label('missing') }}</p>
        <RouterLink v-for="run in related" :key="run.id" class="block py-2" :to="{path:'/admin/llm',query:{lab:'1',run:run.id}}">
          {{ run.models.join(' / ') }} · {{ run.calls }} ↗
        </RouterLink>
      </details>
      <div v-if="review.handoff_preview" class="tile handoff-tile">
        <div class="flex flex-wrap items-center gap-2">
          <strong>{{ t('admin.strategy.handoffPreviewTitle') }}</strong>
          <span class="badge" :title="review.handoff_preview.position_handoff">{{ handoffText(review.handoff_preview.position_handoff) }}</span>
          <span class="badge mono" :class="review.handoff_preview.open_positions_count > 0 ? 'badge-warn' : 'badge-up'">
            {{ t('admin.strategy.handoffOpenPositions', undefined, { count: review.handoff_preview.open_positions_count }) }}
          </span>
          <span v-if="review.handoff_preview.unprotected_positions_count > 0" class="badge badge-down mono">
            {{ t('admin.strategy.handoffUnprotected', undefined, { count: review.handoff_preview.unprotected_positions_count }) }}
          </span>
        </div>
        <p class="m-0 text-xs">{{ review.handoff_preview.behavior_summary }}</p>
        <p class="m-0 text-xs opacity-80">{{ review.handoff_preview.rollback_guidance }}</p>
      </div>
      <div v-if="review.ai_lab" class="tile">
        <strong v-if="!review.ai_lab.usable">{{ t('admin.strategy.aiLabUnusable') }}</strong>
        <strong v-else>{{ t('admin.strategy.reviewLab', undefined, { job: review.ai_lab.job_id.slice(0, 8), net: review.ai_lab.net_ai_value_usdt, cost: review.ai_lab.actual_llm_cost_usd }) }}</strong>
        <span>{{ t('admin.strategy.aiLabCoverage') }} {{ review.ai_lab.inference_coverage_pct ?? '—' }}%</span>
        <span v-if="review.ai_lab.usable && review.ai_lab.paired_weekly_bootstrap_utc_95ci?.weeks">
          {{ t('admin.strategy.aiLabInterval') }}
          {{ review.ai_lab.paired_weekly_bootstrap_utc_95ci.ci95_low_usdt }} … {{ review.ai_lab.paired_weekly_bootstrap_utc_95ci.ci95_high_usdt }} USDT
        </span>
      </div>
      <ul v-if="review.gaps.length" class="gaps" role="status">
        <li v-for="gap in review.gaps" :key="gap">{{ t(`admin.strategy.reviewGaps.${gap}`) }}</li>
      </ul>
      <details v-if="review.diff" open>
        <summary>{{ t('admin.strategy.workbenchDiffFieldChanges', undefined, { count: review.diff.summary.field_changes }) }} ·
          {{ t('admin.strategy.workbenchDiffRiskChanges', undefined, { count: review.diff.summary.risk_changes }) }} ·
          {{ t('admin.strategy.workbenchDiffPromptChanges', undefined, { count: review.diff.summary.prompt_diff_lines }) }}</summary>
        <p v-if="'fields' in review.diff">{{ [...review.diff.fields, ...review.diff.risks].join(', ') || '—' }}</p>
        <div v-for="row in changedSettings(loaded?.diff?.field_diffs || [])" :key="row.field">
          <code>{{ row.field }}</code> · {{ formatSettingValue(row.before) }} → {{ formatSettingValue(row.after) }}
        </div>
        <div v-for="row in loaded?.diff?.risk_diffs || []" :key="row.key">
          <code>{{ row.key }}</code> · {{ formatSettingValue(row.before) }} → {{ formatSettingValue(row.after) }}
        </div>
      </details>
      <template v-if="review.replay">
        <div class="pair">
          <div v-for="(arm, idx) in review.replay.arms" :key="idx" class="tile">
            <strong>{{ arm.version_id === candidate ? review.candidate.name : review.baseline?.name }} · {{ arm.version_id.slice(0, 8) }}</strong>
            <small>{{ arm.news_events_enabled == null ? '—' : t(arm.news_events_enabled ? 'admin.strategy.workbenchNewsOn' : 'admin.strategy.workbenchNewsOff') }}</small>
            <div v-for="[key, label, unit] in metrics" :key="key" class="metric">
              <span>{{ t(`admin.strategy.${label}`) }}</span><b>{{ arm[key] == null ? '—' : String(arm[key]) + unit }}</b>
            </div>
            <details v-if="arm.windows.length">
              <summary>{{ t('admin.strategy.hubRolling') }} · {{ arm.windows.length }}</summary>
              <small>{{ t('admin.strategy.hubTrainReturn') }} → {{ t('admin.strategy.hubTestReturn') }} (UTC)</small>
              <div v-for="w in arm.windows" :key="w.test_start">{{ w.test_start }} · {{ w.train_pct }}% → {{ w.test_pct }}%</div>
            </details>
          </div>
        </div>
        <details>
          <summary>{{ t('admin.strategy.reviewInputs') }} · {{ review.replay.data_from }} → {{ review.replay.data_until_exclusive }} (UTC)</summary>
          <div v-for="(value, key) in review.replay.costs" :key="key">{{ key }} · {{ value ?? '—' }}</div>
          <div v-for="(hash, symbol) in review.replay.fingerprints" :key="symbol">{{ symbol }} · SHA-256 <code>{{ hash ?? '—' }}</code></div>
        </details>
      </template>
      <div v-if="review.shadow" class="tile">
        <strong>{{ t('admin.strategy.workbenchShadowTitle') }} · {{ review.shadow.cycles_evaluated }} {{ t('admin.strategy.workbenchShadowCycles') }}</strong>
        <span>{{ fmtDateTime(review.shadow.started_at_ms, activeTz) }} → {{ fmtDateTime(review.shadow.last_step_at_ms, activeTz) }}</span>
        <span>{{ t('admin.strategy.workbenchShadowReturn') }} {{ review.shadow.virtual_return_pct }}% · {{ t('admin.strategy.workbenchDrawdown') }} {{ review.shadow.max_drawdown_pct }}%</span>
        <span v-if="review.shadow.forward_ai_attribution && (review.shadow.forward_ai_attribution.settled_tracks_count > 0 || review.shadow.forward_ai_attribution.fail_closed_error_count > 0)" class="mono">
          {{ t('admin.strategy.aiLabFwdShadowTitle') }} · Net {{ review.shadow.forward_ai_attribution.net_ai_value_usdt }} U · Early Exit {{ review.shadow.forward_ai_attribution.early_exit_count ?? 0 }} · Reduce {{ review.shadow.forward_ai_attribution.reduce_count ?? 0 }} · Errors {{ review.shadow.forward_ai_attribution.fail_closed_error_count }}
        </span>
        <details>
          <summary>{{ t('admin.strategy.workbenchShadowDivergences') }} · {{ review.shadow.divergence_count }}</summary>
          <div v-for="(d, i) in review.shadow.recent_divergences" :key="i">#{{ d.cycle }} · {{ d.instId }} · Shadow {{ d.shadow_action }} / Live {{ d.live_action }}</div>
        </details>
      </div>
      <code v-if="recorded">{{ recorded.review_id }} · {{ recorded.job_id || '—' }}</code>
      <button v-if="canPublish && loaded && !recorded" class="btn btn-primary" type="button" :disabled="busy || loaded.verdict?.status === 'reject'"
        @click="emit('publish', loaded)">{{ t('admin.strategy.workbenchPublish') }}</button>
    </template>
    <p v-else role="status">{{ t('common.loading') }}</p>
  </section>
</template>

<style scoped>
.review, .tile { display: grid; min-width: 0; gap: .65rem; padding: 1rem; border: 1px solid var(--ds-color-border-subtle); border-radius: var(--r-ctl); overflow-wrap: anywhere; }
.handoff-tile { border-color: var(--warn-line); background-color: var(--warn-bg); }
.review { grid-template-columns: minmax(0, 1fr); }
.pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 17rem), 1fr)); gap: .75rem; }
.tile { align-content: start; font-variant-numeric: tabular-nums; }
.metric { display: flex; justify-content: space-between; gap: .5rem; }
.gaps { list-style: disc; padding-inline-start: 1.5rem; border-inline-start: 3px solid var(--warn); }
summary { cursor: pointer; }
select { max-width: 100%; }
</style>
