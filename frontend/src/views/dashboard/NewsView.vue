<script setup lang="ts">
import FayBanner from '../../components/base/FayBanner.vue';
/**
 * NewsView.vue · AstraQuant 全球舆情快讯与黑天鹅情报看板
 * 包含：重大黑天鹅熔断预警带、币种情绪极性矩阵（支持移动端折叠与防挤压排版）、多源情报流（OKX/金十/全球宏观）与关键词检索
 */
import ShareLink from '../../components/base/ShareLink.vue';
import { useRoute } from 'vue-router';
import { nextTick, computed, onActivated, onDeactivated, onBeforeUnmount, ref, watch } from 'vue';
import {
  ExternalLink,
  ShieldAlert,
  X,
  Flame,
  ChevronDown,
  ChevronUp,
  Search,
  Activity,
} from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import DataGate from '../../components/dashboard/DataGate.vue';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { useRovingTabs } from '../../composables/useRovingTabs';
import { fmtDateTime, fmtHM } from '../../utils/format';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import TimeAgo from '../../components/base/TimeAgo.vue';
import CryptoLogo from '../../components/dashboard/CryptoLogo.vue';

const store = useDashboardStore();
const { t } = useI18n();
const { activeTz } = useTimezone();

const selectedCoin = ref<string | null>(null);
const selectedSource = ref<string>('all');
const searchQuery = ref<string>('');
const isBandCollapsed = ref<boolean>(false);

function isCryptoItem(item: any): boolean {
  if (item?.source_group === 'crypto') return true;
  return (item?.platforms || []).some((p: string) => ['Cointelegraph', 'CoinDesk', 'TheBlock'].some((k) => p.includes(k))) || Boolean(item?.coins && item.coins.length > 0);
}

function isJin10Item(item: any): boolean {
  return (item?.platforms || []).some((p: string) => p.includes('金十') || p.toLowerCase().includes('jin10'));
}

function isMacroItem(item: any): boolean {
  if (item?.source_group === 'macro_global' || item?.source_group === 'macro_cn') return true;
  return (item?.platforms || []).some((p: string) =>
    ['Global Macro', 'Federal Reserve', 'CNBC', 'Investing Macro'].some((k) => p.includes(k))
    || ['宏观', '华尔街', '新浪'].some((k) => p.includes(k))
  );
}

const ni = computed<any>(() => (store.data as any)?.news_intelligence || {});
const macro = computed(() => ni.value.macro_sentiment || t('dash.news.macroDefault'));
const macroSentimentCode = computed<string>(() => {
  const explicit = String(ni.value.sentiment_code || '').trim().toLowerCase();
  if (explicit) return explicit;
  const raw = String(ni.value.macro_sentiment || '');
  if (/bull/i.test(raw) || /多/.test(raw)) return 'bullish';
  if (/bear|breaker/i.test(raw) || /空|熔断/.test(raw)) return 'bearish';
  return 'neutral';
});
const rawNews = computed<any[]>(() => ni.value.latest_news || []);
const freshAt = computed(() => ni.value.news_fresh_at || ni.value.timestamp || '');
const sourceReason = computed(() => ni.value.source_reason || t('dash.news.sourceReasonDefault'));
const isSourceActive = computed(() => ni.value.source_available === true);

const cryptoNewsCount = computed(() => rawNews.value.filter(isCryptoItem).length);
const jin10NewsCount = computed(() => rawNews.value.filter(isJin10Item).length);
const macroNewsCount = computed(() => rawNews.value.filter(isMacroItem).length);

watch(jin10NewsCount, (n) => {
  if (n === 0 && selectedSource.value === 'jin10') {
    selectedSource.value = 'all';
  }
});

const sourceFilters = computed(() => {
  const filters = [
    { key: 'all', label: `${t('dash.news.filters.all')} (${rawNews.value.length})` },
    { key: 'crypto', label: `${t('dash.news.filters.crypto')} (${cryptoNewsCount.value})` },
    { key: 'macro', label: `${t('dash.news.filters.macro')} (${macroNewsCount.value})` },
  ];
  if (jin10NewsCount.value > 0) {
    filters.push({ key: 'jin10', label: `${t('dash.news.filters.jin10')} (${jin10NewsCount.value})` });
  }
  return filters;
});

/** 来源筛选分段的漫游 tabindex 与方向键导航。 */
const { setRef: setSourceRef, onKeydown: onSourceKey, roving: sourceRoving } = useRovingTabs(
  () => sourceFilters.value.length,
  (i) => { selectedSource.value = sourceFilters.value[i].key; },
);

// 黑天鹅熔断状态
const circuitBreaker = computed<any>(() => {
  const cb = ni.value.circuit_breaker;
  if (cb && typeof cb === 'object') return cb;
  return { active: false };
});
const isCbActive = computed(() => Boolean(circuitBreaker.value?.active));

// 币种情绪极性矩阵数据
const coins = computed(() => {
  const cs = ni.value.coins_sentiment || {};
  return Object.entries(cs)
    .map(([sym, v]: [string, any]) => {
      const bull = Math.max(0, Math.min(100, parseFloat(v.bullish_ratio) || 0));
      const bear = Math.max(0, Math.min(100, parseFloat(v.bearish_ratio) || 0));
      const score = typeof v.sentiment_factor_score === 'number' ? v.sentiment_factor_score : 0;
      return {
        sym,
        measured: v.ratio_status === 'live' || v.ratio_status === 'cached',
        cached: v.ratio_status === 'cached',
        sampled: v.ratio_sample_ms,
        label: v.label || 'neutral',
        bull,
        bear,
        score,
        ls: v.long_short_ratio,
        mentions: Number(v.mentions) || 0,
      };
    })
    .sort((a, b) => (b.mentions || 0) - (a.mentions || 0));
});

const sharedSampleTime = computed(() => {
  const first = coins.value[0]?.sampled;
  return first && coins.value.every(coin => coin.sampled === first) ? first : null;
});

// 按选中币种、来源与关键词过滤后的快讯流
const filteredNews = computed(() => {
  let list = rawNews.value;
  if (selectedSource.value === 'crypto') {
    list = list.filter(isCryptoItem);
  } else if (selectedSource.value === 'jin10') {
    list = list.filter(isJin10Item);
  } else if (selectedSource.value === 'macro') {
    list = list.filter(isMacroItem);
  } else if (selectedSource.value !== 'all') {
    list = list.filter((item) => (item.platforms || []).some((p: string) => p.includes(selectedSource.value)));
  }

  if (selectedCoin.value) {
    const target = selectedCoin.value.toUpperCase();
    list = list.filter((item) => {
      const coinList = (item.coins || []).map((c: string) => String(c).toUpperCase());
      if (coinList.includes(target)) return true;
      const title = String(item.title || '').toUpperCase();
      const summary = String(item.summary || '').toUpperCase();
      return title.includes(target) || summary.includes(target);
    });
  }

  const query = searchQuery.value.trim().toUpperCase();
  if (query) {
    list = list.filter((item) => {
      const title = String(item.title || '').toUpperCase();
      const summary = String(item.summary || '').toUpperCase();
      const platforms = (item.platforms || []).join(' ').toUpperCase();
      const coinList = (item.coins || []).join(' ').toUpperCase();
      return title.includes(query) || summary.includes(query) || platforms.includes(query) || coinList.includes(query);
    });
  }

  return list;
});

function toggleCoinFilter(sym: string) {
  if (selectedCoin.value === sym) {
    selectedCoin.value = null;
  } else {
    selectedCoin.value = sym;
  }
}

interface NewsEvidenceRecord {
  source_id: string;
  source: string;
  text: string;
  url?: string;
  published_ms?: number | null;
  seen_ms?: number;
  kind: string;
  origin?: string;
  txid?: string;
}

interface NewsEventCluster {
  event_id: string;
  revision: number;
  evidence_ref: string;
  topic: string;
  assets: string[];
  venue?: string;
  updated_at_ms: number;
  first_seen_ms?: number;
  source_count_at_revision: number;
  reason: string;
  evidence: NewsEvidenceRecord[];
}

interface NewsSourceHealth {
  source: string;
  status: string;
  updated_ms?: number;
  last_message_ms?: number | null;
}

const route = useRoute();
const eventWindow = ref<'24h' | '7d'>(route.query.window === '7d' ? '7d' : '24h');
const sharedId = ref('');
const sharedRevision = ref('');
const sharedMissing = ref(false);
const sharedRef = ref('');
let scrollToShared = false;
const eventClusters = ref<NewsEventCluster[]>([]);
const eventSources = ref<NewsSourceHealth[]>([]);
const eventWakeupEnabled = ref(false);
const expandedEventIds = ref<Record<string, boolean>>({});
let isActive = false;
let pendingEvents: AbortController | null = null;
const eventsDegraded = ref(false);
const eventsLoadError = ref(false);

function safeHttpUrl(raw?: string): string {
  const s = String(raw || '').trim();
  if (!s) return '';
  try {
    const parsed = new URL(s);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : '';
  } catch {
    return '';
  }
}

async function loadStructuredEvents() {
  if (!isActive || pendingEvents) return;
  const ac = new AbortController();
  pendingEvents = ac;
  const timer = setTimeout(() => ac.abort(), 10000);
  try {
    const params = new URLSearchParams({ window: eventWindow.value, limit: '24' });
    if (selectedCoin.value) params.set('asset', selectedCoin.value);
    if (sharedId.value) params.set('event_id', sharedId.value);
    if (sharedRevision.value) params.set('revision', sharedRevision.value);
    const resp = await fetch(`/api/v1/news/events?${params}`, {
      signal: ac.signal,
    });
    if (!resp.ok) throw new Error(String(resp.status));
    const body = await resp.json();
    const rows: NewsEventCluster[] = Array.isArray(body?.events) ? body.events : [];
    const shared: NewsEventCluster | undefined = body?.shared_event;
    if (pendingEvents !== ac) return;
    eventClusters.value = shared ? [shared, ...rows.filter(row => row.evidence_ref !== shared.evidence_ref)] : rows;
    sharedRef.value = shared?.evidence_ref || '';
    sharedMissing.value = Boolean(sharedId.value && !shared && !body?.degraded);
    eventSources.value = Array.isArray(body?.sources) ? body.sources : [];
    eventWakeupEnabled.value = Boolean(body?.wakeup_enabled);
    eventsDegraded.value = Boolean(body?.degraded);
    eventsLoadError.value = false;
    if (shared && scrollToShared) {
      scrollToShared = false;
      expandedEventIds.value[shared.evidence_ref] = true;
      await nextTick();
      if (pendingEvents === ac) {
        document.getElementById('event-' + shared.evidence_ref)?.scrollIntoView({ block: 'center' });
      }
    }
  } catch {
    if (pendingEvents === ac) eventsLoadError.value = true;
  } finally {
    clearTimeout(timer);
    if (pendingEvents === ac) pendingEvents = null;
  }
}

function cancelEvents() {
  pendingEvents?.abort();
  pendingEvents = null;
}

function syncNewsLink() {
  if (!isActive || route.name !== 'dashboard-news') return;
  cancelEvents();
  eventClusters.value = [];
  sharedRef.value = '';
  sharedMissing.value = false;
  const { window, event, revision } = route.query;
  sharedId.value = typeof event === 'string' ? event : '';
  sharedRevision.value = sharedId.value && typeof revision === 'string' ? revision : '';
  scrollToShared = Boolean(sharedId.value);
  if (scrollToShared) {
    selectedCoin.value = null;
    searchQuery.value = '';
  }
  if ((window === '7d' || window === '24h') && window !== eventWindow.value) {
    eventWindow.value = window;
  } else {
    void loadStructuredEvents();
  }
}

function changeWindow(window: '24h' | '7d') {
  if (eventWindow.value === window) return;
  sharedId.value = '';
  sharedRevision.value = '';
  eventWindow.value = window;
}

onActivated(() => {
  isActive = true;
  syncNewsLink();
});

onDeactivated(() => {
  isActive = false;
  cancelEvents();
});
onBeforeUnmount(cancelEvents);

watch(eventWindow, () => {
  cancelEvents();
  eventClusters.value = [];
  sharedMissing.value = false;
  eventSources.value = [];
  expandedEventIds.value = {};
  eventsDegraded.value = false;
  eventsLoadError.value = false;
  void loadStructuredEvents();
}, { flush: 'sync' });

watch(() => route.fullPath, syncNewsLink);
watch(() => store.dataVersion, loadStructuredEvents);
watch(selectedCoin, () => {
  if (!isActive) return;
  cancelEvents();
  void loadStructuredEvents();
});

const latestForShared = computed<NewsEventCluster | null>(() => {
  if (!sharedRef.value) return null;
  const pinned = eventClusters.value.find((ev) => ev.evidence_ref === sharedRef.value);
  if (!pinned) return null;
  return (
    eventClusters.value.find(
      (ev) => ev.event_id === pinned.event_id && ev.evidence_ref !== pinned.evidence_ref && ev.revision > pinned.revision,
    ) || null
  );
});

async function jumpToEventRef(refId: string) {
  expandedEventIds.value[refId] = true;
  await nextTick();
  document.getElementById('event-' + refId)?.scrollIntoView({ block: 'center' });
}

const sourceHealthRows = computed<NewsSourceHealth[]>(() => {
  const byName = new Map(eventSources.value.map((row) => [row.source, row]));
  const rows: NewsSourceHealth[] = [
    byName.get('news_feeds') || { source: 'news_feeds', status: 'empty' },
    byName.get('x') || { source: 'x', status: 'unknown' },
    byName.get('bitcoin_mainnet') || { source: 'bitcoin_mainnet', status: 'empty' },
  ];
  return rows;
});

const filteredEvents = computed(() => {
  let list = eventClusters.value;
  if (selectedCoin.value) {
    const target = selectedCoin.value.toUpperCase();
    list = list.filter((ev) => (ev.assets || []).map((a) => a.toUpperCase()).includes(target));
  }
  const q = searchQuery.value.trim().toUpperCase();
  if (q) {
    list = list.filter((ev) => {
      const assets = (ev.assets || []).join(' ').toUpperCase();
      const texts = (ev.evidence || []).map((row) => `${row.text || ''} ${row.origin || ''}`).join(' ').toUpperCase();
      return ev.topic.toUpperCase().includes(q) || ev.evidence_ref.toUpperCase().includes(q) || assets.includes(q) || texts.includes(q);
    });
  }
  return list;
});

function toggleEventExpand(eventId: string) {
  expandedEventIds.value = {
    ...expandedEventIds.value,
    [eventId]: !expandedEventIds.value[eventId],
  };
}

function labelOrRaw(prefix: string, key: string): string {
  const full = `${prefix}.${key}`;
  const translated = t(full);
  return translated === full ? key : translated;
}
</script>

<template>
  <div class="w-full desk-page">
    <FayBanner scene="harbor">
      <h1>{{ t('dash.news.title') }}</h1>
    </FayBanner>
    <div class="desk-heading flex items-center justify-between gap-2">
      <div class="flex items-center gap-3 flex-wrap min-w-0">
        <span class="text-3xs font-mono text-[var(--ink-3)] whitespace-nowrap shrink-0">
          {{ t('dash.news.count', undefined, { n: rawNews.length }) }}
        </span>
        <span
          class="rounded-full px-2 py-1 text-4xs font-medium max-w-full inline-flex items-center gap-1.5 [overflow-wrap:anywhere]"
          :class="macroSentimentCode === 'bullish' ? 'text-[var(--up)] bg-[var(--up-bg)]' : (macroSentimentCode === 'bearish' || macroSentimentCode === 'circuit_breaker') ? 'text-[var(--down)] bg-[var(--down-bg)]' : 'text-[var(--ink-2)] bg-[var(--surface-2)]'"
        >
          <span class="inline-block h-1.5 w-1.5 rounded-full shrink-0" :class="macroSentimentCode === 'bullish' ? 'bg-[var(--up)]' : (macroSentimentCode === 'bearish' || macroSentimentCode === 'circuit_breaker') ? 'bg-[var(--down)]' : 'bg-[var(--ink-3)]'" />
          <span>{{ macro }}</span>
        </span>
      </div>

      <!-- 信源状态与新鲜度 -->
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1 max-w-full min-w-0 text-3xs font-mono text-[var(--ink-3)]">
        <details v-if="isSourceActive" class="min-w-0 max-w-full">
          <summary class="cursor-pointer">{{ t('dash.news.feed.source') }}</summary>
          <p class="mt-1 [overflow-wrap:anywhere]">{{ sourceReason }}</p>
        </details>
        <span v-else class="inline-flex items-center gap-1.5 text-[var(--warn)]">
          <span class="dsh-status-dot warn" aria-hidden="true" />
          {{ t('status.attention') }}
        </span>
        <span
          v-if="!isSourceActive && sourceReason"
          class="text-3xs max-w-full min-w-0 [overflow-wrap:anywhere]"
          style="color: var(--warn)"
          data-test="news-source-reason"
        >
          {{ sourceReason }}
        </span>
        <span v-if="freshAt" class="inline-flex items-center gap-1 whitespace-nowrap shrink-0">
          <span>{{ t('dash.news.freshness') }}</span>
          <TimeAgo :time="freshAt" />
        </span>
      </div>
    </div>

    <DataGate>
      <div class="space-y-4">
        <!-- 黑天鹅重大熔断预警带 -->
        <div
          v-if="isCbActive"
          class="rounded-lg border border-[var(--down-line)] bg-[var(--down-bg)] px-5 py-4"
        >
          <div class="flex items-start gap-3 max-w-4xl">
            <ShieldAlert class="h-5 w-5 text-[var(--down)] shrink-0 mt-0.5" />
            <div class="flex-1 space-y-1">
              <div class="flex items-center justify-between gap-2">
                <h3 class="text-xs font-bold text-[var(--down)] uppercase tracking-wider">
                  {{ circuitBreaker.headline || t('dash.news.cb.headlineFallback') }}
                </h3>
                <span class="dsh-pill border-[var(--down-line)] text-[var(--down)] font-mono text-3xs">
                  {{ t('dash.news.cb.badge') }}
                </span>
              </div>
              <p class="text-xs text-[var(--ink-1)] leading-body">
                {{ circuitBreaker.reason || circuitBreaker.detail || t('dash.news.cb.actionFallback') }}
              </p>
            </div>
          </div>
        </div>

        <!-- 币种情绪与多空比 -->
        <div v-if="coins.length" class="dsh-card overflow-hidden">
          <header class="dsh-card-header flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 min-w-0">
              <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)] flex items-center gap-1.5 whitespace-nowrap shrink-0">
                <Flame class="h-3.5 w-3.5 text-[var(--accent)] shrink-0" />
                {{ t('dash.news.ratioHint') }}
              </h2>
            </div>

            <div class="flex items-center gap-1.5 shrink-0">
              <button
                v-if="selectedCoin"
                type="button"
                class="btn btn-quiet h-6 px-2 text-3xs font-medium cursor-pointer inline-flex items-center gap-1 text-[var(--accent)] rounded-xs"
                :aria-label="`${t('dash.news.clearFilter')} (${selectedCoin})`"
                @click="selectedCoin = null"
              >
                <X class="h-3 w-3 shrink-0" />
                <span class="whitespace-nowrap">{{ t('dash.news.clearFilter') }} (${{ selectedCoin }})</span>
              </button>

              <button
                type="button"
                class="btn btn-quiet btn-icon"
                :aria-label="isBandCollapsed ? t('dash.news.expandBand') : t('dash.news.collapseBand')"
                :aria-expanded="!isBandCollapsed"
                :aria-controls="coins.length ? 'news-sentiment-band' : undefined"
                @click="isBandCollapsed = !isBandCollapsed"
              >
                <ChevronDown v-if="isBandCollapsed" :size="16" aria-hidden="true" />
                <ChevronUp v-else :size="16" aria-hidden="true" />
              </button>
            </div>
          </header>

          <!-- 按可用宽度排列行情，长标签可换行 -->
          <div id="news-sentiment-band" v-show="!isBandCollapsed" class="sentiment-grid grid gap-2 px-3 pb-3 sm:gap-3 sm:px-4 sm:pb-4">
            <button
              v-for="c in coins"
              :key="c.sym"
              type="button"
              class="min-w-0 rounded-lg border px-2 py-2.5 sm:px-3 text-left transition-colors cursor-pointer flex flex-col justify-between"
              :class="selectedCoin === c.sym ? 'bg-[var(--surface-2)] border-[var(--ds-color-border-input-focus)]' : 'bg-[var(--surface-head)] border-[var(--line-2)] hover:border-[var(--ds-color-border-hover)]'"
              :aria-pressed="selectedCoin === c.sym"
              :aria-label="`${c.sym} ${t('dash.news.filterCoin', undefined, { sym: c.sym })}`"
              @click="toggleCoinFilter(c.sym)"
            >
              <div class="flex flex-wrap items-center justify-between gap-1 mb-1.5">
                <div class="flex items-center gap-1.5 min-w-0">
                  <CryptoLogo :symbol="c.sym" :size="15" class="shrink-0" />
                  <span class="font-mono font-bold text-xs text-[var(--ink-strong)] truncate">{{ c.sym }}</span>
                </div>
                <span v-if="!c.measured" class="text-3xs text-[var(--ink-3)]">{{ t('dash.news.unavailable') }}</span>
                <span
                  v-else
                  class="rounded-xs px-1 py-0.5 text-4xs font-mono font-semibold uppercase shrink-0 whitespace-nowrap"
                  :class="c.label === 'bullish' ? 'text-[var(--up)] bg-[var(--up-bg)]' : c.label === 'bearish' ? 'text-[var(--down)] bg-[var(--down-bg)]' : 'text-[var(--ink-3)] bg-[var(--surface-1)]'"
                >
                  {{ c.label === 'bullish' ? t('common.dir.long') : c.label === 'bearish' ? t('common.dir.short') : t('common.dir.flat') }}
                </span>
              </div>

              <div v-if="c.measured" class="space-y-1">
                <div
                  class="h-1 w-full overflow-hidden rounded-xs bg-[var(--down)] flex mb-1.5"
                  role="progressbar"
                  :aria-valuenow="Math.round(c.bull)"
                  aria-valuemin="0"
                  aria-valuemax="100"
                  :aria-label="`${c.sym} ${t('dash.news.ratioLabel')}`"
                  :aria-valuetext="`${Math.round(c.bull)}% / ${Math.round(100 - c.bull)}%`"
                >
                  <div
                    class="h-full bg-[var(--up)] transition-all"
                    :style="{ width: `${c.bull}%` }"
                  />
                </div>

                <div class="space-y-1">
                  <div class="flex flex-wrap gap-1 items-center justify-between text-4xs num">
                    <span class="text-[var(--up)] font-medium">{{ t('dash.news.pctBull', undefined, { n: c.bull.toFixed(0) }) }}</span>
                    <span class="text-[var(--down)] font-medium">{{ t('dash.news.pctBear', undefined, { n: c.bear.toFixed(0) }) }}</span>
                  </div>
                  <div class="flex flex-wrap gap-1 items-center justify-between text-4xs num text-[var(--ink-2)]">
                    <span>
                      {{ t('dash.news.ratioLabel') }} <strong class="text-[var(--ink-2)] font-semibold">{{ c.ls || '--' }}</strong>
                    </span>
                    <span v-if="c.mentions > 0" class="text-4xs text-[var(--accent)] font-medium">
                      {{ t('dash.news.mentions', undefined, { n: c.mentions }) }}
                    </span>
                    <span v-else>--</span>
                  </div>
                  <div v-if="c.cached || (c.sampled && !sharedSampleTime)" class="flex flex-wrap gap-x-1 text-4xs text-[var(--ink-3)]">
                    <span v-if="c.cached">{{ t('dash.news.cached') }}</span>
                    <span v-if="c.sampled && !sharedSampleTime">{{ fmtDateTime(c.sampled, activeTz) }}</span>
                  </div>
                </div>
              </div>
            </button>
            <span v-if="sharedSampleTime" class="col-span-full text-4xs text-[var(--ink-3)]">
              {{ t('dash.news.freshness') }} {{ fmtDateTime(sharedSampleTime, activeTz) }}
            </span>
          </div>
        </div>

        <!-- 结构化事件与多源证据链 -->
        <div class="dsh-card overflow-hidden">
          <header class="dsh-card-header flex flex-col items-stretch sm:flex-row sm:items-center sm:justify-between gap-3">
            <div class="flex items-center gap-2 flex-wrap">
              <h2 class="text-sm font-semibold tracking-tight text-[var(--ink-strong)] flex items-center gap-1.5">
                <Activity class="h-3.5 w-3.5 text-[var(--accent)] shrink-0" />
                <span>{{ t('dash.news.events.title') }}</span>
              </h2>
              <span class="rounded-xs px-1.5 py-0.5 text-4xs font-mono" :class="eventWakeupEnabled ? 'text-[var(--up)] bg-[var(--up-bg)]' : 'text-[var(--ink-3)] bg-[var(--surface-2)]'">
                {{ eventWakeupEnabled ? t('dash.news.events.wakeupOn') : t('dash.news.events.wakeupPassive') }}
              </span>
            </div>

            <div class="flex max-w-full flex-wrap items-center gap-2">
              <div class="flex flex-wrap items-center gap-1.5">
                <span
                  v-for="src in sourceHealthRows"
                  :key="src.source"
                  class="dsh-pill text-4xs font-mono inline-flex items-center gap-1.5"
                >
                  <span
                    class="dsh-status-dot shrink-0"
                    :class="src.status === 'available' || src.status === 'connected' ? 'active' : src.status === 'unconfigured' || src.status === 'empty' ? '' : 'warn'"
                    aria-hidden="true"
                  />
                  <span>{{ labelOrRaw('dash.news.events.sourceNames', src.source) }}</span>
                  <span class="text-[var(--ink-3)]">{{ labelOrRaw('dash.news.events.sourceStatus', src.status) }}</span>
                </span>
              </div>

              <div class="seg inline-flex shrink-0" role="group" :aria-label="t('dash.news.events.title')">
                <button
                  type="button"
                  :aria-pressed="eventWindow === '24h'"
                  :class="{ 'seg-on': eventWindow === '24h' }"
                  @click="changeWindow('24h')"
                >
                  {{ t('dash.news.events.window24h') }}
                </button>
                <button
                  type="button"
                  :aria-pressed="eventWindow === '7d'"
                  :class="{ 'seg-on': eventWindow === '7d' }"
                  @click="changeWindow('7d')"
                >
                  {{ t('dash.news.events.window7d') }}
                </button>
              </div>
            </div>
          </header>

          <p
            v-if="eventsLoadError || eventsDegraded"
            role="status"
            class="px-4 sm:px-6 py-2 text-3xs font-mono text-[var(--warn)] bg-[var(--warn-bg)]"
          >
            {{ eventsLoadError ? t('dash.news.events.loadFailed') : t('dash.news.events.degradedHint') }}
          </p>

          <p v-if="sharedMissing" role="status" class="px-4 py-2 text-xs text-[var(--warn)]">{{ t('dash.news.events.missing') }}</p>
          <BaseEmpty v-if="!filteredEvents.length && !eventsDegraded && !eventsLoadError && !sharedMissing" class="py-8" :text="t('dash.news.events.empty')" />

          <div v-else class="divide-y" style="border-color: var(--line-1)">
            <div v-for="ev in filteredEvents" :key="ev.evidence_ref" :id="'event-' + ev.evidence_ref" class="px-4 sm:px-6 py-4 space-y-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-mono text-xs font-semibold text-[var(--ink-strong)]">
                    {{ fmtDateTime(ev.updated_at_ms, activeTz) }}
                  </span>
                  <span class="dsh-pill text-4xs font-mono text-[var(--accent)] bg-[var(--accent-bg)]">
                    {{ labelOrRaw('dash.news.events.topics', ev.topic) }}
                  </span>
                  <span
                    class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-semibold"
                    :class="ev.reason === 'correction' ? 'text-[var(--warn)] bg-[var(--warn-bg)]' : ev.reason === 'official_statement' || ev.reason === 'onchain_confirmed' ? 'text-[var(--up)] bg-[var(--up-bg)]' : 'text-[var(--ink-2)] bg-[var(--surface-2)]'"
                  >
                    {{ labelOrRaw('dash.news.events.reasons', ev.reason) }}
                  </span>
                  <span class="text-4xs font-mono text-[var(--ink-3)]">
                    {{ t('dash.news.events.sourcesCount', undefined, { n: ev.source_count_at_revision }) }}
                  </span>
                  <button
                    v-for="sym in (ev.assets || [])"
                    :key="sym"
                    type="button"
                    class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-bold cursor-pointer"
                    :class="selectedCoin === sym ? 'text-[var(--accent)] bg-[var(--accent-bg)]' : 'text-[var(--ink-2)] bg-[var(--surface-2)]'"
                    @click="toggleCoinFilter(sym)"
                  >
                    ${{ sym }}
                  </button>
                </div>

                <div class="flex flex-wrap items-center gap-2 text-4xs font-mono text-[var(--ink-3)]">
                  <span v-if="ev.evidence_ref === sharedRef" class="rounded-xs px-1.5 py-0.5 text-[var(--accent)] bg-[var(--accent-bg)]">
                    {{ latestForShared ? t('dash.news.events.pinnedRevision', undefined, { rev: ev.revision }) : t('dash.news.events.shared') }}
                  </span>
                  <button
                    v-if="ev.evidence_ref === sharedRef && latestForShared"
                    type="button"
                    class="btn btn-quiet h-6 px-2 text-4xs cursor-pointer"
                    @click="jumpToEventRef(latestForShared.evidence_ref)"
                  >
                    {{ t('dash.news.events.jumpLatest', undefined, { rev: latestForShared.revision }) }}
                  </button>
                  <ShareLink :query="{ event: ev.event_id, revision: String(ev.revision), window: eventWindow }" />
                  <span>{{ t('dash.news.events.refPrefix') }}: {{ ev.evidence_ref }}</span>
                  <button
                    type="button"
                    v-if="(ev.evidence || []).length > 1"
                    class="btn btn-quiet h-6 px-2 text-4xs cursor-pointer"
                    @click="toggleEventExpand(ev.evidence_ref)"
                  >
                    {{ expandedEventIds[ev.evidence_ref] ? t('dash.news.events.collapse') : `${t('dash.news.events.expand')} (${ev.evidence.length})` }}
                  </button>
                </div>
              </div>

              <p v-if="ev.evidence?.[0]" class="text-sm font-medium text-[var(--ink-strong)] leading-snug max-w-4xl">
                {{ ev.evidence[0].text }}
              </p>

              <div v-if="ev.evidence?.length === 1 || expandedEventIds[ev.evidence_ref]" class="pl-3 border-l-2 space-y-1.5 pt-1" style="border-color: var(--line-1)">
                <div v-for="rec in ev.evidence" :key="rec.source_id" class="text-xs text-[var(--ink-2)] flex flex-wrap items-baseline justify-between gap-2">
                  <div class="space-x-2 min-w-0">
                    <span class="font-mono text-4xs px-1 py-0.5 rounded-xs bg-[var(--surface-2)] text-[var(--ink-strong)]">
                      {{ labelOrRaw('dash.news.events.kinds', rec.kind) }}
                    </span>
                    <span class="font-mono text-4xs text-[var(--ink-3)]">{{ rec.origin || rec.source }}</span>
                    <span v-if="ev.evidence.length > 1">{{ rec.text }}</span>
                  </div>
                  <div class="flex items-center gap-2 shrink-0 text-4xs font-mono text-[var(--ink-3)]">
                    <span v-if="rec.seen_ms">{{ fmtDateTime(rec.seen_ms, activeTz) }}</span>
                    <a v-if="safeHttpUrl(rec.url)" :href="safeHttpUrl(rec.url)" target="_blank" rel="noopener noreferrer" class="hover:text-[var(--accent)] inline-flex items-center gap-0.5">
                      <span>{{ t('common.more') }}</span>
                      <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                      <ExternalLink class="h-3 w-3" aria-hidden="true" />
                    </a>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 舆情快讯流 -->
        <div class="dsh-card overflow-hidden flex flex-col">
          <header class="dsh-card-header flex flex-col items-stretch sm:flex-row sm:items-center sm:justify-between gap-3 min-w-0">
            <div class="w-full sm:w-auto min-w-0 max-w-full overflow-x-auto scrollbar-none -mx-1 px-1 py-0.5" style="-webkit-overflow-scrolling: touch;">
              <div class="seg inline-flex shrink-0 whitespace-nowrap" role="tablist" :aria-label="t('dash.news.feed.source')">
                <button
                  v-for="(f, fi) in sourceFilters"
                  :key="f.key"
                  :ref="setSourceRef(fi)"
                  type="button"
                  role="tab"
                  :aria-selected="selectedSource === f.key"
                  :tabindex="sourceRoving(selectedSource === f.key)"
                  :class="{ 'seg-on': selectedSource === f.key }"
                  @click="selectedSource = f.key"
                  @keydown="onSourceKey($event, fi)"
                >
                  {{ f.label }}
                </button>
              </div>
            </div>

            <div class="flex items-center gap-2.5 justify-between sm:justify-end min-w-0 w-full sm:w-auto">
              <div class="relative flex min-w-0 items-center flex-1 sm:w-60">
                <Search class="absolute left-2.5 h-3.5 w-3.5 text-[var(--ink-3)] pointer-events-none shrink-0" aria-hidden="true" />
                <input
                  v-model="searchQuery"
                  type="search"
                  autocomplete="off"
                  spellcheck="false"
                  :placeholder="t('dash.news.searchPlaceholder')"
                  :aria-label="t('dash.news.searchPlaceholder')"
                  class="pl-8 pr-6 h-8 text-xs font-mono w-full bg-[var(--surface-2)]/80 rounded-md border-0 focus:outline-none focus:ring-2 focus:ring-[var(--ds-color-border-input-focus)] text-[var(--ink-1)]"
                />
              <button
                v-if="searchQuery"
                type="button"
                class="absolute right-1.5 p-0.5 text-[var(--ink-3)] hover:text-[var(--ink-1)] cursor-pointer"
                :aria-label="t('dash.news.clearSearch')"
                @click="searchQuery = ''"
              >
                <X class="h-3 w-3" />
              </button>
            </div>

            <div class="hidden sm:inline-block text-3xs text-[var(--ink-3)] font-mono whitespace-nowrap shrink-0">
              {{ t('dash.news.countNews', undefined, { a: filteredNews.length, b: rawNews.length }) }}
            </div>
          </div>
        </header>

        <BaseEmpty v-if="!filteredNews.length" class="flex-1 flex items-center justify-center py-12" :text="t('dash.news.feed.empty')" />

        <div v-else class="divide-y flex-1" style="border-color: var(--line-1)">
          <article
            v-for="item in filteredNews"
            :key="item.id || item.title"
            class="px-4 sm:px-6 py-5 transition-colors hover:bg-[var(--surface-2)]/50 flex flex-col gap-2.5 border-l-2"
            :class="item.importance === 'high' ? 'border-l-[var(--down)] bg-[var(--down-bg)]/10' : 'border-l-transparent hover:border-l-[var(--ds-color-border-hover)]'"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="num font-mono text-xs font-semibold text-[var(--ink-strong)] whitespace-nowrap">
                  {{ fmtHM(item.timestamp || item.time, activeTz) }}
                </span>

                <span
                  v-if="item.importance === 'high'"
                  class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-bold uppercase text-[var(--down)] bg-[var(--down-bg)] inline-flex items-center gap-1 shrink-0"
                >
                  HIGH
                </span>

                <span
                  v-for="p in (item.platforms || [])"
                  :key="p"
                  class="dsh-pill max-w-full min-w-0 text-4xs font-mono text-[var(--ink-3)] bg-[var(--surface-2)]"
                >
                  <span class="truncate min-w-0">{{ p }}</span>
                </span>

                <button
                  v-for="coin in (item.coins || [])"
                  :key="coin"
                  type="button"
                  class="rounded-xs px-1.5 py-0.5 text-4xs font-mono font-bold cursor-pointer transition-colors shrink-0"
                  :class="selectedCoin === coin ? 'text-[var(--accent)] bg-[var(--accent-bg)]' : 'text-[var(--ink-2)] bg-[var(--surface-2)] hover:text-[var(--ink-strong)]'"
                  :aria-pressed="selectedCoin === coin"
                  :aria-label="t('dash.news.filterCoin', undefined, { sym: coin })"
                  @click="toggleCoinFilter(coin)"
                >
                  ${{ coin }}
                </button>
              </div>

              <a
                v-if="safeHttpUrl(item.url)"
                :href="safeHttpUrl(item.url)"
                target="_blank"
                rel="noopener noreferrer"
                class="relative text-3xs font-mono text-[var(--ink-3)] hover:text-[var(--accent)] inline-flex items-center gap-1 transition-colors px-1 -mx-1 py-1 -my-1 shrink-0 whitespace-nowrap"
              >
                <span>{{ t('common.more') }}</span>
                <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                <ExternalLink class="h-3 w-3" aria-hidden="true" />
              </a>
            </div>

            <div class="max-w-4xl space-y-1.5">
              <h3 class="text-base font-semibold text-[var(--ink-strong)] leading-snug">
                {{ item.title }}
              </h3>
              <p v-if="item.summary && item.summary.trim() !== item.title.trim() && !item.summary.includes(item.title)" class="text-sm text-[var(--ink-2)] leading-body">
                {{ item.summary }}
              </p>
            </div>
          </article>
        </div>
        </div>
      </div>
    </DataGate>
  </div>
</template>

<style scoped>
.sentiment-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 184px), 1fr)); }
@media (max-width: 479px) {
  .sentiment-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
