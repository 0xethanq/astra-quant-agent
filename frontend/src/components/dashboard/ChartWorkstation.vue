<script setup lang="ts">
import { chartStyles } from './chartStyles'
import { computeRiskReward, symbolPrecision } from './chartMath'
import { deriveLiveEntry, deriveLiveSide, deriveLiveStopLoss, deriveLiveTakeProfit, deriveLiveTakeProfits } from './chartLiveLevels'
import { planPriceLines, expandRangeToLevels } from './chartOverlays'
import { countdownLabel } from './chartCountdown'
import { fetchCandles } from './chartCandles'
import { mainIndicators, subIndicators, DEFAULT_ACTIVE_INDICATORS } from './chartIndicators'
import { fmtDate, fmtHM, fmtClock } from '../../utils/format';
import { ref, computed, watch, onMounted, onUnmounted, onActivated, onDeactivated, onBeforeUnmount, nextTick, useId } from 'vue'
import { lockBodyScroll, unlockBodyScroll } from '../../composables/useModalFocus'
import { usePopoverFocus } from '../../composables/usePopoverFocus'
import { useDashboardStore } from '../../stores/dashboard'
import { symOf, instIdOf } from '../../utils/instId'
import { useTheme } from '../../composables/useTheme'
import { useI18n } from '../../composables/useI18n'
import { useTimezone } from '../../composables/useTimezone'
import { demotePositiveTabIndex } from '../../utils/tabOrder'
import { APP_NAME } from '../../config/version'
import { markBootStage } from '../../utils/perf'
import { GHOST_CANDLES, loadKLineCharts } from './chartExtensions'
import type {
  Chart as KLineChartType,
  AxisCreateRangeParams,
  KLineData,
} from 'klinecharts'
import {
  Sliders,
  RefreshCw,
  Copy,
  Check,
  RotateCcw,
  Zap,
  SlidersHorizontal,
  ChevronDown,
  Maximize,
  Minimize,
} from 'lucide-vue-next'
import BaseSegmented from '../base/BaseSegmented.vue'
import CryptoLogo from './CryptoLogo.vue'

const props = defineProps<{
  symbol?: string
  initialSymbol?: string
  fill?: boolean
  chartHeight?: string
  wheelZoom?: boolean
}>()

const emit = defineEmits<{
  (e: 'select-symbol', symbol: string): void
}>()

/* 工作站全屏：自管浮层，滚动锁与重排自适应 */
const isFullscreen = ref(false)
watch(isFullscreen, (v) => {
  if (v) lockBodyScroll()
  else unlockBodyScroll()
  nextTick(() => {
    if (klineChart) {
      klineChart.resize()
      const offset = typeof window !== 'undefined' && window.innerWidth < 640 ? 75 : 95
      klineChart.setOffsetRightDistance(offset)
      klineChart.scrollToRealTime()
    }
    if (!v) {
      requestAnimationFrame(() => {
        klineChart?.resize()
      })
    }
  })
}, { flush: 'sync' })

const store = useDashboardStore()
const { theme, cvd } = useTheme()
const isDark = computed(() => theme.value === 'dark')

function legendRule(): 'always' {
  // 指标数值（VWAP、MA、VOL 等）常驻显示，满足量化操盘随时观察要求
  return 'always'
}

/* P1: resolve design-token value at render time — chart follows theme & CVD switches */
function tok(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888888'
}
const { t, isEn } = useI18n()
const { activeTz } = useTimezone()

// ==========================================
// 1. 标的池与周期切换 (动态读取系统监控池)
// ==========================================
const availableSymbols = computed(() => {
  const holdingSet = new Set<string>()
  const otherSet = new Set<string>()

  // 1. 优先提取当前持仓标的 (去重)
  if (Array.isArray(store.positions)) {
    store.positions.forEach((p: any) => {
      const sym = (p.name || symOf(p.instId))?.replace(/_+$/, '').toUpperCase()
      if (sym) holdingSet.add(sym)
    })
  }

  // 2. 优先提取挂单标的 (去重)
  if (Array.isArray(store.pendingOrders)) {
    store.pendingOrders.forEach((o: any) => {
      const sym = (o.name || symOf(o.instId))?.replace(/_+$/, '').toUpperCase()
      if (sym) holdingSet.add(sym)
    })
  }

  // 3. 提取全部监控池标的
  if (Array.isArray(store.factors)) {
    store.factors.forEach((f: any) => {
      const sym = (f.name || symOf(f.instId))?.replace(/_+$/, '').toUpperCase()
      if (sym && !holdingSet.has(sym)) {
        otherSet.add(sym)
      }
    })
  }

  // 冷启动兜底：首轮 /api/all 尚未返回时先给一个确定存在的标的（后台校验 btc_required 保证 BTC 恒在池内），
  // 不再伪造一份 6 币种清单——那会掩盖真实标的池并让扩容失效。
  if (holdingSet.size === 0 && otherSet.size === 0) {
    otherSet.add('BTC')
  }

  // 持仓/挂单标的绝对排在最前面，其余监控标的紧随其后全部保留！
  return [...Array.from(holdingSet), ...Array.from(otherSet)]
})

const periods = computed(() => [
  { id: '15m', label: t('chart.timeframe15m', '15m'), span: 15, type: 'minute' as const },
  { id: '1H', label: t('chart.timeframe1h', '1H'), span: 1, type: 'hour' as const },
  { id: '4H', label: t('chart.timeframe4h', '4H'), span: 4, type: 'hour' as const },
  { id: '1D', label: t('chart.timeframe1d', '1D'), span: 1, type: 'day' as const },
])

const currentSymbol = ref<string>('BTC')
const currentPeriod = ref<string>('1H')
const isLoading = ref<boolean>(false)
const chartLoading = ref<boolean>(true)
const chartUnavailable = ref(false)
const chartContainer = ref<HTMLElement | null>(null)

// ==========================================
// 2. 指标配置中心 (主图与副图严密区分)
// ==========================================
const showIndicatorMenu = ref<boolean>(false)
const indicatorTrigger = ref<HTMLElement | null>(null)
const indicatorPanel = ref<HTMLElement | null>(null)
usePopoverFocus(indicatorPanel, indicatorTrigger, showIndicatorMenu)
const symbolMenu = ref<boolean>(false)
const symbolMenuId = useId()
const symbolTrigger = ref<HTMLElement | null>(null)
const symbolPanel = ref<HTMLElement | null>(null)
usePopoverFocus(symbolPanel, symbolTrigger, symbolMenu)
const indicatorMenuId = useId()

/** 持仓/挂单中的币种（选币下拉的徽标） */
const holdingSet = computed(() => {
  const s = new Set<string>()
  store.positions.forEach((p: any) => { const n = symOf(String(p.name || p.instId || '')); if (n) s.add(n) })
  store.pendingOrders.forEach((o: any) => { const n = symOf(String(o.name || o.instId || '')); if (n) s.add(n) })
  return s
})
const activeIndicators = ref<Record<string, boolean>>({ ...DEFAULT_ACTIVE_INDICATORS })


// 当前标的计算
const currentInstId = computed(() => instIdOf(currentSymbol.value))
const factorItem = computed(() => {
  if (!Array.isArray(store.factors)) return undefined
  return store.factors.find(f => symOf(f.instId) === currentSymbol.value)
})

const currentAtr = computed(() => {
  const it: any = factorItem.value || {}
  const direct = Number(it.atr_1h || it.atr1h || 0)
  if (direct > 0) return direct
  // 退化路径：仅有百分比时用 价格×ATR% 还原，避免出现 $0.0
  const pct = Number(it.atr_pct || it.atr_1h_pct || 0)
  const px = Number(it.price || currentPrice.value || 0)
  if (pct > 0 && px > 0) return (px * pct) / 100
  return 0
})
// 涨跌幅：当前蜡烛价格相比其开盘价的实时变化百分比；无蜡烛时返回 null 由模板占位
const liveChangePct = computed<number | null>(() => {
  if (candles.value.length > 0) {
    const last = candles.value[candles.value.length - 1]
    if (last && last.open > 0) {
      return ((currentPrice.value - last.open) / last.open) * 100
    }
  }
  return null
})

// 实盘在手持仓与在途委托
const activePosition = computed(() => {
  if (!Array.isArray(store.positions)) return undefined
  const target = currentSymbol.value.toUpperCase()
  return store.positions.find((p) => {
    const sym = (p.name || symOf(p.instId))
    return sym === target || p.instId === currentInstId.value
  })
})
const activeOrder = computed(() => {
  if (!Array.isArray(store.pendingOrders)) return undefined
  const target = currentSymbol.value.toUpperCase()
  return store.pendingOrders.find((o) => {
    const sym = (o.name || symOf(o.inst || o.instId))
    return sym === target || o.instId === currentInstId.value
  })
})

// 真实最新价格 (纯从当前已加载的实时蜡烛最后一根获取，与K线和最新Tick 100% 同源)
const currentPrice = ref<number>(0)

// 真实开仓成本与方向（推导逻辑见 ./chartLiveLevels.ts，本处只负责读 ref 与响应式追踪）
const liveEntry = computed(() => deriveLiveEntry({
  position: activePosition.value, order: activeOrder.value, price: currentPrice.value,
}))

const liveSide = computed<'long' | 'short'>(() => deriveLiveSide({
  position: activePosition.value, order: activeOrder.value,
}))

const liveStopLoss = computed(() => deriveLiveStopLoss({
  position: activePosition.value, order: activeOrder.value,
}))

const liveTakeProfit = computed(() => deriveLiveTakeProfit({
  position: activePosition.value, order: activeOrder.value,
}))

// 分批止盈档位（TP1 + TP2）
const liveTakeProfits = computed(() => deriveLiveTakeProfits({
  position: activePosition.value,
  order: activeOrder.value,
  entry: liveEntry.value,
  side: liveSide.value,
}))

// ==========================================
// 3. 调价试算控制器 (Sim Mode)
// ==========================================
const simMode = ref<boolean>(false)
const simEntryPrice = ref<number>(0)
const simSL = ref<number>(0)
const simTP = ref<number>(0)
const copied = ref<boolean>(false)

const effectiveEntry = computed(() => simMode.value ? simEntryPrice.value : liveEntry.value)
const effectiveSL = computed(() => simMode.value ? simSL.value : liveStopLoss.value)
const effectiveTP = computed(() => simMode.value ? simTP.value : liveTakeProfit.value)

// 止盈线列表（试算模式单条，实盘分批全档位）
const effectiveTPLevels = computed(() =>
  simMode.value
    ? (simTP.value > 0
        ? [{ price: simTP.value, pct: riskRewardMetrics.value.rewardPct, label: 'TP' as const }]
        : [])
    : liveTakeProfits.value,
)

function initSimulation() {
  const px = currentPrice.value
  const atr = currentAtr.value > 0 ? currentAtr.value : px * 0.015
  simEntryPrice.value = px
  if (liveSide.value === 'long') {
    simSL.value = Math.max(0, px - atr * 2.0)
    simTP.value = px + atr * 4.4
  } else {
    simSL.value = px + atr * 2.0
    simTP.value = Math.max(0, px - atr * 4.4)
  }
}

function resetSimulation() {
  initSimulation()
  updatePriceLines()
}

// 真实数学风控测算模型
const riskRewardMetrics = computed(() => computeRiskReward({
  entry: effectiveEntry.value,
  sl: effectiveSL.value,
  tp: effectiveTP.value,
  side: liveSide.value,
  atr: currentAtr.value,
  activePosition: activePosition.value,
  // 可用权益在**调用点**读取：仍在 computed 求值期间发生，响应式追踪不变
  availEq: Number(store.account?.avail_eq || store.account?.total_eq || 0),
}))

// 价格精度自适应
function getSymbolPrecision(price: number): number {
  return symbolPrecision(price)
}

// ==========================================
// 4. KLineChart 引擎核心初始化与生命周期
// ==========================================
let klineChart: KLineChartType | null = null
let disposeKLineChart: ((el: HTMLElement) => void) | null = null
let unmounted = false
let prefetchedCandles: { key: string; promise: ReturnType<typeof fetchCandles> } | null = null
const candles = ref<Array<any>>([])
const candleCountdown = ref<string>('00:00')

// 绘制的价格线 ID 记录
let entryOverlayId: string | null = null
let slOverlayId: string | null = null
// 止盈线按数组记录以便切换标的或档位变更时批量清除
let tpOverlayIds: string[] = []

function getChartStyles(): any {
  return chartStyles(legendRule, tok)
}

// 统一根据 activeIndicators 渲染与挂载指标
function syncIndicators() {
  if (!klineChart) return

  // 1. 同步主图指标 (全部挂在 candle_pane 上，isStack = true 保证多指标自由叠加共存！)
  mainIndicators.forEach((ind) => {
    const isActive = !!activeIndicators.value[ind.key]
    const currentOnChart = klineChart?.getIndicators({ id: `main_${ind.key}` }) || []
    if (isActive) {
      if (currentOnChart.length === 0) {
        klineChart?.createIndicator(
          {
            id: `main_${ind.key}`,
            name: ind.name,
            paneId: 'candle_pane',
            calcParams: ind.defaultParams || [],
          },
          true // 必须为 true，允许多个主图指标同时叠加同屏渲染！
        )
      }
    } else {
      if (currentOnChart.length > 0) {
        klineChart?.removeIndicator({ id: `main_${ind.key}`, paneId: 'candle_pane' })
      }
    }
  })

  // 2. 同步副图指标 (创建独立 Pane)
  subIndicators.forEach((ind) => {
    const isActive = !!activeIndicators.value[ind.key]
    const currentOnChart = klineChart?.getIndicators({ id: `sub_${ind.key}` }) || []
    if (isActive) {
      if (currentOnChart.length === 0) {
        const paneId = klineChart?.createIndicator(
          {
            id: `sub_${ind.key}`,
            name: ind.name,
            calcParams: ind.defaultParams || [],
          },
          false // 独立副图 Pane
        )
        // 副图压缩到 64px，把高度还给主图（用户反馈主图太小）
        if (paneId) klineChart?.setPaneOptions({ id: paneId, height: 64, minHeight: 48 })
      }
    } else {
      if (currentOnChart.length > 0) {
        // 直接按唯一 id 移除，KLineChart 内部会自动销毁空置的 Pane！
        klineChart?.removeIndicator({ id: `sub_${ind.key}` })
      }
    }
  })
}

function toggleIndicatorKey(key: string) {
  activeIndicators.value = {
    ...activeIndicators.value,
    [key]: !activeIndicators.value[key],
  }
  nextTick(() => {
    syncIndicators()
  })
}

const activeIndicatorCount = computed(() => {
  return Object.values(activeIndicators.value).filter(Boolean).length
})

async function initChart() {
  if (!chartContainer.value || unmounted) return
  const { init: initKLineChart, dispose } = await loadKLineCharts()
  if (!chartContainer.value || unmounted) return
  disposeKLineChart = dispose
  disposeKLineChart(chartContainer.value)

  klineChart = initKLineChart(chartContainer.value, {
    locale: isEn.value ? 'en-US' : 'zh-CN',
    timezone: activeTz.value,
    styles: getChartStyles(),
    formatter: {
      // 纯纯正正的纯数字时间刻度！彻底去除“几日几日”中文，符合用户习惯！
      formatDate: ({ timestamp }) => {
        const md = fmtDate(timestamp, activeTz.value).slice(5)
        const hm = fmtHM(timestamp, activeTz.value)
        if (currentPeriod.value === '1D') {
          return md
        }
        if (currentPeriod.value === '4H') {
          return `${md} ${hm}`
        }
        return hm
      },
    },
  })

  // 库把容器设成了 tabIndex=1（正数会插队到「跳到主内容」之前），装完立刻归一化
  demotePositiveTabIndex(chartContainer.value)

  if (!klineChart) return
  ;(window as any).__klineChart = klineChart
  const rightOffset = typeof window !== 'undefined' && window.innerWidth < 640 ? 75 : 95
  klineChart.setOffsetRightDistance(rightOffset)

  // 价格轴需额外纳入持仓/挂单价格线范围（仅扩展 candle_pane，避免影响成交量量纲）
  function priceLineRange({ defaultRange }: AxisCreateRangeParams) {
    if (!(activePosition.value || activeOrder.value || simMode.value)) return defaultRange
    const levels = [
      effectiveEntry.value,
      effectiveSL.value,
      ...effectiveTPLevels.value.map((l: { price: number }) => l.price),
    ]
    return expandRangeToLevels(defaultRange, levels)
  }
  for (const yAxis of klineChart.getYAxes({ paneId: 'candle_pane' })) {
    yAxis.override({ createRange: priceLineRange })
  }

  // 默认 K 线根数设为之前的 3/4 (单根蜡烛宽度调整为 4/3，蜡烛更清晰平滑)
  klineChart.setBarSpace(10 * (4 / 3))

  // 必须显式设置默认 symbol 与 period，KLineChart 内部的 _dataLoader 才会触发加载！
  klineChart.setSymbol({
    ticker: `${currentSymbol.value}/USDT`,
    pricePrecision: 2,
    volumePrecision: 2,
  })
  const initP = periods.value.find((p) => p.id === currentPeriod.value) || { type: 'hour', span: 1 }
  klineChart.setPeriod({ type: initP.type, span: initP.span })

  // setSymbol / setPeriod also reset the loader. Only loadCandles performs I/O.
  klineChart.setDataLoader({
    getBars: ({ callback }) => callback(bars.slice(), false),
    subscribeBar: ({ callback }) => { updateBar = callback },
    unsubscribeBar: () => { updateBar = null },
  })

  // 挂载默认指标 (VOL + VWAP)
  syncIndicators()
}

// 清除并更新价格线
function updatePriceLines() {
  if (!klineChart) return

  // 1. 先移除旧的价格线 Overlay
  if (entryOverlayId) {
    klineChart.removeOverlay({ id: entryOverlayId })
    entryOverlayId = null
  }
  if (slOverlayId) {
    klineChart.removeOverlay({ id: slOverlayId })
    slOverlayId = null
  }
  for (const id of tpOverlayIds) {
    klineChart.removeOverlay({ id })
  }
  tpOverlayIds = []

  // 2. 只有在有实盘持仓、或者有挂单、或者在试算模式下，才绘制价格线！
  const entryPx = effectiveEntry.value
  const slPx = effectiveSL.value
  const hasPosOrOrder = activePosition.value || activeOrder.value || simMode.value

  const plan = planPriceLines({
    entryPx,
    slPx,
    tpLevels: effectiveTPLevels.value,
    hasPosOrOrder: !!hasPosOrOrder,
    isLong: liveSide.value === 'long',
    riskPct: riskRewardMetrics.value.riskPct,
    textColor: tok('--ink-1'),
    isEn: isEn.value,
    isLockProfit: riskRewardMetrics.value.isLockProfit,
    slDiffPct: riskRewardMetrics.value.slDiffPct,
  })

  if (plan.entry) {
    const entryRes = klineChart.createOverlay(plan.entry)
    entryOverlayId = typeof entryRes === 'string' ? entryRes : null
  }

  if (plan.sl) {
    const slRes = klineChart.createOverlay(plan.sl)
    slOverlayId = typeof slRes === 'string' ? slRes : null
  }

  // 分批止盈：每档一条独立价格线（TP1 / TP2）。
  for (const tp of plan.tps) {
    const tpRes = klineChart.createOverlay(tp)
    if (typeof tpRes === 'string') tpOverlayIds.push(tpRes)
  }
}

// 倒计时（K线收线基于 UTC 边界）
function updateCountdown() {
  const now = new Date()
  const [hr = 0, min = 0, sec = 0] = fmtClock(now, 'UTC').split(':').map(Number)
  candleCountdown.value = countdownLabel(currentPeriod.value, { hr, min, sec })
}

let bars: KLineData[] = []
let updateBar: ((bar: KLineData) => void) | null = null
let pending: AbortController | null = null
let active = false

function cancelLoad() {
  pending?.abort()
  pending = null
  isLoading.value = false
  chartLoading.value = false
}

async function loadCandles(silent = false, resetTime = false) {
  if (!active || !klineChart || (silent && pending)) return
  cancelLoad()
  const request = new AbortController()
  pending = request
  isLoading.value = !silent
  chartLoading.value = !silent && bars.length === 0
  const timeout = window.setTimeout(() => request.abort(), 15000)
  try {
    const reqKey = `${currentInstId.value}:${currentPeriod.value}`
    const prefetched = prefetchedCandles && prefetchedCandles.key === reqKey ? prefetchedCandles.promise : null
    prefetchedCandles = null
    const result = prefetched
      ? await prefetched
      : await fetchCandles(currentInstId.value, currentPeriod.value,
          (url, options) => fetch(url, { ...options, signal: request.signal }))
    if (request.signal.aborted || !klineChart) return
    const { candles: raw, klineList, lastClose } = result
    const chart = klineChart
    const existing = chart.getDataList()
    const lastTime = existing[existing.length - 1]?.timestamp
    if (!klineList.length || lastClose === null || !Number.isFinite(lastClose) ||
        (lastTime != null && klineList[klineList.length - 1].timestamp < lastTime)) {
      chartUnavailable.value = true
      return
    }
    chartUnavailable.value = false

    candles.value = raw
    currentPrice.value = lastClose
    bars = klineList
    const precision = getSymbolPrecision(lastClose)
    if (chart.getSymbol()?.pricePrecision !== precision) {
      chart.setSymbol({ ticker: currentSymbol.value + '/USDT', pricePrecision: precision, volumePrecision: 2 })
    } else if (resetTime || !updateBar || lastTime == null || bars[0].timestamp > lastTime) {
      chart.resetData()
    } else {
      // Update the current candle and any missed intervals without resetting pan or zoom.
      for (const bar of bars) {
        if (bar.timestamp >= lastTime) updateBar(bar)
      }
    }
    if (resetTime || lastTime == null) chart.scrollToRealTime()
    updatePriceLines()
    markBootStage('chart-ready')
  } catch (err) {
    if (pending === request) {
      chartUnavailable.value = true
      console.warn('Candle request failed:', err)
    }
  } finally {
    window.clearTimeout(timeout)
    if (pending === request) {
      pending = null
      isLoading.value = false
      chartLoading.value = false
    }
  }
}

function clearSeries() {
  cancelLoad()
  chartUnavailable.value = false
  bars = []
  candles.value = []
  currentPrice.value = 0
}

// 切换币种
function selectSymbol(s: string) {
  const sym = s.toUpperCase()
  if (sym === currentSymbol.value) return
  currentSymbol.value = sym
  emit('select-symbol', sym)

  // 1. 立即清除旧币种的价格线与蜡烛快照
  if (entryOverlayId) klineChart?.removeOverlay({ id: entryOverlayId })
  if (slOverlayId) klineChart?.removeOverlay({ id: slOverlayId })
  for (const id of tpOverlayIds) klineChart?.removeOverlay({ id })
  entryOverlayId = null
  slOverlayId = null
  tpOverlayIds = []
  simMode.value = false
  clearSeries()
  klineChart?.setSymbol({ ticker: sym + '/USDT', pricePrecision: 2, volumePrecision: 2 })
  loadCandles(false, true)
}

// 切换周期
function selectPeriod(p: any) {
  if (p.id === currentPeriod.value) return
  currentPeriod.value = p.id
  clearSeries()
  updateCountdown()
  klineChart?.setPeriod({ type: p.type, span: p.span })
  loadCandles(false, true)
}

function copySimulationSummary() {
  const text = t('dash.matrix.chart.sim.copySummary', undefined, {
    sym: currentSymbol.value,
    entry: effectiveEntry.value,
    sl: effectiveSL.value,
    tp: effectiveTP.value,
    rr: riskRewardMetrics.value.rrRatio.toFixed(2),
  })
  navigator.clipboard.writeText(text).then(() => {
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 2000)
  })
}

// 监听主题与外部持仓变化
watch([isDark, cvd], () => {
  klineChart?.setStyles(getChartStyles())
})

watch(activeTz, (tz) => {
  klineChart?.setTimezone(tz)
})

watch(isEn, (en) => {
  klineChart?.setLocale(en ? 'en-US' : 'zh-CN')
})

/* re-apply legend rule only when crossing the mobile breakpoint (cheap) */
let lastMobile = typeof window !== 'undefined' && window.innerWidth < 640
function onLegendBreakpoint() {
  const m = window.innerWidth < 640
  if (m !== lastMobile) {
    lastMobile = m
    klineChart?.setStyles(getChartStyles())
    if (klineChart) {
      klineChart.setOffsetRightDistance(m ? 75 : 95)
    }
  }
}
onMounted(() => window.addEventListener('resize', onLegendBreakpoint))
onUnmounted(() => window.removeEventListener('resize', onLegendBreakpoint))

watch(() => props.symbol, (newSym) => {
  if (newSym && newSym.toUpperCase() !== currentSymbol.value) {
    selectSymbol(newSym)
  }
})

watch([() => activePosition.value, () => activeOrder.value], () => {
  updatePriceLines()
})

defineExpose({
  selectSymbol,
})

let timer: ReturnType<typeof setInterval>
let countdownTimer: ReturnType<typeof setInterval>
let resizeObserver: ResizeObserver | null = null
let gestureBoundEl: HTMLElement | null = null
let touchStartX = 0
let touchStartY = 0
let touchAxis: 'x' | 'y' | null = null

/* 标准页面模式下，纵向滚轮/竖滑优先交给浏览器滚动页面，避免被 70% 宽画布劫持为缩放；
   按住 Ctrl / Cmd（或触控板双指捏合）、全屏与聚焦模式下保留原生滚轮缩放。 */
function handleChartWheel(e: WheelEvent) {
  if (isFullscreen.value || props.wheelZoom || e.ctrlKey || e.metaKey) return
  if (Math.abs(e.deltaY) >= Math.abs(e.deltaX)) {
    e.stopImmediatePropagation()
  }
}

function handleChartTouchStart(e: TouchEvent) {
  if (e.touches.length !== 1) {
    touchAxis = null
    return
  }
  touchStartX = e.touches[0].clientX
  touchStartY = e.touches[0].clientY
  touchAxis = null
}

function handleChartTouchMove(e: TouchEvent) {
  if (isFullscreen.value || props.wheelZoom || e.touches.length !== 1) return
  const dx = Math.abs(e.touches[0].clientX - touchStartX)
  const dy = Math.abs(e.touches[0].clientY - touchStartY)
  if (!touchAxis && (dx > 6 || dy > 6)) {
    touchAxis = dy >= dx ? 'y' : 'x'
  }
  if (touchAxis === 'y') {
    e.stopImmediatePropagation()
  }
}

function handleChartTouchEnd() {
  touchAxis = null
}

function handleClickOutside(e: MouseEvent) {
  const target = e.target as HTMLElement
  if (!target.closest('.indicator-dropdown-container')) {
    showIndicatorMenu.value = false
    symbolMenu.value = false
  }
}

// Escape closes the open menu before leaving fullscreen.
function handleKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape') return
  if (!showIndicatorMenu.value && !symbolMenu.value) {
    isFullscreen.value = false
    return
  }
  showIndicatorMenu.value = false
  symbolMenu.value = false
}

function handleChartVisibility() {
  if (active && !document.hidden) {
    loadCandles(true, false)
  }
}

onMounted(() => {
  unmounted = false
  const initSym = props.initialSymbol || props.symbol
  if (initSym) currentSymbol.value = initSym.toUpperCase()
  emit('select-symbol', currentSymbol.value)
  if (chartContainer.value) {
    gestureBoundEl = chartContainer.value
    gestureBoundEl.addEventListener('wheel', handleChartWheel, { capture: true, passive: true })
    gestureBoundEl.addEventListener('touchstart', handleChartTouchStart, { capture: true, passive: true })
    gestureBoundEl.addEventListener('touchmove', handleChartTouchMove, { capture: true, passive: true })
    gestureBoundEl.addEventListener('touchend', handleChartTouchEnd, { capture: true, passive: true })
    gestureBoundEl.addEventListener('touchcancel', handleChartTouchEnd, { capture: true, passive: true })
  }
  // 并行预取首屏 K 线数据与 klinecharts 引擎，骨架立即渲染零白屏
  chartLoading.value = true
  const reqKey = `${currentInstId.value}:${currentPeriod.value}`
  prefetchedCandles = {
    key: reqKey,
    promise: fetchCandles(currentInstId.value, currentPeriod.value, (url, options) => fetch(url, options)),
  }
  void initChart().then(() => {
    if (!unmounted && klineChart) resumeChart()
  })
})

function resumeChart() {
  if (active || !klineChart) return
  active = true
  const sym = props.initialSymbol || props.symbol
  if (sym && currentSymbol.value !== sym.toUpperCase()) selectSymbol(sym)
  else void loadCandles(bars.length > 0)
  updateCountdown()
  document.addEventListener('click', handleClickOutside)
  document.addEventListener('keydown', handleKeydown)
  document.addEventListener('visibilitychange', handleChartVisibility)
  timer = setInterval(handleChartVisibility, 3000)
  countdownTimer = setInterval(updateCountdown, 1000)
  if (chartContainer.value && typeof ResizeObserver !== 'undefined') {
    resizeObserver ??= new ResizeObserver(([entry]) => {
      if (active && entry.contentRect.width && entry.contentRect.height) klineChart?.resize()
    })
    resizeObserver.observe(chartContainer.value)
  }
}

function pauseChart() {
  active = false
  isFullscreen.value = false
  symbolMenu.value = false
  showIndicatorMenu.value = false
  cancelLoad()
  resizeObserver?.disconnect()
  document.removeEventListener('click', handleClickOutside)
  document.removeEventListener('keydown', handleKeydown)
  document.removeEventListener('visibilitychange', handleChartVisibility)
  clearInterval(timer)
  clearInterval(countdownTimer)
}

onActivated(resumeChart)
onDeactivated(pauseChart)
onBeforeUnmount(() => {
  unmounted = true
  prefetchedCandles = null
  pauseChart()
  if (gestureBoundEl) {
    gestureBoundEl.removeEventListener('wheel', handleChartWheel, true)
    gestureBoundEl.removeEventListener('touchstart', handleChartTouchStart, true)
    gestureBoundEl.removeEventListener('touchmove', handleChartTouchMove, true)
    gestureBoundEl.removeEventListener('touchend', handleChartTouchEnd, true)
    gestureBoundEl.removeEventListener('touchcancel', handleChartTouchEnd, true)
    gestureBoundEl = null
  }
  if (chartContainer.value && disposeKLineChart) disposeKLineChart(chartContainer.value)
  if ((window as any).__klineChart === klineChart) delete (window as any).__klineChart
  klineChart = null
})
</script>


<template>
  <div
    class="select-none"
    :class="[
      isFullscreen ? 'fixed inset-0 z-[100] !bg-[var(--surface-0,#0a0a0b)] !bg-none rounded-none flex flex-col' : 'dsh-card',
      fill ? 'flex-1 h-full flex flex-col min-h-0' : '',
    ]"
  >
    <!-- 工具条：单行舒展排布，去除多余边框与折行拥挤 -->
    <header
      class="dsh-card-header chart-toolbar flex flex-wrap items-center justify-between gap-x-2 gap-y-2"
    >
      <div class="flex items-center gap-1.5 sm:gap-2.5 flex-wrap">
        <!-- 选币下拉 -->
        <div class="indicator-dropdown-container relative">
          <button type="button"
            ref="symbolTrigger"
            class="flex h-8 cursor-pointer items-center gap-1.5 rounded border-0 bg-[var(--surface-2)] px-1.5 sm:px-3 transition-colors hover:bg-[var(--surface-3)]"
            :aria-expanded="symbolMenu"
            aria-haspopup="listbox"
            :aria-controls="symbolMenu ? symbolMenuId : undefined"
            @click="symbolMenu = !symbolMenu"
          >
            <CryptoLogo :symbol="currentSymbol" :size="16" eager />
            <span class="text-xs font-bold" style="color: var(--ink-strong)">{{ currentSymbol }}</span>
            <span class="text-3xs" style="color: var(--ink-3)">/USDT</span>
            <ChevronDown class="h-3 w-3 transition-transform" :class="symbolMenu && 'rotate-180'" style="color: var(--ink-2)" />
          </button>
          <Transition name="pop">
            <div
              v-if="symbolMenu"
              :id="symbolMenuId"
              ref="symbolPanel"
              tabindex="-1"
              role="listbox"
              :aria-label="t('dash.matrix.chart.perp')"
              class="outline-none float-panel absolute left-0 top-8 z-[var(--z-float)] max-h-80 w-56 overflow-y-auto p-1.5"
            >
              <button type="button"
                v-for="sym in availableSymbols"
                :key="sym"
                class="flex w-full cursor-pointer items-center justify-between rounded px-2 py-1.5 text-left text-xs transition-colors hover:bg-[var(--surface-1)]"
                :style="sym === currentSymbol ? { color: 'var(--accent)', fontWeight: 600 } : { color: 'var(--ink-1)' }"
                @click="selectSymbol(sym); symbolMenu = false"
              >
                <div class="flex items-center gap-2">
                  <CryptoLogo :symbol="sym" :size="16" />
                  <span class="num font-mono">{{ sym }}</span>
                </div>
                <span v-if="holdingSet.has(sym)" class="badge badge-accent !h-4 !px-1 !text-4xs">{{ t('dash.matrix.chart.holding') }}</span>
              </button>
            </div>
          </Transition>
        </div>

        <!-- 现价 / 涨跌 / ATR -->
        <span class="num font-mono text-base sm:text-lg font-bold tracking-tight" style="color: var(--ink-strong)">
          {{ candles.length ? currentPrice.toFixed(getSymbolPrecision(currentPrice)) : '—' }}
        </span>
        <span class="num font-mono text-xs font-semibold"
              :class="liveChangePct === null ? '' : (liveChangePct >= 0 ? 'up' : 'down')">
          <template v-if="liveChangePct === null">--</template>
          <template v-else>{{ liveChangePct >= 0 ? '+' : '' }}{{ liveChangePct.toFixed(2) }}%</template>
        </span>
        <span class="t-faint num font-mono hidden text-3xs 2xl:inline">1H ATR {{ currentAtr >= 100 ? '$' + currentAtr.toFixed(1) : (currentAtr * 100).toFixed(2) + '%' }}</span>
      </div>

      <!-- 右侧动作按钮（全屏与刷新）：在窄屏保持在第 1 行右侧，在宽屏并入末端 -->
      <div class="flex items-center gap-1 md:hidden ms-auto">
        <button type="button" class="btn btn-quiet btn-icon btn-sm" :title="t('common.refresh')" @click="loadCandles(false, true)">
          <RefreshCw :class="isLoading && 'animate-spin shrink-0'" />
        </button>
        <button type="button"
          class="btn btn-sm cursor-pointer"
          :class="isFullscreen ? 'btn-primary px-2.5 font-semibold text-xs gap-1 shadow-sm' : 'btn-quiet btn-icon'"
          :title="isFullscreen ? t('dash.matrix.chart.exitFullscreen') : t('dash.matrix.chart.fullscreen')"
          :aria-label="isFullscreen ? t('dash.matrix.chart.exitFullscreen') : t('dash.matrix.chart.fullscreen')"
          @click="isFullscreen = !isFullscreen"
        >
          <Minimize v-if="isFullscreen" class="h-3.5 w-3.5" />
          <span v-if="isFullscreen">{{ t('dash.matrix.chart.exitFullscreen') }}</span>
          <Maximize v-else class="h-3.5 w-3.5" />
        </button>
      </div>

      <!-- 周期、指标与试算组：宽屏单行居右，窄屏整齐铺于第 2 行 -->
      <div class="flex flex-wrap items-center gap-1.5 max-md:w-full max-md:justify-between">
        <span class="mr-1.5 hidden 2xl:inline-flex items-center gap-1 text-3xs font-mono text-[var(--ink-3)]">
          <span>{{ t('dash.matrix.chart.barCloseIn') }}</span>
          <b class="num font-mono text-[var(--ink-2)]">{{ candleCountdown }}</b>
        </span>

        <BaseSegmented
          :model-value="currentPeriod"
          :label="t('dash.matrix.chart.tf')"
          :options="periods.map((p) => ({ value: p.id, label: p.label }))"
          @update:model-value="(id: any) => selectPeriod(periods.find((p) => p.id === id))"
        />

        <div class="flex items-center gap-1">
          <!-- 指标菜单 -->
          <div class="indicator-dropdown-container relative">
            <button type="button"
              ref="indicatorTrigger"
              :aria-label="t('dash.matrix.chart.indicators')"
              class="btn btn-sm"
              :class="showIndicatorMenu || activeIndicatorCount > 0 ? 'bg-[var(--accent-bg)] text-[var(--accent)] border-0' : 'btn-quiet'"
              :aria-expanded="showIndicatorMenu"
              aria-haspopup="dialog"
              :aria-controls="showIndicatorMenu ? indicatorMenuId : undefined"
              @click="showIndicatorMenu = !showIndicatorMenu"
            >
              <SlidersHorizontal />
              <span class="hidden sm:inline">{{ t('dash.matrix.chart.indicators') }}</span>
              <span v-if="activeIndicatorCount > 0" class="num">{{ activeIndicatorCount }}</span>
              <ChevronDown class="h-3 w-3 transition-transform" :class="showIndicatorMenu && 'rotate-180'" />
            </button>
            <Transition name="pop">
              <div v-if="showIndicatorMenu" :id="indicatorMenuId" ref="indicatorPanel" tabindex="-1" role="dialog" :aria-label="t('dash.matrix.chart.indicators')" class="outline-none float-panel absolute right-0 top-9 z-[var(--z-float)] max-h-[65vh] w-72 overflow-y-auto p-3 max-md:fixed max-md:inset-x-2 max-md:top-auto max-md:bottom-2 max-md:w-auto max-md:max-h-[70vh]">
                <p class="t-label mb-1.5">{{ t('dash.matrix.chart.overlays') }}</p>
                <div class="mb-3 grid grid-cols-2 gap-1.5">
                  <button type="button"
                    v-for="ind in mainIndicators"
                    :key="ind.key"
                    class="flex cursor-pointer items-center justify-between rounded-md border px-2 py-1.5 text-xs font-semibold transition-colors"
                    :class="
                      activeIndicators[ind.key]
                        ? 'bg-[var(--accent-bg)] border-[var(--accent-line)] text-[var(--ink-1)]'
                        : 'bg-[var(--surface-1)] border-[var(--line-1)] text-[var(--ink-2)] hover:bg-[var(--surface-3)] hover:text-[var(--ink-1)]'
                    "
                    @click="toggleIndicatorKey(ind.key)"
                  >
                    <span class="flex min-w-0 items-center gap-1.5">
                      <span class="h-2 w-2 shrink-0 rounded-full" :style="{ backgroundColor: ind.color }" />
                      <span class="truncate">{{ ind.label }}</span>
                    </span>
                    <Check v-if="activeIndicators[ind.key]" class="h-3.5 w-3.5 shrink-0" style="color: var(--up)" />
                  </button>
                </div>
                <p class="t-label mb-1.5">{{ t('dash.matrix.chart.panes') }}</p>
                <div class="grid grid-cols-2 gap-1.5">
                  <button type="button"
                    v-for="ind in subIndicators"
                    :key="ind.key"
                    class="flex cursor-pointer items-center justify-between rounded-md border px-2 py-1.5 text-xs font-semibold transition-colors"
                    :class="
                      activeIndicators[ind.key]
                        ? 'bg-[var(--accent-bg)] border-[var(--accent-line)] text-[var(--ink-1)]'
                        : 'bg-[var(--surface-1)] border-[var(--line-1)] text-[var(--ink-2)] hover:bg-[var(--surface-3)] hover:text-[var(--ink-1)]'
                    "
                    @click="toggleIndicatorKey(ind.key)"
                  >
                    <span class="flex min-w-0 items-center gap-1.5">
                      <span class="h-2 w-2 shrink-0 rounded-full" :style="{ backgroundColor: ind.color }" />
                      <span class="truncate">{{ ind.label }}</span>
                    </span>
                    <Check v-if="activeIndicators[ind.key]" class="h-3.5 w-3.5 shrink-0" style="color: var(--up)" />
                  </button>
                </div>
              </div>
            </Transition>
          </div>

          <!-- 试算开关 -->
          <button type="button"
            class="btn btn-sm"
            :class="simMode ? 'btn-primary' : 'btn-quiet'"
            :disabled="!simMode && (!candles.length || chartUnavailable)"
            :title="simMode ? t('dash.matrix.chart.sim.exit') : t('dash.matrix.chart.sim.enter')"
            @click="simMode = !simMode; if (simMode) initSimulation(); updatePriceLines()"
          >
            <Sliders />
            <span class="hidden sm:inline">{{ simMode ? t('dash.matrix.chart.sim.exit') : t('dash.matrix.chart.simulate') }}</span>
          </button>
        </div>

        <!-- 桌面端刷新与全屏按钮 -->
        <div class="hidden md:flex items-center gap-1">
          <button type="button" class="btn btn-quiet btn-icon btn-sm" :title="t('common.refresh')" @click="loadCandles(false, true)">
            <RefreshCw :class="isLoading && 'animate-spin shrink-0'" />
          </button>
          <button type="button"
            class="btn btn-sm cursor-pointer"
            :class="isFullscreen ? 'btn-primary px-2.5 font-semibold text-xs gap-1 shadow-sm' : 'btn-quiet btn-icon'"
            :title="isFullscreen ? t('dash.matrix.chart.exitFullscreen') : t('dash.matrix.chart.fullscreen')"
            :aria-label="isFullscreen ? t('dash.matrix.chart.exitFullscreen') : t('dash.matrix.chart.fullscreen')"
            @click="isFullscreen = !isFullscreen"
          >
            <Minimize v-if="isFullscreen" class="h-3.5 w-3.5" />
            <span v-if="isFullscreen">{{ t('dash.matrix.chart.exitFullscreen') }}</span>
            <Maximize v-else class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </header>

    <!-- 图表画布：全屏态由 flex-1 撑满，普通态支持 dvh/props.chartHeight -->
    <!-- Canvas dimensions must follow the flex panel, never set its intrinsic size. -->
    <div
      ref="chartContainer"
      style="contain: size"
      class="relative w-full overflow-hidden"
      :class="isFullscreen ? 'flex-1 min-h-0' : (props.chartHeight === '100%' || props.fill) ? 'flex-1 min-h-[340px] xl:min-h-0' : 'min-h-0'"
      :aria-busy="chartLoading"
      :style="{
        height: isFullscreen ? undefined : ((props.chartHeight === '100%' || props.fill) ? undefined : (props.chartHeight || 'clamp(340px, 60vw, 560px)')),
        touchAction: (isFullscreen || props.wheelZoom) ? 'none' : 'pan-y',
      }"
    >
      <!-- K线背景品牌水印（几何 A-Frame 与突破斜线，明暗自适应） -->
      <div class="chart-watermark" aria-hidden="true">
        <svg class="chart-watermark-logo" viewBox="0 0 64 64" width="156" height="156" fill="none">
          <path d="M29 12H35L51 52H42.5L32 25.5L21.5 52H13L29 12Z" fill="currentColor" />
          <path d="M14.5 41.5L47.5 27.5L49.5 32.5L16.5 46.5L14.5 41.5Z" class="chart-watermark-accent" />
        </svg>
        <span class="chart-watermark-name">
          {{ APP_NAME }}
        </span>
      </div>

      <div v-if="!chartLoading && !candles.length" role="status"
        class="absolute inset-0 z-10 flex items-center justify-center bg-[var(--surface-1)] text-xs text-[var(--ink-2)]">
        {{ t('dash.matrix.chart.empty') }}
      </div>
      <span v-else-if="chartUnavailable && candles.length" role="status"
        class="badge badge-warn absolute top-2 right-2 z-10 pointer-events-none">
        {{ t('status.stale') }}
      </span>

      <!-- K 线初始/切币加载骨架动画：避免请求返回前只出现孤立分割线 -->
      <Transition name="fade">
        <div v-if="chartLoading" class="chart-loader" aria-hidden="true">
          <div class="chart-loader-track">
            <div class="chart-loader-sweep" />
          </div>
          <div class="chart-loader-grid">
            <span class="chart-loader-line" />
            <span class="chart-loader-line" />
            <span class="chart-loader-line" />
          </div>
          <div class="chart-loader-candles">
            <div
              v-for="(c, idx) in GHOST_CANDLES"
              :key="idx"
              class="chart-loader-col"
              :style="{ animationDelay: `${idx * 65}ms` }"
            >
              <span
                class="chart-loader-wick"
                :class="c.up ? 'is-up' : 'is-down'"
                :style="{ top: `${c.wickTop}%`, height: `${c.wickH}%` }"
              />
              <span
                class="chart-loader-body"
                :class="c.up ? 'is-up' : 'is-down'"
                :style="{ top: `${c.bodyTop}%`, height: `${c.bodyH}%` }"
              />
            </div>
          </div>
        </div>
      </Transition>
    </div>

    <!-- 试算控制台 -->
    <div
      v-if="simMode"
      class="space-y-3 border-t p-3 sm:p-4"
      style="border-color: var(--line-1); background-color: var(--surface-1)"
    >
      <div class="flex flex-wrap items-center gap-2">
        <Zap class="h-4 w-4" style="color: var(--warn)" />
        <span class="text-sm font-semibold" style="color: var(--ink-strong)">{{ t('dash.matrix.chart.sim.title') }}</span>
        <span class="badge" :class="riskRewardMetrics.hasRealPosition ? 'badge-info' : ''">
          {{ riskRewardMetrics.hasRealPosition ? t('dash.matrix.chart.sim.linked') : t('dash.matrix.chart.sim.spec') }}
        </span>
      </div>

      <div class="grid grid-cols-2 gap-x-6 gap-y-3 py-1 text-xs lg:grid-cols-4">
        <div class="flex flex-col justify-between">
          <span class="t-label" :style="{ color: riskRewardMetrics.isRrCompliant ? 'var(--up)' : 'var(--warn)' }">
            {{ riskRewardMetrics.isRrCompliant ? t('dash.matrix.chart.sim.rrOk') : t('dash.matrix.chart.sim.rrLow') }}
          </span>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="num text-lg font-bold" :style="{ color: riskRewardMetrics.isRrCompliant ? 'var(--up)' : 'var(--warn)' }">
              {{ riskRewardMetrics.rrRatio.toFixed(2) }} : 1
            </span>
            <span class="t-faint">{{ t('dash.matrix.chart.sim.rrMin') }}</span>
          </div>
        </div>

        <div>
          <span class="t-label">{{ t('dash.matrix.chart.sim.atr') }}</span>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="num text-lg font-bold" :style="{ color: riskRewardMetrics.isAtrOptimal ? 'var(--accent)' : 'var(--warn)' }">
              {{ riskRewardMetrics.atrMultiple.toFixed(2) }}x
            </span>
            <span class="t-faint">{{ riskRewardMetrics.isAtrOptimal ? t('dash.matrix.chart.sim.atrOk') : t('dash.matrix.chart.sim.atrDev') }}</span>
          </div>
        </div>

        <div>
          <span class="t-label" style="color: var(--up)">{{ t('dash.matrix.chart.sim.tp') }}</span>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="num text-lg font-bold up">+${{ riskRewardMetrics.estProfitUsd.toFixed(2) }}</span>
            <span class="num up">{{ riskRewardMetrics.rewardPct.toFixed(1) }}%</span>
          </div>
        </div>

        <div>
          <span class="t-label" style="color: var(--down)">{{ t('dash.matrix.chart.sim.sl') }}</span>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="num text-lg font-bold down">-${{ riskRewardMetrics.estRiskUsd.toFixed(2) }}</span>
            <span class="num down">({{ riskRewardMetrics.riskPct.toFixed(1) }}%)</span>
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
        <button type="button" class="btn btn-ghost btn-sm" @click="resetSimulation">
          <RotateCcw />{{ t('dash.matrix.chart.sim.reset') }}
        </button>
        <button type="button" class="btn btn-primary btn-sm" @click="copySimulationSummary">
          <Check v-if="copied" style="color: var(--up)" />
          <Copy v-else />
          {{ copied ? t('common.copied') : t('dash.matrix.chart.sim.copy') }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.chart-watermark {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  pointer-events: none;
  user-select: none;
  z-index: 0;
  color: rgba(255, 255, 255, 0.35);
}
.chart-watermark-logo {
  width: 156px;
  height: 156px;
  opacity: 0.1;
}
.chart-watermark-accent {
  fill: var(--ds-color-brand);
}
.chart-watermark-name {
  margin-top: var(--sp-5);
  font-family: var(--font-mono);
  font-size: var(--text-xl);
  font-weight: 800;
  letter-spacing: 0.35em;
  text-transform: uppercase;
  color: var(--ink-strong);
  opacity: 0.09;
}

/* 亮色模式精修：温润暖纸暗刻质感 */
:root[data-theme='light'] .chart-watermark {
  color: rgba(20, 20, 22, 0.25);
}
:root[data-theme='light'] .chart-watermark-logo {
  opacity: 0.08;
}
:root[data-theme='light'] .chart-watermark-name {
  opacity: 0.07;
  color: #141416;
}

@media (max-width: 640px) {
  .chart-watermark-logo {
    width: 96px;
    height: 96px;
  }
  .chart-watermark-name {
    margin-top: var(--sp-3);
    font-size: var(--text-sm);
    letter-spacing: 0.25em;
  }
}

.chart-loader {
  position: absolute;
  inset: 0;
  z-index: 2;
  background-color: var(--ds-color-bg-surface-card);
  pointer-events: none;
  overflow: hidden;
}
.chart-loader-track {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: var(--sp-1);
  overflow: hidden;
  background-color: var(--ds-color-bg-surface-2);
}
.chart-loader-sweep {
  width: 38%;
  height: 100%;
  background: linear-gradient(90deg, transparent 0%, var(--ds-color-brand) 60%, transparent 100%);
  animation: chart-loader-sweep 1.25s var(--ease-out) infinite;
}
.chart-loader-grid {
  position: absolute;
  inset: var(--sp-9) var(--sp-8);
  display: flex;
  flex-direction: column;
  justify-content: space-evenly;
}
.chart-loader-line {
  display: block;
  width: 100%;
  height: 1px;
  background-color: var(--ds-color-border-subtle);
}
.chart-loader-candles {
  position: absolute;
  inset: var(--sp-8) var(--sp-9);
  display: grid;
  grid-template-columns: repeat(16, minmax(0, 1fr));
  gap: var(--sp-4);
}
@media (max-width: 640px) {
  .chart-loader-candles {
    inset: var(--sp-6);
    gap: var(--sp-2);
  }
}
.chart-loader-col {
  position: relative;
  height: 100%;
  animation: chart-candle-breathe 1.6s var(--ease-out) infinite both;
}
.chart-loader-wick,
.chart-loader-body {
  position: absolute;
  left: 50%;
  transform: translateX(-50%);
}
.chart-loader-wick {
  width: var(--sp-1);
  border-radius: var(--r-pill);
  background-color: var(--ds-color-border-default);
}
.chart-loader-body {
  width: 56%;
  min-width: var(--sp-3);
  border-radius: var(--r-xs);
  border: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-2);
}
.chart-loader-wick.is-up {
  background-color: var(--up-line);
}
.chart-loader-body.is-up {
  background-color: var(--up-bg);
  border-color: var(--up-line);
}
.chart-loader-wick.is-down {
  background-color: var(--down-line);
}
.chart-loader-body.is-down {
  background-color: var(--down-bg);
  border-color: var(--down-line);
}
@keyframes chart-loader-sweep {
  0% { transform: translateX(-110%); }
  100% { transform: translateX(300%); }
}
@keyframes chart-candle-breathe {
  0%, 100% { opacity: 0.28; transform: scaleY(0.97); }
  50% { opacity: 0.85; transform: scaleY(1); }
}
@media (prefers-reduced-motion: reduce) {
  .chart-loader-sweep,
  .chart-loader-col {
    animation: none;
  }
}
@media (max-width: 639px) {
  .chart-toolbar :deep(.seg-tab) { padding-inline: var(--ds-space-2); }
  .chart-toolbar .btn-sm { padding-inline: var(--ds-space-2); }
}
</style>
