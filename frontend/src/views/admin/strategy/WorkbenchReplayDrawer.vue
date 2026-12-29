<script setup lang="ts">
import ShareLink from '../../../components/base/ShareLink.vue';
import { computed } from 'vue';
import BaseDrawer from '../../../components/base/BaseDrawer.vue';
import BaseSparkline from '../../../components/base/BaseSparkline.vue';
import { useI18n } from '../../../composables/useI18n';
import {
  extractEquitySeries,
  formatSignedNumber,
  formatSignedPct,
  replayArmKey,
  type ReplayArm,
  type ReplayAttributionPayload,
} from './workbenchLogic';

const props = defineProps<{
  open: boolean;
  title?: string;
  attribution: ReplayAttributionPayload | null;
  rawArms?: ReplayArm[];
}>();

const emit = defineEmits<{ (e: 'close'): void }>();
const { t } = useI18n();

const armCurveMap = computed<Record<string, number[]>>(() => {
  const map: Record<string, number[]> = {};
  for (const [index, arm] of (props.rawArms || []).entries()) {
    if (arm.version_id) {
      map[replayArmKey(arm, index)] = extractEquitySeries(arm.metrics?.equity_curve);
    }
  }
  return map;
});

const comp = computed(() => props.attribution?.comparison || null);
const divPoints = computed(() => comp.value?.divergence_points || []);

function fmtActionMap(map: Record<string, string> | undefined): string {
  if (!map || !Object.keys(map).length) return 'WAIT';
  return Object.entries(map).map(([k, v]) => `${k}:${v}`).join(', ');
}
</script>

<template>
  <BaseDrawer
    :open="props.open"
    width="680px"
    :title="props.title || t('admin.strategy.workbenchAttributionTitle', undefined, { id: String(props.attribution?.job_id || '').slice(0, 8) })"
    :subtitle="(props.attribution?.symbols || []).join(', ')"
    @close="emit('close')"
  >
    <div v-if="props.attribution" class="wrd-wrap">
      <ShareLink path="/admin/strategy" :query="{ tab: 'workbench', replay: String(props.attribution.job_id || '') }" />
      <section v-if="comp && Object.keys(comp).length" class="wrd-sec">
        <h4 class="wrd-sub">{{ t('admin.strategy.workbenchComparisonTitle') }}</h4>
        <div class="wrd-delta-grid mono num">
          <div>
            <span>{{ t('admin.strategy.workbenchReturnDiff') }}</span>
            <strong>{{ formatSignedPct(comp.return_diff_pct) }}</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchDrawdownDiff') }}</span>
            <strong>{{ formatSignedPct(comp.max_dd_diff_pct) }}</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchFeesDiff') }}</span>
            <strong>{{ formatSignedNumber(comp.fees_diff_usdt, 4) }} U</strong>
          </div>
          <div>
            <span>{{ t('admin.strategy.workbenchTradeCountDiff') }}</span>
            <strong>{{ formatSignedNumber(comp.trade_count_diff, 0) }}</strong>
          </div>
        </div>
      </section>

      <section v-for="(arm, index) in props.attribution.arms" :key="replayArmKey(arm, index)" class="card wrd-arm">
        <div class="wrd-arm-head">
          <div>
            <strong>{{ arm.name }}</strong>
            <span class="badge mono">{{ arm.schema_version || arm.mode || 'legacy' }}</span>
            <span v-if="props.attribution.arms.some((row) => row.news_events_enabled)">
              {{ t(arm.news_events_enabled ? 'admin.strategy.workbenchNewsOn' : 'admin.strategy.workbenchNewsOff') }}
            </span>
          </div>
          <div class="wrd-spark-wrap">
            <span class="wrd-muted">{{ t('admin.strategy.workbenchEquityCurve') }}</span>
            <BaseSparkline
              v-if="(armCurveMap[replayArmKey(arm, index)] || []).length >= 2"
              :values="armCurveMap[replayArmKey(arm, index)]"
              :width="160"
              :height="36"
            />
          </div>
        </div>

        <div class="wrd-chip-row mono">
          <span v-for="(cnt, act) in arm.action_counts" :key="act" class="badge">
            {{ act }}: {{ cnt }}
          </span>
          <span v-if="arm.news_events_enabled" class="badge">
            {{ t('admin.strategy.workbenchNewsWindows', undefined, { count: arm.decisions?.news_context_windows ?? 0 }) }}
          </span>
          <span v-if="arm.token_usage?.total_tokens" class="badge badge-accent">
            Tokens: {{ arm.token_usage.total_tokens }}
          </span>
          <span v-if="arm.cutoff_exposure?.status" class="badge" :class="arm.cutoff_exposure.status === 'post_cutoff_clean' ? 'badge-up' : 'badge-warn'">
            Cutoff: {{ arm.cutoff_exposure.status }}<template v-if="arm.cutoff_exposure.cutoff_date"> ({{ arm.cutoff_exposure.cutoff_date }})</template>
          </span>
          <span v-if="arm.trades_truncated && arm.total_trades_recorded" class="badge">
            {{ t('admin.strategy.replayFullTradeBasis', undefined, { total: arm.total_trades_recorded }) }}
          </span>
        </div>

        <div v-if="arm.inference_health && (arm.inference_health.attempted_batches || arm.inference_health.eligible_windows)" class="wrd-sec">
          <div class="wrd-arm-head">
            <h5 class="wrd-mini-head">{{ t('admin.strategy.replayInferenceHealthTitle') }}</h5>
            <span
              class="badge mono"
              :class="arm.inference_health.budget_halted || (arm.inference_health.inference_coverage_pct ?? 100) < 95 ? 'badge-down' : 'badge-up'"
            >
              {{ t('admin.strategy.replayCoverageBadge', undefined, { pct: arm.inference_health.inference_coverage_pct ?? 100 }) }}
            </span>
          </div>
          <div class="wrd-delta-grid mono num">
            <div>
              <span>Batches (OK / Fail)</span>
              <strong>{{ arm.inference_health.succeeded_batches ?? 0 }} / {{ arm.inference_health.failed_batches ?? 0 }}</strong>
            </div>
            <div>
              <span>Genuine (A / R / V)</span>
              <strong>{{ arm.inference_health.genuine_approve ?? 0 }} / {{ arm.inference_health.genuine_reduce ?? 0 }} / {{ arm.inference_health.genuine_veto ?? 0 }}</strong>
            </div>
            <div>
              <span>Fail-Closed Drops</span>
              <strong>{{ arm.inference_health.fail_closed_candidates ?? 0 }}</strong>
            </div>
            <div>
              <span>Mode / Council</span>
              <strong>
                {{ arm.inference_health.anonymization_mode || 'raw' }}
                <template v-if="arm.inference_health.council_replayed"> · {{ arm.inference_health.council_avg_seat_agreement_pct ?? '—' }}%</template>
              </strong>
            </div>
          </div>
        </div>

        <div v-if="arm.blind_audit || arm.repeat_stability" class="wrd-sec">
          <div class="wrd-delta-grid mono num">
            <div v-if="arm.blind_audit">
              <span>{{ t('admin.strategy.aiLabBlindFlip') }}</span>
              <strong>
                {{ arm.blind_audit.compared_reviews ? arm.blind_audit.verdict_flip_rate_pct + '%' : t('admin.strategy.aiLabNoPairs') }} ({{ arm.blind_audit.verdict_flip_count }}/{{ arm.blind_audit.compared_reviews }})
                · Δ {{ arm.blind_audit.return_contamination_delta_pct }}%
              </strong>
            </div>
            <div v-if="arm.repeat_stability">
              <span>{{ t('admin.strategy.replayRepeatStability') }}</span>
              <strong>
                {{ arm.repeat_stability.trials }}x · {{ arm.repeat_stability.verdict_agreement_pct ?? '—' }}% agree
                · IQR {{ arm.repeat_stability.return_iqr_pct ?? '—' }}%
              </strong>
            </div>
          </div>
        </div>

        <div v-if="arm.robustness" class="wrd-sec">
          <div class="wrd-arm-head">
            <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchRobustnessTitle') }}</h5>
            <span
              v-if="arm.robustness.activation_gate"
              class="badge mono"
              :class="arm.robustness.activation_gate.passed ? 'badge-accent' : ''"
            >
              {{ t(arm.robustness.activation_gate.passed ? 'admin.strategy.workbenchGatePass' : 'admin.strategy.workbenchGateWarn') }}
            </span>
          </div>
          <div class="wrd-delta-grid mono num">
            <div>
              <span>{{ t('admin.strategy.workbenchDsrLabel') }}</span>
              <strong>{{ ((arm.robustness.deflated_sharpe?.dsr ?? 0) * 100).toFixed(1) }}%</strong>
            </div>
            <div>
              <span>{{ t('admin.strategy.workbenchWeeklyCiLabel') }}</span>
              <strong>
                [{{ formatSignedPct(arm.robustness.weekly_bootstrap?.ci95_return_low_pct) }},
                {{ formatSignedPct(arm.robustness.weekly_bootstrap?.ci95_return_high_pct) }}]
              </strong>
            </div>
            <div>
              <span>{{ t('admin.strategy.workbenchTurnoverLabel') }}</span>
              <strong>{{ (arm.robustness.turnover_ratio ?? 0).toFixed(2) }}x</strong>
            </div>
            <div>
              <span>{{ t('admin.strategy.workbenchCostModelLabel') }}</span>
              <strong>{{ props.attribution?.cost_model?.source || arm.metrics_summary?.cost_model_source || 'default' }}</strong>
            </div>
          </div>
        </div>

        <div v-if="Object.keys(arm.playbook_breakdown || {}).length" class="wrd-table-wrap">
          <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchPlaybookBreakdown') }}</h5>
          <table class="table" :aria-label="t('admin.strategy.workbenchPlaybookBreakdown')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchPlaybookCol') }}</th>
                <th scope="col">Trades</th>
                <th scope="col">Win Rate</th>
                <th scope="col">Net PnL</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, pb) in arm.playbook_breakdown" :key="pb">
                <th scope="row" class="mono">{{ pb }}</th>
                <td class="mono num">{{ row.trades }}</td>
                <td class="mono num">{{ row.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedNumber(row.net_pnl_usdt, 2) }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="Object.keys(arm.by_symbol || {}).length" class="wrd-table-wrap">
          <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchBySymbol') }}</h5>
          <table class="table" :aria-label="t('admin.strategy.workbenchBySymbol')">
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Trades</th>
                <th scope="col">Win Rate</th>
                <th scope="col">Net PnL</th>
                <th scope="col">Fees</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, sym) in arm.by_symbol" :key="sym">
                <th scope="row" class="mono">{{ sym }}</th>
                <td class="mono num">{{ row.trades }}</td>
                <td class="mono num">{{ row.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedNumber(row.net_pnl_usdt, 2) }}</td>
                <td class="mono num">{{ row.fees_usdt }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="Object.keys(arm.by_regime || {}).length" class="wrd-table-wrap">
          <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchByRegime') }}</h5>
          <table class="table" :aria-label="t('admin.strategy.workbenchByRegime')">
            <thead>
              <tr>
                <th scope="col">Regime</th>
                <th scope="col">Trades</th>
                <th scope="col">Win Rate</th>
                <th scope="col">Net PnL</th>
                <th scope="col">Max DD</th>
                <th scope="col">Turnover</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, regime) in arm.by_regime" :key="regime">
                <th scope="row" class="mono">{{ regime }}</th>
                <td class="mono num">{{ row.trades }}</td>
                <td class="mono num">{{ row.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedNumber(row.net_pnl_usdt, 2) }}</td>
                <td class="mono num">{{ row.max_drawdown_pct ?? 0 }}%</td>
                <td class="mono num">{{ (row.turnover_ratio ?? 0).toFixed(2) }}x</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="Object.keys(arm.by_session || {}).length" class="wrd-table-wrap">
          <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchBySession') }}</h5>
          <table class="table" :aria-label="t('admin.strategy.workbenchBySession')">
            <thead>
              <tr>
                <th scope="col">Session</th>
                <th scope="col">Trades</th>
                <th scope="col">Win Rate</th>
                <th scope="col">Net PnL</th>
                <th scope="col">Max DD</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, session) in arm.by_session" :key="session">
                <th scope="row" class="mono">{{ session }}</th>
                <td class="mono num">{{ row.trades }}</td>
                <td class="mono num">{{ row.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedNumber(row.net_pnl_usdt, 2) }}</td>
                <td class="mono num">{{ row.max_drawdown_pct ?? 0 }}%</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="Object.keys(arm.by_exit_reason || {}).length" class="wrd-table-wrap">
          <h5 class="wrd-mini-head">{{ t('admin.strategy.workbenchByExitReason') }}</h5>
          <table class="table" :aria-label="t('admin.strategy.workbenchByExitReason')">
            <thead>
              <tr>
                <th scope="col">Reason</th>
                <th scope="col">Trades</th>
                <th scope="col">Win Rate</th>
                <th scope="col">Net PnL</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, reason) in arm.by_exit_reason" :key="reason">
                <th scope="row" class="mono">{{ reason }}</th>
                <td class="mono num">{{ row.trades }}</td>
                <td class="mono num">{{ row.win_rate_pct }}%</td>
                <td class="mono num">{{ formatSignedNumber(row.net_pnl_usdt, 2) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="divPoints.length" class="wrd-sec">
        <h4 class="wrd-sub">
          {{ t('admin.strategy.workbenchDivergencesTitle', undefined, { count: divPoints.length }) }}
        </h4>
        <div class="wrd-table-wrap">
          <table class="table" :aria-label="t('admin.strategy.workbenchDivergencesTitle', undefined, { count: divPoints.length })">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchDivergenceTime') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchDivergenceArm0') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchDivergenceArm1') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(pt, idx) in divPoints.slice(0, 30)" :key="idx">
                <th scope="row" class="mono num">{{ pt.as_of }}</th>
                <td class="mono">{{ fmtActionMap(pt.arm0_actions) }}</td>
                <td class="mono">{{ fmtActionMap(pt.arm1_actions) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  </BaseDrawer>
</template>

<style scoped>
.wrd-wrap,
.wrd-sec,
.wrd-arm {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
}
.wrd-arm {
  padding: var(--ds-space-3);
}
.wrd-arm-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.wrd-arm-head > div {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.wrd-delta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: var(--ds-space-2);
}
.wrd-delta-grid > div {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-2);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.wrd-delta-grid span,
.wrd-muted {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.wrd-spark-wrap {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.wrd-sub,
.wrd-mini-head {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.wrd-chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.wrd-table-wrap {
  overflow-x: auto;
}
</style>
