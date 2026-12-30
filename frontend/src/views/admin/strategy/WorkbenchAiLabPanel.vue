<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useConfirm } from '../../../composables/useConfirm';
import { useToast } from '../../../composables/useToast';
import type {
  AIAttributionJobDetail,
  AIAttributionJobSummary,
  AIAttributionLabPayload,
  ForwardAIAttributionSummary,
  ReplayPreflightPayload,
  StrategyVersion,
  WorkbenchPayload,
} from './workbenchLogic';

const props = defineProps<{
  state: WorkbenchPayload;
  chosen?: StrategyVersion;
  compareId: string;
  symbolsText: string;
  start: string;
  end: string;
  useCalibratedCosts: boolean;
  requireMark: boolean;
  isSuperadmin: boolean;
  liveForwardAi?: ForwardAIAttributionSummary | null;
}>();

const emit = defineEmits<{ evidence: [jobId: string] }>();
const { ask } = useConfirm();
const { api } = useApi();
const { t } = useI18n();
const toast = useToast();
const root = '/api/v1/admin/strategy-workbench';

const preflighting = ref(false);
const preflight = ref<ReplayPreflightPayload | null>(null);
const runningLab = ref(false);
const activeJob = ref<AIAttributionJobDetail | null>(null);
const labHistory = ref<AIAttributionJobSummary[]>([]);
const labResult = ref<AIAttributionLabPayload | null>(null);
const includeBlind = ref(true);
const includeCouncil = ref(false);
const includeBaseline = ref(false);
const repeatTrials = ref(1);

let pollTimer: ReturnType<typeof setTimeout> | null = null;
let pollToken = 0;

function stopPolling() {
  pollToken += 1;
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

let generation = 0;
onBeforeUnmount(() => { generation++; stopPolling(); });

const liveForwardAi = computed(() =>
  props.liveForwardAi?.account_key === props.state.account_scope
  && props.liveForwardAi?.strategy_version_id === props.chosen?.id
    ? props.liveForwardAi
    : null,
);

const isPureAiCandidate = computed(() => props.chosen?.mode === 'llm_portfolio_v2');
const hasCompareBaseline = computed(() => Boolean(props.compareId && props.compareId !== props.chosen?.id));

const forwardAi = computed<ForwardAIAttributionSummary | null>(
  () => props.state.shadow?.candidate_version_id === props.chosen?.id
    && props.state.shadow?.account_key === props.state.account_scope
    ? (props.state.shadow as (WorkbenchPayload['shadow'] & { forward_ai_attribution?: ForwardAIAttributionSummary | null }) | undefined)?.forward_ai_attribution || null
    : null,
);

const primaryAttr = computed(() => {
  if (!labResult.value) return null;
  return labResult.value.attributions.ai_full || Object.values(labResult.value.attributions)[0] || null;
});

async function refreshLabHistory() {
  const current = generation;
  try {
    const res = await api<{ jobs: AIAttributionJobSummary[] }>(`${root}/ai-attribution/jobs`);
    if (current !== generation) return;
    labHistory.value = (res.jobs || []).filter(
      (job) => job.account_scope === props.state.account_scope && job.request?.version_id === props.chosen?.id,
    );
  } catch {
    if (current === generation) labHistory.value = [];
  }
}

function matches(detail: AIAttributionJobDetail) {
  return detail.account_scope === props.state.account_scope
    && detail.request?.version_id === props.chosen?.id
    && (!detail.report || (detail.report.account_scope === props.state.account_scope && detail.report.version_id === props.chosen?.id));
}

async function openLabJob(jobId: string) {
  stopPolling();
  const token = pollToken;
  labResult.value = null;
  activeJob.value = null;
  runningLab.value = false;
  try {
    const detail = await api<AIAttributionJobDetail>(`${root}/ai-attribution/jobs/${encodeURIComponent(jobId)}`);
    if (token !== pollToken || !matches(detail)) return;
    activeJob.value = detail;
    if (detail.status === 'completed' && detail.report) {
      labResult.value = detail.report;
      runningLab.value = false;
    } else if (detail.status === 'running') {
      runningLab.value = true;
      schedulePoll(detail.id);
    } else {
      runningLab.value = false;
    }
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  }
}

function schedulePoll(jobId: string) {
  stopPolling();
  const token = pollToken;
  pollTimer = setTimeout(async () => {
    if (token !== pollToken) return;
    try {
      const detail = await api<AIAttributionJobDetail>(`${root}/ai-attribution/jobs/${encodeURIComponent(jobId)}`);
      if (token !== pollToken || !matches(detail)) return;
      activeJob.value = detail;
      if (detail.status === 'running') {
        schedulePoll(jobId);
      } else {
        runningLab.value = false;
        if (detail.status === 'completed' && detail.report) {
          labResult.value = detail.report;
        } else if (detail.error) {
          toast.err(t('admin.strategy.actionFailed', undefined, { msg: detail.error }));
        }
        void refreshLabHistory();
      }
    } catch (err) {
      if (token !== pollToken) return;
      runningLab.value = false;
      toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
    }
  }, 1500);
}

watch([() => props.state.account_scope, () => props.chosen?.id], () => {
  generation++;
  labHistory.value = [];
  preflighting.value = false;
  stopPolling();
  runningLab.value = false;
  activeJob.value = null;
  preflight.value = null;
  labResult.value = null;
  void refreshLabHistory();
});

onMounted(() => {
  void refreshLabHistory();
});

function parseSymbols(): string[] {
  return props.symbolsText.split(/[,\s]+/).map((s) => s.trim()).filter(Boolean);
}

const labRequest = computed(() => {
  const useBase = includeBaseline.value && hasCompareBaseline.value;
  const modes: string[] = ['ai_full'];
  if (includeBlind.value) modes.push('blind_audit');
  if (includeCouncil.value) modes.push('council');
  if (useBase) modes.push('compare_baseline');
  return {
    version_id: props.chosen?.id,
    ...(useBase ? { baseline_version_id: props.compareId } : {}),
    symbols: parseSymbols(),
    start: props.start,
    end: props.end,
    use_calibrated_costs: props.useCalibratedCosts,
    require_mark: props.requireMark,
    modes,
    repeat_trials: repeatTrials.value,
  };
});

watch([labRequest, () => props.compareId], () => { preflight.value = null; });
watch([activeJob, labResult], ([job, result]) => {
  emit('evidence', job && result && matches(job) && job.status === 'completed' ? job.id : '');
});

async function runPreflight() {
  if (!props.chosen || preflighting.value) return;
  const current = generation;
  const request = labRequest.value;
  const compare = props.compareId;
  const isLab = props.isSuperadmin && isPureAiCandidate.value;
  preflight.value = null;
  preflighting.value = true;
  try {
    const versionIds = compare && compare !== props.chosen.id ? [props.chosen.id, compare] : [props.chosen.id];
    const result = await api<ReplayPreflightPayload>(
      isLab ? `${root}/ai-attribution/preflight` : `${root}/replay/preflight`,
      {
        method: 'POST',
        body: JSON.stringify(
          isLab
            ? request
            : {
                version_ids: versionIds,
                symbols: request.symbols,
                start: request.start,
                end: request.end,
                use_calibrated_costs: request.use_calibrated_costs,
                require_mark: request.require_mark,
              },
        ),
      },
    );
    if (
      current === generation
      && request === labRequest.value
      && compare === props.compareId
      && result.account_scope === props.state.account_scope
    ) {
      preflight.value = result;
    }
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    if (current === generation) preflighting.value = false;
  }
}

async function runAttributionLab() {
  const estimate = preflight.value;
  if (!props.isSuperadmin || runningLab.value || !estimate?.ready || !estimate.budget_confirmation) return;
  const current = generation;
  const request = labRequest.value;
  const confirmed = await ask({
    title: t('admin.strategy.aiLabRunBtn'),
    desc: t('admin.strategy.aiLabBudgetConfirm', undefined, {
      calls: estimate.total_estimated_calls,
      tokens: estimate.total_estimated_tokens,
      cost: estimate.total_estimated_cost_usd,
      maxCalls: estimate.budget_limits.max_llm_calls,
      maxTokens: estimate.budget_limits.max_total_tokens,
      maxCost: estimate.budget_limits.max_cost_usd,
    }),
  });
  if (!confirmed || current !== generation || estimate !== preflight.value || request !== labRequest.value || runningLab.value) return;
  runningLab.value = true;
  activeJob.value = null;
  labResult.value = null;
  preflight.value = null;
  try {
    const job = await api<AIAttributionJobDetail>(`${root}/ai-attribution/jobs`, {
      method: 'POST',
      body: JSON.stringify({ ...request, budget_confirmation: estimate.budget_confirmation }),
    });
    if (current !== generation) return;
    if (!matches(job)) throw new Error(t('admin.strategy.reviewError'));
    activeJob.value = job;
    if (job.status === 'completed' && job.report) {
      labResult.value = job.report;
      runningLab.value = false;
      void refreshLabHistory();
    } else if (job.status === 'running') {
      schedulePoll(job.id);
      void refreshLabHistory();
    } else {
      runningLab.value = false;
      if (job.error) toast.err(t('admin.strategy.actionFailed', undefined, { msg: job.error }));
    }
  } catch (err) {
    if (current !== generation) return;
    runningLab.value = false;
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  }
}
</script>

<template>
  <section class="card ailab-panel">
    <div class="ailab-head">
      <h2>{{ t('admin.strategy.aiLabTitle') }}</h2>
      <span class="badge mono">{{ state.account_scope }}</span>
    </div>
    <p class="ailab-muted">{{ t('admin.strategy.aiLabRunHint') }}</p>

    <div class="ailab-controls">
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        :disabled="preflighting || !chosen || start >= end"
        @click="runPreflight"
      >
        {{ t('admin.strategy.aiLabPreflightBtn') }}
      </button>
      <template v-if="isSuperadmin && isPureAiCandidate">
        <label class="ailab-check">
          <input v-model="includeBlind" type="checkbox" />
          <span>{{ t('admin.strategy.aiLabIncludeBlind') }}</span>
        </label>
        <label class="ailab-check">
          <input v-model="includeCouncil" type="checkbox" />
          <span>{{ t('admin.strategy.aiLabIncludeCouncil') }}</span>
        </label>
        <label v-if="hasCompareBaseline" class="ailab-check">
          <input v-model="includeBaseline" type="checkbox" />
          <span>{{ t('admin.strategy.aiLabCompareBaseline') }}</span>
        </label>
        <label class="ailab-check">
          <span>{{ t('admin.strategy.aiLabRepeatTrials') }}</span>
          <select v-model.number="repeatTrials" class="field ailab-select" :aria-label="t('admin.strategy.aiLabRepeatTrials')">
            <option v-for="n in [1, 2, 3, 5]" :key="n" :value="n">{{ n }}x</option>
          </select>
        </label>
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="runningLab || !chosen || start >= end || !preflight?.ready || !preflight.budget_confirmation"
          @click="runAttributionLab"
        >
          {{ runningLab ? t('admin.strategy.aiLabRunningBadge', undefined, { pct: activeJob?.progress?.pct ?? activeJob?.progress_pct ?? 0 }) : t('admin.strategy.aiLabRunBtn') }}
        </button>
      </template>
    </div>

    <div v-if="labHistory.length" class="ailab-history">
      <span class="ailab-muted">{{ t('admin.strategy.aiLabHistoryLabel') }}</span>
      <button
        v-for="job in labHistory.slice(0, 6)"
        :key="job.id"
        type="button"
        class="btn btn-ghost btn-sm mono"
        :disabled="runningLab"
        @click="openLabJob(job.id)"
      >
        {{ job.id.slice(0, 8) }} · {{ job.status }}
      </button>
    </div>

    <div v-if="preflight" class="ailab-card">
      <div class="ailab-head">
        <strong>{{ preflight.data_from }} → {{ preflight.data_until_exclusive }} · {{ preflight.symbols.join(', ') }}</strong>
        <span class="badge mono" :class="preflight.ready ? 'badge-up' : 'badge-warn'">
          {{ t(preflight.ready ? 'admin.strategy.aiLabPreflightReady' : 'admin.strategy.aiLabPreflightOverBudget') }}
        </span>
      </div>
      <div class="ailab-table-wrap">
        <table class="table mono num" :aria-label="t('admin.strategy.aiLabPreflightBtn')">
          <thead>
            <tr>
              <th scope="col">Version</th>
              <th scope="col">Model</th>
              <th scope="col">Windows</th>
              <th scope="col">Est. Calls</th>
              <th scope="col">Est. Cost (USD)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="arm in preflight.arms" :key="arm.version_id + arm.name">
              <td>{{ arm.name }}</td>
              <td>
                {{ arm.model || 'active' }}
                <span v-if="arm.council_seats_count" class="badge">x{{ arm.council_seats_count }} seats</span>
              </td>
              <td>{{ arm.theoretical_windows }}</td>
              <td>{{ arm.estimated_calls_upper }}</td>
              <td>${{ arm.estimated_cost_usd }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <ul v-if="preflight.warnings.length" class="ailab-warns">
        <li v-for="(w, i) in preflight.warnings" :key="i">{{ w }}</li>
      </ul>
    </div>

    <div v-if="labResult" class="ailab-card">
      <h3>{{ t('admin.strategy.aiLabFrontierTitle') }}</h3>
      <div class="ailab-table-wrap">
        <table class="table mono num" :aria-label="t('admin.strategy.aiLabFrontierTitle')">
          <thead>
            <tr>
              <th scope="col">Arm</th>
              <th scope="col">Net PnL</th>
              <th scope="col">Gross Δ</th>
              <th scope="col">{{ t('admin.strategy.aiLabCostPair') }}</th>
              <th scope="col">Net AI Value</th>
              <th scope="col">{{ t('admin.strategy.aiLabBreakEven') }}</th>
              <th scope="col">95% CI</th>
              <th scope="col">Coverage</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in labResult.cost_efficiency_frontier" :key="row.arm">
              <td>{{ row.arm }}</td>
              <td>{{ row.arm_net_pnl_usdt ?? '—' }} U</td>
              <td>{{ row.gross_ai_delta_usdt }} U</td>
              <td>${{ row.actual_llm_cost_usd }} / {{ row.replay_equivalent_cost_usd ?? '—' }}</td>
              <td><strong>{{ row.usable ? row.net_ai_value_usdt + ' U' : t('admin.strategy.aiLabUnusable') }}</strong></td>
              <td>{{ row.usable && row.break_even_equity_usdt ? `$${row.break_even_equity_usdt}` : '—' }}</td>
              <td>{{ !row.usable ? '—' : row.ci95_significant ? 'SIG' : 'NS' }}</td>
              <td>{{ row.inference_coverage_pct == null ? '—' : row.inference_coverage_pct + '%' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <p v-if="activeJob && primaryAttr?.usable">
        {{ t('admin.strategy.reviewLab', undefined, { job: activeJob.id.slice(0, 8), net: primaryAttr.net_ai_value_usdt, cost: primaryAttr.actual_llm_cost_usd }) }}
      </p>

      <div class="ailab-grid mono num">
        <div v-if="labResult.blind_audit">
          <small>{{ t('admin.strategy.aiLabBlindFlip') }}</small>
          <div v-if="!labResult.blind_audit.compared_reviews">{{ t('admin.strategy.aiLabNoPairs') }}</div>
          <div v-else>{{ labResult.blind_audit.verdict_flip_rate_pct }}% ({{ labResult.blind_audit.verdict_flip_count }}/{{ labResult.blind_audit.compared_reviews }})</div>
          <div>Δ Return: {{ labResult.blind_audit.return_contamination_delta_pct }}%</div>
          <span v-if="labResult.blind_audit.compared_reviews" class="badge" :class="labResult.blind_audit.contamination_warning ? 'badge-down' : 'badge-up'">
            {{ labResult.blind_audit.contamination_warning ? t('admin.strategy.aiLabRisk') : t('admin.strategy.aiLabNoWarning') }}
          </span>
        </div>
        <div v-if="primaryAttr?.repeat_stability">
          <small>{{ t('admin.strategy.aiLabRepeatStability') }}</small>
          <div>Trials: {{ primaryAttr.repeat_stability.trials }}</div>
          <div>Median: {{ primaryAttr.repeat_stability.return_median_pct ?? '—' }}% · Std: {{ primaryAttr.repeat_stability.return_std_pct ?? '—' }}%</div>
        </div>
        <div v-if="primaryAttr?.cutoff_exposure?.cutoff_date">
          <small>{{ t('admin.strategy.aiLabCutoffTitle') }} ({{ primaryAttr.cutoff_exposure.cutoff_date }})</small>
          <div>In-Cutoff: {{ primaryAttr.cutoff_exposure.in_cutoff?.trades ?? 0 }} ({{ primaryAttr.cutoff_exposure.in_cutoff?.net_pnl_usdt ?? '0.00' }} U)</div>
          <div>Post-Cutoff: {{ primaryAttr.cutoff_exposure.post_cutoff?.trades ?? 0 }} ({{ primaryAttr.cutoff_exposure.post_cutoff?.net_pnl_usdt ?? '0.00' }} U)</div>
        </div>
      </div>
    </div>

    <div class="ailab-card">
      <div class="ailab-head">
        <h3>{{ t('admin.strategy.aiLabFwdLiveTitle') }}</h3>
        <span v-if="liveForwardAi" class="badge mono" :class="liveForwardAi.negative_ai_warning ? 'badge-down' : 'badge-accent'">
          Net {{ liveForwardAi.net_ai_value_usdt }} U
        </span>
      </div>
      <div v-if="liveForwardAi && (liveForwardAi.settled_tracks_count > 0 || liveForwardAi.open_tracks_count > 0 || liveForwardAi.fail_closed_error_count > 0)" class="ailab-grid mono num">
        <div>
          <small>Settled / Open</small>
          <div>{{ liveForwardAi.settled_tracks_count }} / {{ liveForwardAi.open_tracks_count }}</div>
        </div>
        <div>
          <small>Early Exit / Reduce</small>
          <div>{{ liveForwardAi.early_exit_count ?? 0 }} ({{ liveForwardAi.early_exit_net_impact_usdt ?? '0.00' }} U) / {{ liveForwardAi.reduce_count ?? 0 }} ({{ liveForwardAi.reduce_net_impact_usdt ?? '0.00' }} U)</div>
        </div>
        <div>
          <small>Gross / API Cost / Net</small>
          <div>{{ liveForwardAi.gross_ai_impact_usdt }} U / ${{ liveForwardAi.actual_llm_cost_usd }} / {{ liveForwardAi.net_ai_value_usdt }} U</div>
        </div>
        <div>
          <small>Fail-Closed Errors</small>
          <div>{{ liveForwardAi.fail_closed_error_count }} (Budget Halts: {{ liveForwardAi.budget_halted_count }})</div>
        </div>
      </div>
      <p v-else class="ailab-muted">{{ t('admin.strategy.aiLabFwdLiveEmpty') }}</p>
    </div>

    <div class="ailab-card">
      <div class="ailab-head">
        <h3>{{ t('admin.strategy.aiLabFwdShadowTitle') }}</h3>
        <span v-if="forwardAi" class="badge mono" :class="forwardAi.negative_ai_warning ? 'badge-down' : 'badge-accent'">
          Net {{ forwardAi.net_ai_value_usdt }} U
        </span>
      </div>
      <div v-if="forwardAi && (forwardAi.settled_tracks_count > 0 || forwardAi.open_tracks_count > 0 || forwardAi.fail_closed_error_count > 0)" class="ailab-grid mono num">
        <div>
          <small>Settled / Open</small>
          <div>{{ forwardAi.settled_tracks_count }} / {{ forwardAi.open_tracks_count }}</div>
        </div>
        <div>
          <small>Early Exit / Reduce</small>
          <div>{{ forwardAi.early_exit_count ?? 0 }} ({{ forwardAi.early_exit_net_impact_usdt ?? '0.00' }} U) / {{ forwardAi.reduce_count ?? 0 }} ({{ forwardAi.reduce_net_impact_usdt ?? '0.00' }} U)</div>
        </div>
        <div>
          <small>Gross / API Cost / Net</small>
          <div>{{ forwardAi.gross_ai_impact_usdt }} U / ${{ forwardAi.actual_llm_cost_usd }} / {{ forwardAi.net_ai_value_usdt }} U</div>
        </div>
        <div>
          <small>Fail-Closed Errors</small>
          <div>{{ forwardAi.fail_closed_error_count }} (Budget Halts: {{ forwardAi.budget_halted_count }})</div>
        </div>
      </div>
      <p v-else class="ailab-muted">{{ t('admin.strategy.aiLabFwdEmpty') }}</p>
    </div>
  </section>
</template>

<style scoped>
.ailab-panel { display: grid; gap: .85rem; }
.ailab-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .5rem; }
.ailab-controls { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; }
.ailab-history { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; }
.ailab-check { display: inline-flex; align-items: center; gap: .35rem; font-size: .85rem; }
.ailab-select { width: auto; min-width: 4.2rem; padding: .2rem .4rem; font-size: .8rem; }
.ailab-card { display: grid; gap: .6rem; padding: .85rem; border: 1px solid var(--ds-color-border-subtle); border-radius: var(--r-ctl); }
.ailab-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr)); gap: .75rem; }
.ailab-table-wrap { overflow-x: auto; }
.ailab-warns { margin: 0; padding-inline-start: 1.25rem; color: var(--warn); font-size: .85rem; }
.ailab-muted { margin: 0; opacity: .75; font-size: .85rem; }
</style>
