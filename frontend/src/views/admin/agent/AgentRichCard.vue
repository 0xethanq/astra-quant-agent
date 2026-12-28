<script setup lang="ts">
import { ref, watch } from 'vue';
import { verifySourceReceipt, type SourceReceipt } from './sourceReceipt';
import { Activity, AlertTriangle, BarChart3, Radio, Wallet } from 'lucide-vue-next';
import { useI18n } from '../../../composables/useI18n';
import { replayableUid, type AgentRichCardPayload } from './agentLogic';

const props = defineProps<{
  card: AgentRichCardPayload;
  executorKey?: string;
}>();

const { t } = useI18n();
const emit = defineEmits<{ stage: [payload: { label: string; prompt: string }] }>();

function stageReplay(uid: string) {
  if (replayableUid(uid)) {
    emit('stage', { label: t('admin.agent.exitReplay'), prompt: t('admin.agent.replayOne', undefined, { uid }) });
  }
}

const receipt = ref<SourceReceipt | null>(null);
const invalidReceipt = ref(false);
let attempt = 0;

function resetReceipt() {
  attempt++;
  invalidReceipt.value = false;
  receipt.value = null;
}
watch([() => props.card, () => props.executorKey], resetReceipt, { flush: 'sync' });

async function importReceipt(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  if (!file || !props.executorKey) return;
  resetReceipt();
  const current = attempt;
  try {
    if (file.size > 65536) throw new Error('Oversized receipt');
    const verified = await verifySourceReceipt(props.card, props.executorKey, await file.text());
    if (current === attempt) receipt.value = verified;
  } catch {
    if (current === attempt) invalidReceipt.value = true;
  }
}

function downloadTask(patch = false) {
  if (patch && receipt.value?.status !== 'checks_passed') return;
  const content = patch ? props.card.patch : JSON.stringify(props.card, null, 2);
  const url = URL.createObjectURL(new Blob([content], { type: patch ? 'text/plain' : 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = patch ? 'astra-reviewed.patch' : 'astra-source-task.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function fmtNum(v: any, digits = 2): string {
  const n = Number(v);
  if (v === null || v === undefined || !Number.isFinite(n)) return '—';
  return n.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: digits });
}
</script>

<template>
  <section v-if="props.card.kind === 'source_patch'" class="rc-card">
    <header class="rc-head">
      <strong>{{ t(receipt?.status === 'checks_passed' ? 'admin.agent.sourcePassed' : receipt ? 'admin.agent.sourceFailed' : 'admin.agent.draftPatch') }}</strong>
      <code>{{ String(props.card.revision).slice(0, 10) }}</code>
    </header>
    <p>{{ props.card.summary }}</p>
    <p v-if="props.card.reproduction" class="text-xs my-2 whitespace-pre-wrap break-words">{{ t('admin.agent.reproduction') }} · {{ props.card.reproduction }}</p>
    <p v-if="props.card.acceptance" class="text-xs my-2 whitespace-pre-wrap break-words">{{ t('admin.agent.acceptance') }} · {{ props.card.acceptance }}</p>
    <div v-for="path in Object.keys(props.card.files || {})" :key="path" class="mono text-xs break-all">{{ path }}</div>
    <details class="my-2">
      <summary class="cursor-pointer">{{ t('admin.agent.reviewDiff') }}</summary>
      <pre tabindex="0" class="max-h-72 overflow-auto text-xs">{{ props.card.patch }}</pre>
    </details>
    <div class="flex flex-wrap items-center gap-2">
      <button type="button" class="btn btn-sm" @click="downloadTask()">{{ t('admin.agent.downloadTask') }}</button>
      <label v-if="executorKey" class="btn btn-sm cursor-pointer focus-within:ring-2">
        {{ t('admin.agent.importReceipt') }}
        <input class="sr-only" type="file" accept=".json" @change="importReceipt" />
      </label>
      <button v-if="receipt?.status === 'checks_passed'" type="button" class="btn btn-sm btn-primary" @click="downloadTask(true)">{{ t('admin.agent.testedPatch') }}</button>
    </div>
    <p v-if="invalidReceipt" role="alert" class="text-xs my-2">{{ t('admin.agent.badReceipt') }}</p>
    <div v-if="receipt" role="status" class="text-xs my-2">
      <p>{{ receipt.checked_at }} · {{ t('admin.agent.noRelease') }}</p>
      <div v-for="(check, index) in receipt.checks" :key="index" class="py-1 break-all">
        <strong>{{ check.exit_code === 0 ? '✓' : '✗' }} {{ check.exit_code }}</strong>
        · {{ check.elapsed_ms }} ms · <code>{{ check.folder }} / {{ check.command.join(' ') }}</code>
      </div>
    </div>
    <p v-else class="text-xs mt-2">{{ t(executorKey ? 'admin.agent.receiptHint' : 'admin.agent.unboundExecutor') }}</p>
  </section>
  <section v-else-if="props.card.kind === 'source_evidence'" class="rc-card">
    <header class="rc-head">{{ t('admin.agent.references') }} · {{ String(props.card.revision).slice(0, 10) }}</header>
    <div v-for="ref in props.card.paths" :key="ref" class="mono text-xs break-all">{{ ref }}</div>
  </section>
  <section v-else-if="props.card.kind === 'exit_losses'" class="rc-card">
    <header class="rc-head">
      <strong>{{ t('admin.agent.exitEvidence') }}</strong>
      <span class="badge mono">{{ props.card.edition }} · {{ props.card.environment }}</span>
    </header>
    <div class="text-xs my-2">
      {{ t('admin.agent.sampled') }} {{ props.card.sampled }} ·
      {{ t('admin.agent.reversed') }} {{ props.card.counts?.favorable_then_loss ?? 0 }} ·
      {{ t('admin.agent.missingPeak') }} {{ props.card.counts?.missing_peak ?? 0 }}
      <span v-if="props.card.costs_flipped != null"> · {{ t('admin.agent.flipped') }} {{ props.card.costs_flipped }}</span>
    </div>
    <details v-for="entry in props.card.cases" :key="entry.market + entry.position_uid">
      <summary class="cursor-pointer mono text-xs py-1">
        {{ entry.market }} · {{ entry.net_pnl }} USDT · {{ t('admin.agent.peak') }} {{ entry.peak_r ?? '—' }} R
      </summary>
      <div class="text-xs break-all">
        {{ entry.position_uid }} · {{ t('admin.agent.idleTime') }} {{ entry.idle_s ?? '—' }} s
        · {{ t('dash.ledger.attribution.peakToExit') }} {{ entry.peak_to_exit_s ?? '—' }} s
        {{ entry.exit_causes.join(' · ') }}
        <p>{{ entry.open_px ?? '—' }} → {{ entry.close_px ?? '—' }} · {{ t('admin.agent.costDrag') }} {{ entry.cost_drag ?? '—' }} USDT · {{ t('admin.agent.slippage') }} {{ entry.exit_slippage_bps ?? '—' }} bps</p>
        <p>{{ t('admin.agent.lastStop') }} {{ entry.stop_px ?? '—' }} · {{ t(`admin.agent.stop_${entry.stop_status || 'unknown'}`) }}</p>
        <p v-if="entry.open_cycle_id || entry.strategy_version">{{ entry.open_cycle_id }} · {{ entry.strategy_version }}</p>
        <button v-if="replayableUid(entry.position_uid)" class="btn btn-sm my-1" type="button" @click="stageReplay(entry.position_uid)">{{ t('admin.agent.stageReplay') }}</button>
      </div>
    </details>
    <p class="text-xs mt-2">{{ t('admin.agent.evidenceNote') }}</p>
    <p v-if="props.card.excluded_unverified_account_rows" class="text-xs">
      {{ t('admin.agent.untagged') }} {{ props.card.excluded_unverified_account_rows }}
    </p>
  </section>
  <section v-else-if="props.card.kind === 'replay_exit_protection'" class="rc-card">
    <header class="rc-head">
      <strong>{{ t('admin.agent.exitReplay') }}</strong>
      <span class="badge mono">{{ props.card.edition }} · {{ props.card.environment }}</span>
    </header>
    <p class="text-xs">{{ props.card.source?.feed ?? '—' }} {{ props.card.source?.bar }} ·
      {{ t('admin.agent.sampled') }} {{ props.card.sampled }} · {{ t('admin.agent.unusable') }} {{ props.card.missing_pct ?? '—' }}%
    </p>
    <p class="text-xs my-2">{{ t('admin.agent.replayRule', undefined, { r: props.card.trigger_r, floor: props.card.floor_bps, cost: props.card.cost_bps }) }}</p>
    <div v-for="part in ['in_sample', 'holdout']" :key="part" class="rc-table-wrap my-2">
      <strong class="text-xs">{{ t(`admin.agent.${part}`) }} · {{ props.card[part]?.n ?? '—' }}</strong>
      <template v-if="props.card[part]">
        <table class="rc-table mono num" :aria-label="t(`admin.agent.${part}`)">
          <thead><tr><th scope="col">R</th><th scope="col">{{ t('admin.agent.netR') }}</th><th scope="col">{{ t('admin.agent.drawdownR') }}</th><th scope="col">{{ t('admin.agent.givebackR') }}</th></tr></thead>
          <tbody>
            <tr v-for="path in ['actual', 'simulated']" :key="path">
              <td>{{ t(`admin.agent.${path}`) }}</td>
              <td>{{ props.card[part][path].net_r }}</td>
              <td>{{ props.card[part][path].max_drawdown_r }}</td>
              <td>{{ props.card[part][path].giveback_r }}</td>
            </tr>
          </tbody>
        </table>
        <p class="text-xs">{{ t('admin.agent.earlyLoss') }} {{ props.card[part].early_loss_r }} R ·
          {{ t('admin.agent.costDrag') }} {{ props.card[part].cost_r }} R ·
          {{ t('admin.agent.gaps') }} {{ props.card[part].gaps }}
        </p>
      </template>
      <p v-else class="text-xs">{{ t('admin.agent.tooFew') }}</p>
    </div>
    <div v-for="(n, reason) in props.card.excluded" :key="reason" class="text-xs">
      {{ t(`admin.agent.${reason}`) }} · {{ n }}
    </div>
    <p v-if="props.card.overlap_excluded" class="text-xs">{{ t('admin.agent.overlap') }} · {{ props.card.overlap_excluded }}</p>
    <p v-if="props.card.over_budget_sources" class="text-xs">{{ t('admin.agent.overBudgetFeeds') }} · {{ props.card.over_budget_sources }}</p>
    <details v-if="props.card.examples?.length" class="text-xs mt-2">
      <summary class="cursor-pointer">{{ t('admin.agent.paired') }}</summary>
      <div v-for="row in props.card.examples" :key="row.position_uid" class="mono break-all py-1">
        {{ row.market }} · {{ row.position_uid }} · {{ row.actual_r }} → {{ row.simulated_r }} R
      </div>
    </details>
  </section>
  <section v-else-if="props.card.kind === 'inspect_model_routing'" class="rc-card">
    <header class="rc-head"><strong>{{ t('admin.agent.routing') }}</strong><span>{{ props.card.hours }} h · {{ props.card.estimated_usd ?? '—' }} USD</span></header>
    <p class="text-xs my-2 break-all">{{ t('admin.agent.tradingOrder') }}
      <span v-for="(m, i) in props.card.trading_route" :key="i">{{ i ? ' → ' : '' }}{{ m.id || '—' }} ({{ m.status }})</span>
    </p>
    <p class="text-xs break-all">Agent · {{ props.card.agent_primary || '—' }} → {{ props.card.agent_fallback || '—' }}</p>
    <div class="rc-table-wrap">
      <table v-if="props.card.usage?.length" class="rc-table mono num" :aria-label="t('admin.agent.routing')">
        <thead><tr><th scope="col">{{ t('admin.agent.routeModel') }}</th><th scope="col">{{ t('admin.agent.failedCalls') }}</th><th scope="col">Token</th><th scope="col">{{ t('admin.agent.cachedTokens') }}</th><th scope="col">USD</th></tr></thead>
        <tbody><tr v-for="row in props.card.usage" :key="row.model">
          <td>{{ row.model }}</td><td>{{ row.failed }}/{{ row.calls }}</td><td>{{ row.tokens }}</td><td>{{ row.cached }}</td><td>{{ row.estimated_usd }}</td>
        </tr></tbody>
      </table>
    </div>
    <p class="text-xs mt-2">{{ t('admin.agent.routeHint') }}</p>
  </section>
  <section v-else-if="props.card.kind === 'inspect_operations'" class="rc-card">
    <header class="rc-head"><strong>{{ t('admin.agent.opsHealth') }}</strong><span class="badge mono">{{ props.card.edition }} · {{ props.card.environment }} · {{ props.card.version }}</span></header>
    <p class="text-xs my-2 break-all">{{ t('admin.agent.liveStrategy') }} {{ props.card.active_strategy || '—' }} · {{ props.card.markets?.join(' · ') }}</p>
    <p v-if="props.card.pool_status && props.card.pool_status !== 'ok'" class="text-xs my-2">
      {{ t('admin.agent.poolFallback') }} · {{ props.card.pool_status }}
    </p>
    <p class="text-xs break-all">{{ t('admin.agent.deploymentPool') }} · {{ props.card.default_markets?.join(' · ') }}</p>
    <p class="text-xs">{{ t('admin.agent.patrolState') }} {{ props.card.patrol?.status ?? '—' }} {{ props.card.patrol?.health_score ?? '—' }}/100 · {{ t('admin.agent.guardErrors') }} {{ props.card.protection?.errors ?? '—' }}</p>
    <details class="text-xs my-2">
      <summary class="cursor-pointer">{{ t('admin.agent.jobStatus') }} · {{ props.card.jobs?.length }}</summary>
      <div v-for="job in props.card.jobs" :key="job.id">{{ job.id }} · {{ job.running ? t('admin.agent.jobActive') : job.last_status || '—' }}</div>
    </details>
    <p class="text-xs">{{ t('admin.agent.backupState') }} · {{ props.card.backup_configuration?.length }}</p>
    <div v-for="job in props.card.backup_configuration" :key="job.id" class="text-xs break-all">
      {{ job.id }} · {{ job.enabled ? (job.valid ? t('admin.agent.configValid') : t('admin.agent.configInvalid')) : t('admin.agent.jobDisabled') }}
      · {{ job.latest?.status ?? '—' }} {{ job.latest?.finished_at }}
    </div>
    <p class="text-xs mt-2">{{ t('admin.agent.notifyConfig') }}</p>
    <span v-for="(status, channel) in props.card.notifications" :key="channel" class="text-xs mr-2">{{ channel }} · {{ status }}</span>
  </section>
  <section v-else-if="props.card.kind === 'check_stable_release'" class="rc-card">
    <header class="rc-head"><strong>{{ t('admin.agent.releaseCheck') }}</strong>{{ props.card.edition }} · {{ props.card.current_version }}</header>
    <p v-if="!props.card.check_ok" class="text-xs">{{ t('admin.agent.checkFailed') }}</p>
    <p v-else class="text-xs">{{ t('admin.agent.stableVersion') }} {{ props.card.latest_version ?? '—' }} ·
      {{ t(props.card.current_withdrawn ? 'admin.agent.withdrawnVersion' : props.card.update_available ? 'admin.agent.updateFound' : 'admin.agent.noUpdate') }}
    </p>
  </section>
  <!-- 1. Account & Live Positions -->
  <section v-else-if="props.card.kind === 'account_positions'" class="rc-card">
    <header class="rc-head">
      <span class="rc-title"><Wallet :size="14" />{{ t('admin.agent.cardAccountTitle') }}</span>
      <span v-if="props.card.environment" class="badge mono">{{ String(props.card.environment).toUpperCase() }}</span>
    </header>
    <div class="rc-kpis mono num">
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardEquity') }}</span>
        <strong>${{ fmtNum(props.card.total_eq) }}</strong>
      </div>
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardAvail') }}</span>
        <strong>${{ fmtNum(props.card.avail_eq) }}</strong>
      </div>
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardMarginRatio') }}</span>
        <strong>{{ props.card.margin_ratio != null ? `${fmtNum(props.card.margin_ratio)}%` : '—' }}</strong>
      </div>
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardOpenOrders') }}</span>
        <strong>{{ props.card.pending_orders_count ?? 0 }}</strong>
      </div>
    </div>
    <div v-if="(props.card.positions || []).length" class="rc-table-wrap">
      <table class="rc-table mono num" :aria-label="t('admin.agent.cardAccountTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.agent.cardColSymbol') }}</th>
            <th scope="col">{{ t('admin.agent.cardColSide') }}</th>
            <th scope="col">{{ t('admin.agent.cardColLev') }}</th>
            <th scope="col">{{ t('admin.agent.cardColUpnl') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(pos, idx) in props.card.positions" :key="idx">
            <td>{{ pos.inst }}</td>
            <td>
              <span class="badge" :class="String(pos.side).toLowerCase().includes('short') ? 'badge-down' : 'badge-up'">
                {{ String(pos.side || '').toUpperCase() }}
              </span>
            </td>
            <td>{{ pos.leverage ?? '—' }}x</td>
            <td :class="Number(pos.upl) < 0 ? 'rc-down' : Number(pos.upl) > 0 ? 'rc-up' : ''">
              {{ Number(pos.upl) >= 0 ? '+' : '' }}{{ fmtNum(pos.upl) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else class="rc-empty">{{ t('admin.agent.cardNoPositions') }}</p>
  </section>

  <!-- 2. Strategy Health & Order Funnel -->
  <section v-else-if="props.card.kind === 'strategy_health_funnel'" class="rc-card">
    <header class="rc-head">
      <span class="rc-title">
        <AlertTriangle v-if="props.card.subtype === 'audit'" :size="14" />
        <Activity v-else :size="14" />
        {{ props.card.subtype === 'audit' ? t('admin.agent.cardAuditTitle') : t('admin.agent.cardFunnelTitle') }}
      </span>
      <span
        v-if="props.card.subtype === 'audit'"
        class="badge mono"
        :class="props.card.status === 'critical' ? 'badge-down' : props.card.status === 'warning' ? 'badge-warn' : 'badge-up'"
      >
        {{ props.card.status }}
      </span>
      <span v-else class="badge mono">{{ props.card.cycles_analyzed ?? 0 }}c</span>
    </header>

    <template v-if="props.card.subtype === 'audit'">
      <div class="rc-kpis mono num">
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardCritical') }}</span>
          <strong :class="props.card.critical_count ? 'rc-down' : ''">{{ props.card.critical_count ?? 0 }}</strong>
        </div>
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardWarning') }}</span>
          <strong :class="props.card.warning_count ? 'rc-warn' : ''">{{ props.card.warning_count ?? 0 }}</strong>
        </div>
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.inspectorOrderMode') }}</span>
          <strong>{{ props.card.order_mode || '—' }}</strong>
        </div>
      </div>
      <ul v-if="(props.card.conflicts || []).length" class="rc-list">
        <li v-for="(cf, idx) in props.card.conflicts" :key="idx" class="rc-list-row">
          <span class="badge mono" :class="cf.severity === 'critical' ? 'badge-down' : 'badge-warn'">{{ cf.severity }}</span>
          <span class="truncate">{{ cf.title }}</span>
        </li>
      </ul>
    </template>

    <template v-else>
      <div class="rc-kpis mono num">
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardSlots') }}</span>
          <strong>{{ props.card.total_slots ?? 0 }}</strong>
        </div>
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardOmitted') }}</span>
          <strong>{{ fmtNum(props.card.omitted_rate_pct) }}%</strong>
        </div>
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardBlocked') }}</span>
          <strong>{{ props.card.gate_blocked_slots ?? 0 }}</strong>
        </div>
        <div class="rc-kpi">
          <span class="rc-kpi-lbl">{{ t('admin.agent.cardSinceTrade') }}</span>
          <strong>{{ props.card.hours_since_last_trade != null ? `${fmtNum(props.card.hours_since_last_trade, 1)}h` : '—' }}</strong>
        </div>
      </div>
      <ul v-if="(props.card.gate_reasons || []).length" class="rc-list">
        <li v-for="(gr, idx) in props.card.gate_reasons" :key="idx" class="rc-list-row">
          <span class="truncate rc-reason">{{ gr.reason }}</span>
          <span class="badge mono num">{{ gr.count }}</span>
        </li>
      </ul>
    </template>
  </section>

  <!-- 3. Backtest / Replay Arm Comparison -->
  <section v-else-if="props.card.kind === 'backtest_comparison'" class="rc-card">
    <header class="rc-head">
      <span class="rc-title"><BarChart3 :size="14" />{{ t('admin.agent.cardBacktestTitle') }}</span>
      <span v-if="props.card.bars" class="badge mono num">{{ props.card.bars }} bars</span>
    </header>
    <div class="rc-table-wrap">
      <table v-if="Array.isArray(props.card.arms) && props.card.arms.length" class="rc-table mono num" :aria-label="t('admin.agent.cardBacktestTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.agent.cardColArm') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckReturn') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckMdd') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckTrades') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(arm, idx) in props.card.arms" :key="idx">
            <td>{{ arm.label }}</td>
            <td :class="Number(arm.return_pct) < 0 ? 'rc-down' : 'rc-up'">{{ fmtNum(arm.return_pct) }}%</td>
            <td>{{ fmtNum(arm.max_dd_pct) }}%</td>
            <td>{{ arm.trades ?? '—' }}</td>
          </tr>
        </tbody>
      </table>
      <table v-else class="rc-table mono num" :aria-label="t('admin.agent.cardBacktestTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.agent.cardColArm') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckReturn') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckMdd') }}</th>
            <th scope="col">{{ t('admin.agent.cardColWinRate') }}</th>
            <th scope="col">{{ t('admin.agent.proposalPrecheckTrades') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="props.card.baseline">
            <td>{{ t('admin.agent.cardBaseline') }}</td>
            <td>{{ fmtNum(props.card.baseline.return_pct) }}%</td>
            <td>{{ fmtNum(props.card.baseline.max_dd_pct) }}%</td>
            <td>{{ fmtNum(props.card.baseline.win_rate_pct) }}%</td>
            <td>{{ props.card.baseline.trades ?? '—' }}</td>
          </tr>
          <tr v-if="props.card.candidate">
            <td>{{ t('admin.agent.cardCandidate') }}</td>
            <td :class="Number(props.card.candidate.return_pct) < 0 ? 'rc-down' : 'rc-up'">{{ fmtNum(props.card.candidate.return_pct) }}%</td>
            <td>{{ fmtNum(props.card.candidate.max_dd_pct) }}%</td>
            <td>{{ fmtNum(props.card.candidate.win_rate_pct) }}%</td>
            <td>{{ props.card.candidate.trades ?? '—' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <!-- 4. Cross-Venue Shared Signal Hub -->
  <section v-else-if="props.card.kind === 'shared_signal_hub'" class="rc-card">
    <header class="rc-head">
      <span class="rc-title"><Radio :size="14" />{{ t('admin.agent.cardSignalTitle') }}</span>
      <span class="badge mono" :class="props.card.sync_status === 'synced' ? 'badge-up' : props.card.sync_status === 'paused' ? 'badge-warn' : ''">
        {{ props.card.role }} / {{ props.card.sync_status }}
      </span>
    </header>
    <div class="rc-kpis mono num">
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardSignalLag') }}</span>
        <strong>{{ props.card.signal_age_seconds != null ? `${fmtNum(props.card.signal_age_seconds, 1)}s` : '—' }}</strong>
      </div>
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardSignalFallback') }}</span>
        <strong>{{ props.card.effective_fallback || 'skip' }}</strong>
      </div>
      <div class="rc-kpi">
        <span class="rc-kpi-lbl">{{ t('admin.agent.cardSignalSaved') }}</span>
        <strong class="rc-up">${{ fmtNum(props.card.total_estimated_saved_usd, 4) }}</strong>
      </div>
    </div>
    <div v-if="(props.card.subscribers || []).length" class="rc-table-wrap">
      <table class="rc-table mono num" :aria-label="t('admin.agent.cardSignalTitle')">
        <thead>
          <tr>
            <th scope="col">{{ t('admin.agent.cardColVenue') }}</th>
            <th scope="col">{{ t('admin.agent.cardColStatus') }}</th>
            <th scope="col">{{ t('admin.agent.cardSignalLag') }}</th>
            <th scope="col">{{ t('admin.agent.cardColSkips') }}</th>
            <th scope="col">{{ t('admin.agent.cardSignalSaved') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(sub, idx) in props.card.subscribers" :key="idx">
            <td>{{ String(sub.venue || '').toUpperCase() }}</td>
            <td>
              <span class="badge" :class="sub.stale ? 'badge-down' : sub.paused ? 'badge-warn' : 'badge-up'">
                {{ sub.paused ? 'paused' : sub.stale ? 'stale' : sub.status }}
              </span>
            </td>
            <td>{{ sub.lag_seconds != null ? `${fmtNum(sub.lag_seconds, 1)}s` : '—' }}</td>
            <td>{{ sub.drift_skips_total ?? 0 }}</td>
            <td class="rc-up">${{ fmtNum(sub.estimated_saved_usd_total, 4) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.rc-card {
  border: 1px solid var(--ds-color-border-default);
  border-radius: var(--r-card);
  background-color: var(--ds-color-bg-surface-1);
  padding: var(--ds-space-3);
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
}
.rc-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.rc-title {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.rc-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(96px, 1fr));
  gap: var(--sp-3);
}
.rc-kpi {
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-inset);
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.rc-kpi-lbl {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.rc-kpi strong {
  font-size: var(--text-xs);
  color: var(--ds-color-text-primary);
}
.rc-table-wrap {
  overflow-x: auto;
}
.rc-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-4xs);
}
.rc-table th,
.rc-table td {
  padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--ds-color-border-subtle);
  text-align: left;
}
.rc-table th {
  color: var(--ds-color-text-description);
  font-weight: 500;
}
.rc-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.rc-list-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  font-size: var(--text-4xs);
  color: var(--ds-color-text-secondary);
}
.rc-reason {
  flex: 1;
  min-width: 0;
}
.rc-empty {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
}
.rc-up {
  color: var(--up);
}
.rc-down {
  color: var(--down);
}
.rc-warn {
  color: var(--warn);
}
</style>
