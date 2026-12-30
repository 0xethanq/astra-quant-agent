<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { FileSpreadsheet, RefreshCw } from 'lucide-vue-next'
import { useApi } from '../../composables/useApi'
import { useI18n } from '../../composables/useI18n'
import { useResource } from '../../composables/useResource'
import { useTimezone } from '../../composables/useTimezone'
import { fmtDateTime } from '../../utils/format'

interface PositionSummary {
  position_uid: string
  inst_id: string
  pos_side: string
  state: string
  strategy_version_id: string | null
  strategy_mode: string | null
  entry_setup_type: string | null
  open_ts_ms: number
  close_ts_ms: number | null
  duration_ms: number | null
  open_px: number | null
  close_px: number | null
  initial_sz: number | null
  close_cause: string | null
  close_reason: string | null
  gross_pnl: string | null
  net_pnl: string | null
  open_fee: string | null
  close_fee: string | null
  total_fee: string | null
  funding_fee: string | null
  cost_drag: string | null
  entry_slippage_bps: string | null
  exit_slippage_bps: string | null
  entry_wait_ms: number | null
  protection_state: string | null
  mfe_r: string | null
  mae_r: string | null
  give_back_r: string | null
  exit_efficiency_pct: string | null
}

interface QualitySummary {
  window: string
  orders: {
    total: number
    filled: number
    partial: number
    canceled: number
    rejected: number
    uncertain: number
    fill_rate_pct: string | null
    protection_verified_pct: string | null
    protection_samples: number
  }
  slippage: {
    samples: number
    avg_bps: string | null
    p95_bps: string | null
    worst_bps: string | null
  }
  fill_wait: {
    samples: number
    avg_ms: number | null
    p95_ms: number | null
    max_ms: number | null
  }
  costs: {
    closed_positions: number
    open_positions: number
    gross_pnl_usd: string | null
    open_fee_usd: string | null
    close_fee_usd: string | null
    total_fee_usd: string | null
    funding_fee_usd: string | null
    net_pnl_usd: string | null
    cost_drag_usd: string | null
    cost_to_gross_pct: string | null
    fee_samples: number
    funding_samples: number
  }
  trade_quality: {
    mfe_samples: number
    avg_mfe_r: string | null
    avg_mae_r: string | null
    avg_give_back_r: string | null
    avg_exit_efficiency_pct: string | null
  }
  by_symbol: {
    symbol: string
    orders: number
    filled: number
    avg_slippage_bps: string | null
    avg_fill_wait_ms: number | null
    total_fee_usd: string | null
    funding_usd: string | null
    net_pnl_usd: string | null
  }[]
}

interface NonFilledItem {
  cycle_id: string
  intent_id: string
  as_of_ms: number
  inst_id: string
  action: string
  outcome: string
  reject_stage: string | null
  reject_code: string | null
  reject_detail: string | null
}

interface ArchivePayload {
  venue: string
  environment: string
  window: string
  generated_ms: number
  symbols: string[]
  quality: QualitySummary
  items: PositionSummary[]
  next_before: number | null
  non_filled: NonFilledItem[]
}

interface DossierPayload {
  position: PositionSummary & {
    open_cycle_id?: string | null
    close_cycle_id?: string | null
    exit_policy?: string | null
    entry_regime?: string | null
    initial_sl_px?: number | null
    current_sl_px?: number | null
    tp1_px?: number | null
    current_tp_px?: number | null
    hwm?: number | null
    lwm?: number | null
    thesis_card?: Record<string, unknown> | string | null
  }
  open_item: {
    intent_id: string
    cycle_id: string
    action: string
    setup_type?: string | null
    regime_label?: string | null
    confidence?: number | null
    planned_entry_px?: number | null
    planned_sl_px?: number | null
    planned_tp_px?: number | null
    thesis_card?: Record<string, unknown> | string | null
  } | null
  orders: {
    client_order_id: string
    intent_kind: string
    side: string
    order_type: string
    state: string
    planned_px: number | null
    fill_px: number | null
    slippage_bps: string | null
    fill_wait_ms: number | null
    fee_usdt: string | null
    protection_state: string | null
    created_ms: number
  }[]
  risk_events: {
    at_ms: number
    reason: string
    level: string
    transition: string
    budget_pct: number
  }[]
  stages: { key: string, status: string, at_ms: number | null }[]
}

const { t } = useI18n()
const { activeTz } = useTimezone()
const { api } = useApi()
const label = (key: string) => t(`admin.trades.${key}`)
const date = (ms: number | null | undefined) => (ms ? fmtDateTime(ms, activeTz.value) : '—')

const windows = ['24h', '7d', '30d', 'all'] as const
const win = ref<(typeof windows)[number]>('7d')
const status = ref<'all' | 'open' | 'closed'>('all')
const symbol = ref('')
const pages = ref<number[]>([])
const selectedUid = ref<string>('')
const dossier = ref<DossierPayload | null>(null)
const dossierLoading = ref(false)
const dossierError = ref(false)

function archivePath() {
  const params = new URLSearchParams({ window: win.value, status: status.value })
  if (symbol.value) params.set('symbol', symbol.value)
  if (pages.value.length) params.set('before', String(pages.value.at(-1)))
  return '/api/v1/admin/trade-archive?' + params
}

const { data, loading, error, reload } = useResource<ArchivePayload>(archivePath, {
  immediate: true,
  transform: (raw: ArchivePayload) => {
    if (!raw || !Array.isArray(raw.items) || !raw.quality?.orders) {
      throw new Error(label('failed'))
    }
    return raw
  },
  onError: () => {
    data.value = undefined
    dossier.value = null
  },
})

let dossierSeq = 0
async function loadDossier(uid: string) {
  selectedUid.value = uid
  if (!uid) {
    dossier.value = null
    dossierError.value = false
    return
  }
  const req = ++dossierSeq
  dossierLoading.value = true
  dossierError.value = false
  try {
    const res = await api(`/api/v1/admin/trade-archive/${encodeURIComponent(uid)}`)
    if (req !== dossierSeq) return
    dossier.value = res as DossierPayload
  } catch {
    if (req !== dossierSeq) return
    dossier.value = null
    dossierError.value = true
  } finally {
    if (req === dossierSeq) dossierLoading.value = false
  }
}

const activeData = computed(() => (error.value ? undefined : data.value))
const activeSummary = computed(() => activeData.value?.items.find(item => item.position_uid === selectedUid.value))

watch(
  () => data.value?.items,
  (items) => {
    if (!items?.length) {
      selectedUid.value = ''
      dossier.value = null
      return
    }
    const stillExists = items.some(item => item.position_uid === selectedUid.value)
    const nextUid = stillExists ? selectedUid.value : items[0].position_uid
    if (nextUid && (nextUid !== selectedUid.value || !dossier.value)) {
      void loadDossier(nextUid)
    }
  },
)

function reset() {
  pages.value = []
  void reload()
}

defineExpose({ reset })

function paginate(cursor?: number | null) {
  if (cursor) pages.value.push(cursor)
  else pages.value.pop()
  void reload()
}

function fmtWait(ms: number | null | undefined) {
  if (ms === null || ms === undefined) return '—'
  if (ms < 1000) return `${ms} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60_000).toFixed(1)}m`
}

function fmtDuration(ms: number | null | undefined) {
  if (ms === null || ms === undefined) return '—'
  const s = Math.floor(ms / 1000)
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60].map(n => String(n).padStart(2, '0')).join(':')
}

function fmtUsd(val: string | null | undefined, signed = false) {
  if (val === null || val === undefined) return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const prefix = signed && n > 0 ? '+$' : n < 0 ? '-$' : '$'
  return prefix + val.replace(/^-/, '')
}

function fmtBps(val: string | null | undefined) {
  return val === null || val === undefined ? '—' : `${val} bps`
}

function fmtPct(val: string | null | undefined) {
  return val === null || val === undefined ? '—' : `${val}%`
}

function thesisSummary(card: Record<string, unknown> | string | null | undefined) {
  if (!card) return ''
  if (typeof card === 'string') return card
  const text = card.summary ?? card.thesis ?? card.entry
  return typeof text === 'string' ? text : ''
}

function pnlTone(val: string | null | undefined) {
  if (val === null || val === undefined) return 'neutral'
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return 'neutral'
  return n > 0 ? 'up' : 'down'
}
</script>

<template>
  <section class="archive" :aria-label="label('title')" :aria-busy="loading">
    <header class="bar">
      <div>
        <h2><FileSpreadsheet :size="18" />{{ label('title') }}</h2>
        <p class="muted">{{ label('subtitle') }}</p>
      </div>
      <span v-if="activeData" class="scope">{{ activeData.venue.toUpperCase() }} · {{ activeData.environment.toUpperCase() }}</span>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="reset">
        <RefreshCw :size="14" class="shrink-0" :class="{ 'animate-spin': loading }" />{{ t('common.refresh') }}
      </button>
    </header>

    <div class="bar filters">
      <select class="field" v-model="win" :aria-label="label('window')" :disabled="loading" @change="reset">
        <option v-for="key in windows" :key="key" :value="key">{{ label('windows.' + key) }}</option>
      </select>
      <select class="field" v-model="status" :aria-label="label('status')" :disabled="loading" @change="reset">
        <option v-for="key in ['all', 'open', 'closed']" :key="key" :value="key">{{ label(key) }}</option>
      </select>
      <select class="field" v-model="symbol" :aria-label="label('symbol')" :disabled="loading" @change="reset">
        <option value="">{{ label('allSymbols') }}</option>
        <option v-for="sym in activeData?.symbols ?? []" :key="sym" :value="sym">{{ sym }}</option>
      </select>
      <RouterLink to="/admin/system/health">{{ t('admin.health.title') }}</RouterLink>
      <RouterLink to="/admin/system/incidents">{{ t('admin.incidents.title') }}</RouterLink>
    </div>

    <p v-if="error" class="panel warning" role="alert">{{ label('failed') }}</p>
    <p v-else-if="!data" role="status" class="muted">{{ label('loading') }}</p>

    <template v-else>
      <div class="kpi-grid">
        <article class="panel">
          <h3>{{ label('cards.orders') }}</h3>
          <dl>
            <div><dt>{{ label('metrics.totalOrders') }}</dt><dd>{{ data.quality.orders.total }}</dd></div>
            <div><dt>{{ label('metrics.filled') }}</dt><dd>{{ data.quality.orders.filled }}</dd></div>
            <div><dt>{{ label('metrics.fillRate') }}</dt><dd>{{ fmtPct(data.quality.orders.fill_rate_pct) }}</dd></div>
            <div><dt>{{ label('metrics.protectionRate') }}</dt><dd>{{ fmtPct(data.quality.orders.protection_verified_pct) }}</dd></div>
          </dl>
          <p class="muted">
            {{ label('metrics.canceled') }} {{ data.quality.orders.canceled }} ·
            {{ label('metrics.rejected') }} {{ data.quality.orders.rejected }} ·
            {{ label('metrics.uncertain') }} {{ data.quality.orders.uncertain }}
          </p>
        </article>

        <article class="panel">
          <h3>{{ label('cards.slippage') }}</h3>
          <dl>
            <div><dt>{{ label('metrics.avgSlip') }}</dt><dd>{{ fmtBps(data.quality.slippage.avg_bps) }}</dd></div>
            <div><dt>{{ label('metrics.p95Slip') }}</dt><dd>{{ fmtBps(data.quality.slippage.p95_bps) }}</dd></div>
            <div><dt>{{ label('metrics.avgWait') }}</dt><dd>{{ fmtWait(data.quality.fill_wait.avg_ms) }}</dd></div>
            <div><dt>{{ label('metrics.p95Wait') }}</dt><dd>{{ fmtWait(data.quality.fill_wait.p95_ms) }}</dd></div>
          </dl>
          <p class="muted">
            {{ label('metrics.worstSlip') }} {{ fmtBps(data.quality.slippage.worst_bps) }} ·
            {{ data.quality.slippage.samples }} / {{ data.quality.fill_wait.samples }} {{ label('samples') }}
          </p>
        </article>

        <article class="panel">
          <h3>{{ label('cards.costs') }}</h3>
          <dl>
            <div><dt>{{ label('metrics.grossPnl') }}</dt><dd :data-tone="pnlTone(data.quality.costs.gross_pnl_usd)">{{ fmtUsd(data.quality.costs.gross_pnl_usd, true) }}</dd></div>
            <div><dt>{{ label('metrics.netPnl') }}</dt><dd :data-tone="pnlTone(data.quality.costs.net_pnl_usd)">{{ fmtUsd(data.quality.costs.net_pnl_usd, true) }}</dd></div>
            <div><dt>{{ label('metrics.totalFee') }}</dt><dd>{{ fmtUsd(data.quality.costs.total_fee_usd) }}</dd></div>
            <div><dt>{{ label('metrics.fundingFee') }}</dt><dd :data-tone="pnlTone(data.quality.costs.funding_fee_usd)">{{ fmtUsd(data.quality.costs.funding_fee_usd, true) }}</dd></div>
          </dl>
          <p class="muted">
            {{ label('metrics.costDrag') }} {{ fmtUsd(data.quality.costs.cost_drag_usd) }} ·
            {{ label('metrics.costToGross') }} {{ fmtPct(data.quality.costs.cost_to_gross_pct) }}
          </p>
        </article>

        <article class="panel">
          <h3>{{ label('cards.efficiency') }}</h3>
          <dl>
            <div><dt>{{ label('metrics.avgMfe') }}</dt><dd>{{ data.quality.trade_quality.avg_mfe_r ? `${data.quality.trade_quality.avg_mfe_r}R` : '—' }}</dd></div>
            <div><dt>{{ label('metrics.avgMae') }}</dt><dd>{{ data.quality.trade_quality.avg_mae_r ? `${data.quality.trade_quality.avg_mae_r}R` : '—' }}</dd></div>
            <div><dt>{{ label('metrics.avgGiveBack') }}</dt><dd>{{ data.quality.trade_quality.avg_give_back_r ? `${data.quality.trade_quality.avg_give_back_r}R` : '—' }}</dd></div>
            <div><dt>{{ label('metrics.exitEff') }}</dt><dd>{{ fmtPct(data.quality.trade_quality.avg_exit_efficiency_pct) }}</dd></div>
          </dl>
          <p class="muted">
            {{ data.quality.costs.closed_positions }} {{ label('closed') }} ·
            {{ data.quality.costs.open_positions }} {{ label('open') }} ·
            {{ data.quality.trade_quality.mfe_samples }} {{ label('samples') }}
          </p>
        </article>
      </div>

      <details v-if="data.quality.by_symbol.length" class="panel">
        <summary>{{ label('bySymbol') }} ({{ data.quality.by_symbol.length }})</summary>
        <div class="table-wrap">
          <table :aria-label="label('bySymbol')">
            <thead>
              <tr>
                <th scope="col">{{ label('symbol') }}</th>
                <th scope="col">{{ label('metrics.totalOrders') }}</th>
                <th scope="col">{{ label('metrics.filled') }}</th>
                <th scope="col">{{ label('metrics.avgSlip') }}</th>
                <th scope="col">{{ label('metrics.avgWait') }}</th>
                <th scope="col">{{ label('metrics.totalFee') }}</th>
                <th scope="col">{{ label('metrics.fundingFee') }}</th>
                <th scope="col">{{ label('metrics.netPnl') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in data.quality.by_symbol" :key="row.symbol">
                <td><b>{{ row.symbol }}</b></td>
                <td>{{ row.orders }}</td>
                <td>{{ row.filled }}</td>
                <td>{{ fmtBps(row.avg_slippage_bps) }}</td>
                <td>{{ fmtWait(row.avg_fill_wait_ms) }}</td>
                <td>{{ fmtUsd(row.total_fee_usd) }}</td>
                <td :data-tone="pnlTone(row.funding_usd)">{{ fmtUsd(row.funding_usd, true) }}</td>
                <td :data-tone="pnlTone(row.net_pnl_usd)">{{ fmtUsd(row.net_pnl_usd, true) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>

      <p v-if="!data.items.length" class="panel" role="status">
        {{ label('empty') }}
        <button v-if="pages.length" type="button" class="btn btn-ghost btn-sm" @click="reset">{{ label('reset') }}</button>
      </p>

      <div v-else class="archive-grid">
        <section class="panel list">
          <h3>{{ label('list') }}</h3>
          <button
            v-for="item in data.items"
            :key="item.position_uid"
            type="button"
            class="trade-row"
            :data-tone="pnlTone(item.net_pnl)"
            :aria-pressed="item.position_uid === selectedUid"
            :disabled="loading"
            @click="loadDossier(item.position_uid)"
          >
            <span class="bar">
              <b>{{ item.inst_id }} · {{ label('fields.' + (item.pos_side === 'short' ? 'short' : 'long')) }}</b>
              <span class="badge">{{ label(item.state === 'open' ? 'open' : 'closed') }}</span>
            </span>
            <span class="bar">
              <strong :data-tone="pnlTone(item.net_pnl)">{{ fmtUsd(item.net_pnl, true) }}</strong>
              <span class="muted">{{ fmtBps(item.entry_slippage_bps) }} · {{ fmtWait(item.entry_wait_ms) }}</span>
            </span>
            <span class="muted">{{ date(item.open_ts_ms) }} · {{ label('metrics.totalFee') }} {{ fmtUsd(item.total_fee) }}</span>
          </button>
          <div v-if="pages.length || data.next_before" class="bar">
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !pages.length" @click="paginate()">{{ label('prev') }}</button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || !data.next_before" @click="paginate(data.next_before)">{{ label('next') }}</button>
          </div>
        </section>

        <section class="panel dossier">
          <div class="bar">
            <h3>{{ label('dossier') }}</h3>
            <template v-if="dossier?.position">
              <RouterLink
                v-if="dossier.position.open_cycle_id"
                :to="{ path: '/admin/logs/decisions', query: { cycle_id: dossier.position.open_cycle_id } }"
              >{{ label('fields.cycleLink') }}</RouterLink>
              <RouterLink :to="{ path: '/admin/agent', query: { position_uid: dossier.position.position_uid } }">
                {{ label('fields.askAgent') }}
              </RouterLink>
            </template>
          </div>

          <p v-if="dossierError" class="warning" role="alert">{{ label('dossierFailed') }}</p>
          <p v-else-if="dossierLoading && !dossier" class="muted" role="status">{{ label('dossierLoading') }}</p>

          <template v-else-if="dossier">
            <div class="stage-strip" :aria-label="label('stagesTitle')">
              <span v-for="st in dossier.stages" :key="st.key" class="stage-chip" :data-stage="st.status">
                <b>{{ label('stages.' + st.key) }}</b>
                <small>{{ label('stageStatus.' + st.status) }}</small>
              </span>
            </div>

            <dl class="detail-grid">
              <div><dt>{{ label('fields.openTime') }}</dt><dd>{{ date(dossier.position.open_ts_ms) }}</dd></div>
              <div><dt>{{ label('fields.closeTime') }}</dt><dd>{{ date(dossier.position.close_ts_ms) }}</dd></div>
              <div><dt>{{ label('fields.duration') }}</dt><dd>{{ fmtDuration(dossier.position.duration_ms) }}</dd></div>
              <div><dt>{{ label('fields.openPx') }}</dt><dd>{{ dossier.position.open_px ?? '—' }}</dd></div>
              <div><dt>{{ label('fields.closePx') }}</dt><dd>{{ dossier.position.close_px ?? '—' }}</dd></div>
              <div><dt>{{ label('fields.closeCause') }}</dt><dd>{{ dossier.position.close_cause ?? '—' }}</dd></div>
              <div><dt>{{ label('metrics.grossPnl') }}</dt><dd :data-tone="pnlTone(dossier.position.gross_pnl)">{{ fmtUsd(dossier.position.gross_pnl, true) }}</dd></div>
              <div><dt>{{ label('metrics.netPnl') }}</dt><dd :data-tone="pnlTone(dossier.position.net_pnl)">{{ fmtUsd(dossier.position.net_pnl, true) }}</dd></div>
              <div><dt>{{ label('metrics.openFee') }}</dt><dd>{{ fmtUsd(dossier.position.open_fee) }}</dd></div>
              <div><dt>{{ label('metrics.closeFee') }}</dt><dd>{{ fmtUsd(dossier.position.close_fee) }}</dd></div>
              <div><dt>{{ label('metrics.fundingFee') }}</dt><dd :data-tone="pnlTone(dossier.position.funding_fee)">{{ fmtUsd(dossier.position.funding_fee, true) }}</dd></div>
              <div><dt>{{ label('metrics.costDrag') }}</dt><dd>{{ fmtUsd(dossier.position.cost_drag) }}</dd></div>
              <div><dt>{{ label('fields.slTp') }}</dt><dd>{{ dossier.position.current_sl_px ?? dossier.position.initial_sl_px ?? '—' }} / {{ dossier.position.current_tp_px ?? dossier.position.tp1_px ?? '—' }}</dd></div>
              <div><dt>{{ label('metrics.avgMfe') }} / {{ label('metrics.avgMae') }}</dt><dd>{{ dossier.position.mfe_r ?? '—' }}R / {{ dossier.position.mae_r ?? '—' }}R</dd></div>
              <div><dt>{{ label('metrics.exitEff') }}</dt><dd>{{ fmtPct(dossier.position.exit_efficiency_pct) }}</dd></div>
              <div><dt>{{ label('fields.version') }}</dt><dd>{{ dossier.position.strategy_version_id ?? '—' }}</dd></div>
              <div><dt>{{ label('fields.setup') }}</dt><dd>{{ dossier.position.entry_setup_type ?? dossier.open_item?.setup_type ?? '—' }}</dd></div>
              <div><dt>{{ label('fields.regime') }}</dt><dd>{{ dossier.position.entry_regime ?? dossier.open_item?.regime_label ?? '—' }}</dd></div>
            </dl>

            <p v-if="thesisSummary(dossier.position.thesis_card || dossier.open_item?.thesis_card)" class="thesis">
              <b>{{ label('fields.thesis') }}:</b> {{ thesisSummary(dossier.position.thesis_card || dossier.open_item?.thesis_card) }}
            </p>

            <h4>{{ label('ordersTitle') }} ({{ dossier.orders.length }})</h4>
            <p v-if="!dossier.orders.length" class="muted">{{ label('ordersEmpty') }}</p>
            <div v-else class="table-wrap">
              <table :aria-label="label('ordersTitle')">
                <thead>
                  <tr>
                    <th scope="col">{{ label('orderCols.kind') }}</th>
                    <th scope="col">{{ label('orderCols.state') }}</th>
                    <th scope="col">{{ label('orderCols.planned') }}</th>
                    <th scope="col">{{ label('orderCols.fill') }}</th>
                    <th scope="col">{{ label('orderCols.slippage') }}</th>
                    <th scope="col">{{ label('orderCols.wait') }}</th>
                    <th scope="col">{{ label('orderCols.fee') }}</th>
                    <th scope="col">{{ label('orderCols.protection') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="ord in dossier.orders" :key="ord.client_order_id">
                    <td>{{ ord.intent_kind }} · {{ ord.side }}</td>
                    <td>{{ ord.state }}</td>
                    <td>{{ ord.planned_px ?? '—' }}</td>
                    <td>{{ ord.fill_px ?? '—' }}</td>
                    <td>{{ fmtBps(ord.slippage_bps) }}</td>
                    <td>{{ fmtWait(ord.fill_wait_ms) }}</td>
                    <td>{{ fmtUsd(ord.fee_usdt) }}</td>
                    <td>{{ ord.protection_state ?? '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <h4>{{ label('riskEventsTitle') }} ({{ dossier.risk_events.length }})</h4>
            <p v-if="!dossier.risk_events.length" class="muted">{{ label('riskEventsEmpty') }}</p>
            <ul v-else class="risk-list">
              <li v-for="ev in dossier.risk_events" :key="ev.at_ms">
                <span>{{ date(ev.at_ms) }}</span> ·
                <b>{{ t(`admin.incidents.transitions.${ev.transition}`) }}</b> ·
                <span>{{ t(`admin.incidents.reasons.${ev.reason}`) }}</span>
              </li>
            </ul>
          </template>
          <p v-else-if="activeSummary" class="muted">{{ activeSummary.inst_id }}</p>
        </section>
      </div>

      <details class="panel">
        <summary>{{ label('nonFilledTitle') }} ({{ data.non_filled.length }})</summary>
        <p v-if="!data.non_filled.length" class="muted">{{ label('nonFilledEmpty') }}</p>
        <ul v-else class="risk-list">
          <li v-for="nf in data.non_filled" :key="nf.intent_id">
            <span>{{ date(nf.as_of_ms) }}</span> ·
            <b>{{ nf.inst_id }}</b> · {{ nf.action }} · {{ nf.outcome }}
            <template v-if="nf.reject_stage || nf.reject_code"> · {{ nf.reject_stage }}/{{ nf.reject_code }}</template>
            <RouterLink :to="{ path: '/admin/logs/decisions', query: { cycle_id: nf.cycle_id } }">
              {{ label('fields.cycleLink') }}
            </RouterLink>
          </li>
        </ul>
      </details>
    </template>

    <p class="muted">{{ label('note') }}</p>
  </section>
</template>

<style scoped>
.archive, .panel, .trade-row, .dossier { display: grid; gap: 12px; align-content: start; min-width: 0; }
.archive { font-size: var(--text-sm); color: var(--ds-color-text-primary); }
.bar, h2 { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.bar > :last-child { margin-inline-start: auto; }
.filters > :last-child { margin-inline-start: 0; }
h2, h3, h4, dl, dd, p, ul { margin: 0; }
h2 { font-size: var(--text-lg); }
h3 { font-size: var(--text-base); }
h4 { font-size: var(--text-sm); margin-top: 4px; }
.scope, .badge { padding: 4px 8px; border-radius: var(--r-ctl); font-size: var(--text-xs); background: var(--ds-color-bg-surface-3); }
.panel, select { border: 1px solid var(--ds-color-border-default); background: var(--ds-color-bg-surface-card); border-radius: var(--r-card); padding: 16px; }
select.field { width: auto; max-width: 100%; padding: 6px 10px; }
.kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 240px), 1fr)); gap: 12px; }
.archive-grid { display: grid; grid-template-columns: minmax(260px, 1fr) minmax(0, 2fr); gap: 16px; align-items: start; }
.trade-row { font: inherit; color: inherit; background: transparent; text-align: start; cursor: pointer; padding: 10px; gap: 6px; border-radius: var(--r-ctl); border: 1px solid var(--ds-color-border-subtle); border-inline-start: 3px solid var(--tone, var(--ds-color-border-default)); }
.trade-row:disabled { opacity: 0.4; cursor: not-allowed; }
.trade-row:hover:not(:disabled), .trade-row[aria-pressed=true] { background: var(--ds-color-bg-surface-3); }
.trade-row[aria-pressed=true] { outline: 1px solid var(--tone, var(--ds-color-border-default)); }
[data-tone=up] { --tone: var(--up); color: var(--up); }
[data-tone=down] { --tone: var(--down); color: var(--down); }
.trade-row[data-tone=up], .trade-row[data-tone=down] { color: inherit; }
dl { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 16px; }
.detail-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 150px), 1fr)); }
dt, .muted { color: var(--ds-color-text-description); font-size: var(--text-xs); }
dd { margin-top: 2px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.stage-strip { display: flex; flex-wrap: wrap; gap: 8px; }
.stage-chip { display: grid; gap: 2px; padding: 6px 10px; border-radius: var(--r-ctl); border: 1px solid var(--ds-color-border-subtle); font-size: var(--text-xs); }
.stage-chip[data-stage=recorded] { border-color: var(--up); }
.stage-chip[data-stage=warning], .stage-chip[data-stage=partial] { border-color: var(--warn); }
.stage-chip[data-stage=missing] { opacity: 0.65; }
.thesis { padding: 10px; border-radius: var(--r-ctl); background: var(--ds-color-bg-surface-3); line-height: 1.5; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: var(--text-xs); font-variant-numeric: tabular-nums; }
th, td { text-align: start; padding: 6px 8px; border-bottom: 1px solid var(--ds-color-border-subtle); white-space: nowrap; }
th { color: var(--ds-color-text-description); font-weight: 600; }
.risk-list { list-style: none; padding: 0; display: grid; gap: 6px; font-size: var(--text-xs); }
.warning { color: var(--warn); }
summary { cursor: pointer; font-weight: 600; }
@media (max-width: 820px) {
  .archive-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
