<script setup lang="ts">
import ReportPanel from './insights/ReportPanel.vue'
import CycleTools from './insights/CycleTools.vue'
import ShareLink from '../../components/base/ShareLink.vue';
/** 系统日志控制台（运行日志流、错误汇聚与 AI 决策卷宗；embedded 时作为子页签隐藏说明保留操作按钮） */
const props = withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
import { useRovingTabs } from '../../composables/useRovingTabs';
import { useApi } from '../../composables/useApi';
import { fmtDateTime, fmtPct } from '../../utils/format';
import {
  LEVEL_RANK,
  extractCriticalIssues,
  logLevelTone as tone,
  parseLogEntries as parseEntries,
  type IssueItem,
  type LogEntry,
  type LogSource,
} from '../../utils/logStreamParser';
import {
  Terminal,
  RefreshCw,
  AlertCircle,
  BrainCircuit,
  Search,
  TrendingUp,
  TrendingDown,
  PauseCircle,
  CheckCircle2,
  Bug,
} from 'lucide-vue-next';
import PageHeader from '../../components/admin/PageHeader.vue';
import CopyButton from '../../components/base/CopyButton.vue';
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import BaseTabs from '../../components/base/BaseTabs.vue';
import BaseDrawer from '../../components/base/BaseDrawer.vue';
const DecisionMarket = defineAsyncComponent(() => import('./strategy/DecisionMarket.vue'));
const AuditPage = defineAsyncComponent(() => import('./AuditPage.vue'));

const { t } = useI18n();
const { activeTz } = useTimezone();
const api = useApi().api;
const route = useRoute();
const router = useRouter();

/* ── 一级主维度切换 (运行流 / 报错汇总 / AI决策 / 操作审计) ── */
type HubTab = 'logs' | 'errors' | 'decisions' | 'audit';

const HUB_TAB_PATHS: Record<HubTab, string> = {
  logs: '/admin/logs',
  errors: '/admin/logs/errors',
  decisions: '/admin/logs/decisions',
  audit: '/admin/logs/audit',
};

function resolveHubTab(raw: unknown): HubTab {
  const v = Array.isArray(raw) ? raw[0] : raw;
  const s = String(v || '').toLowerCase();
  if (s === 'stream' || s === 'logs') return 'logs';
  if (s === 'errors' || s === 'error') return 'errors';
  if (s === 'decisions') return 'decisions';
  if (s === 'audit') return 'audit';
  return 'logs';
}

function resolveHubTabFromRoute(): HubTab {
  if (route.meta?.tab) return resolveHubTab(route.meta.tab);
  return resolveHubTab(route.query.tab);
}

const currentHubTab = ref<HubTab>(resolveHubTabFromRoute());

const hubTabs = computed(() => [
  { key: 'logs', label: t('admin.decisions.hubTabLogs') },
  { key: 'errors', label: t('admin.decisions.hubTabErrors'), count: criticalIssues.value.length || undefined },
  { key: 'decisions', label: t('admin.decisions.hubTabDecisions') },
  { key: 'audit', label: t('admin.audit.tabAudit') },
]);

/* ══════════════════════════════════════════════════
 * 1. 运行日志流 (Runtime Stream)
 * ══════════════════════════════════════════════════ */
const activeLogTab = ref<LogSource>('trader');
const entries = ref<LogEntry[]>([]);
const logLoading = ref(false);
const logError = ref('');

let logRequest = 0;
async function fetchLogStream(type: LogSource) {
  if (logLoading.value && activeLogTab.value === type) return;
  const request = ++logRequest;
  if (activeLogTab.value !== type) entries.value = [];
  activeLogTab.value = type;
  logLoading.value = true;
  logError.value = '';
  try {
    const res = await api(`/api/v1/admin/logs?source=${type}&lines=100`);
    if (request !== logRequest) return;
    const raw: string = res.content || res.lines?.join('\n') || '';
    entries.value = raw ? parseEntries(raw).reverse() : [];
  } catch (e: any) {
    if (request !== logRequest) return;
    entries.value = [];
    logError.value = t('admin.decisions.fetchLogFailed', undefined, { message: e.message });
  } finally {
    if (request === logRequest) logLoading.value = false;
  }
}

// 客户端日志筛选（v-model="query" 维持已有静态测试断言）
const query = ref('');
const levelFilter = ref<'all' | 'warn' | 'error'>('all');

const LOG_TABS = ['trader', 'backend', 'scheduler'] as const;
const { setRef: setLogTabRef, onKeydown: onLogTabKey, roving: logTabRoving } = useRovingTabs(
  () => LOG_TABS.length,
  (i) => { fetchLogStream(LOG_TABS[i]); },
);

const LEVEL_TABS = ['all', 'warn', 'error'] as const;
const { setRef: setLevelRef, onKeydown: onLevelKey, roving: levelRoving } = useRovingTabs(
  () => LEVEL_TABS.length,
  (i) => { levelFilter.value = LEVEL_TABS[i]; },
);

const warnPlusCount = computed(
  () => entries.value.filter((e) => (LEVEL_RANK[e.level] ?? 1) >= 2).length,
);
const errorCount = computed(
  () => entries.value.filter((e) => (LEVEL_RANK[e.level] ?? 1) >= 3).length,
);

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  const min = levelFilter.value === 'error' ? 3 : levelFilter.value === 'warn' ? 2 : -1;
  return entries.value.filter((e) => {
    if ((LEVEL_RANK[e.level] ?? 1) < min) return false;
    if (q && !e.raw.toLowerCase().includes(q)) return false;
    return true;
  });
});

const copyText = computed(() => filtered.value.map((e) => e.raw).join('\n'));

/* ══════════════════════════════════════════════════
 * 2. 系统报错汇总 (Error Center)
 * ══════════════════════════════════════════════════ */
const criticalIssues = ref<IssueItem[]>([]);
const issuesLoading = ref(false);
const issuesError = ref('');
const issueSourceFilter = ref<'all' | 'trader' | 'backend' | 'scheduler'>('all');
const issueSearch = ref('');

const ISSUE_SOURCE_TABS = ['all', 'trader', 'backend', 'scheduler'] as const;
const { setRef: setIssueSourceRef, onKeydown: onIssueSourceKey, roving: issueSourceRoving } = useRovingTabs(
  () => ISSUE_SOURCE_TABS.length,
  (i) => { issueSourceFilter.value = ISSUE_SOURCE_TABS[i]; },
);

async function fetchAllIssues() {
  if (issuesLoading.value) return;
  issuesLoading.value = true;
  issuesError.value = '';
  try {
    const [traderRes, backendRes, schedulerRes] = await Promise.allSettled([
      api('/api/v1/admin/logs?source=trader&lines=200'),
      api('/api/v1/admin/logs?source=backend&lines=200'),
      api('/api/v1/admin/logs?source=scheduler&lines=200'),
    ]);

    const collected: IssueItem[] = [];

    function processSource(res: PromiseSettledResult<any>, source: LogSource, sourceName: string) {
      if (res.status === 'fulfilled') {
        const raw = res.value?.content || res.value?.lines?.join('\n') || '';
        collected.push(...extractCriticalIssues(raw, source, sourceName));
      }
    }

    processSource(traderRes, 'trader', 'Trader');
    processSource(backendRes, 'backend', 'Backend');
    processSource(schedulerRes, 'scheduler', 'Scheduler');

    collected.sort((a, b) => (b.time > a.time ? 1 : b.time < a.time ? -1 : 0));
    criticalIssues.value = collected;
  } catch (e: any) {
    issuesError.value = e.message || '获取报错失败';
  } finally {
    issuesLoading.value = false;
  }
}

const traderIssuesCount = computed(() => criticalIssues.value.filter((e) => e.source === 'trader').length);
const backendIssuesCount = computed(() => criticalIssues.value.filter((e) => e.source === 'backend').length);
const schedulerIssuesCount = computed(() => criticalIssues.value.filter((e) => e.source === 'scheduler').length);

const filteredIssues = computed(() => {
  const q = issueSearch.value.trim().toLowerCase();
  const src = issueSourceFilter.value;
  return criticalIssues.value.filter((e) => {
    if (src !== 'all' && e.source !== src) return false;
    if (!q) return true;
    return e.raw.toLowerCase().includes(q);
  });
});

/* ══════════════════════════════════════════════════
 * 3. AI 决策卷宗 (AI Brain Decisions)
 * ══════════════════════════════════════════════════ */
interface DecisionItem {
  instId: string;
  action: string;
  confidence: number;
  timestamp: string;
  reason: string;
  strategy_version?: string;
  gate_reason?: string;
  gate_blocked?: boolean;
  original_action?: string;
}

const decisionsList = ref<DecisionItem[]>([]);
const decisionsLoading = ref(false);
const decisionsError = ref('');
interface EntryFunnel {
  entries: number; versions: number; shared_entries: number; truncated: boolean;
  counts: Record<string, number>; gate_reasons: Record<string, number>;
  shadow: {
    samples: number; counts: Record<string, number>; mean_bps: Record<string, string>;
    entry_minutes: number; window_minutes: number; cost_bps: string;
  };
}
const entryFunnel = ref<EntryFunnel | null>(null);
const entryStages = ['wait', 'gate_blocked', 'execution_failed', 'pending', 'canceled', 'filled', 'unknown'] as const;
const shadowResults = ['avoided', 'missed', 'flat', 'unfilled', 'pending', 'missing', 'unsupported'] as const;
const gateReview = ref<{ stage: string | null; code: string | null; today: number; yesterday: number; week: number; last_week: number }[]>([]);
const traceCycles = ref<Record<string, any>[]>([]);
const opportunityFunnel = ref<Record<string, any> | null>(null);
const traceDrawerOpen = ref(false);
const traceDetailLoading = ref(false);
const executionByIntent = computed(() => {
  const states = new Map<string, string[]>();
  for (const order of selectedCycleTrace.value?.orders || []) {
    if (!order.intent_id || !order.state) continue;
    const entries = states.get(order.intent_id) ?? [];
    entries.push(order.state);
    states.set(order.intent_id, entries);
  }
  return states;
});
const selectedCycleTrace = ref<Record<string, any> | null>(null);
const traceSymbols = computed(() => {
  const items = selectedCycleTrace.value?.items || [];
  return [...new Set<string>(items.map((item: { inst_id: string }) => item.inst_id).filter(Boolean))];
});
let traceRequest = 0;
const decisionSearch = ref('');
const ACTION_TABS = ['all', 'BUY', 'SELL', 'WAIT', 'blocked'] as const;
const decisionActionFilter = ref<typeof ACTION_TABS[number]>('all');
const actionLabels = { all: 'actionAll', BUY: 'actionBuy', SELL: 'actionSell', WAIT: 'actionWait', blocked: 'traceGateBlocked' };
const { setRef: setActRef, onKeydown: onActKey, roving: actRoving } = useRovingTabs(
  () => ACTION_TABS.length,
  (i) => { decisionActionFilter.value = ACTION_TABS[i]; },
);

async function fetchDecisions() {
  if (decisionsLoading.value) return;
  decisionsLoading.value = true;
  decisionsError.value = '';
  try {
    const [rtRes, trRes, funRes] = await Promise.allSettled([
      api('/api/v1/admin/runtime'),
      api('/api/v1/admin/strategy-workbench/trace/cycles?limit=20'),
      api('/api/v1/admin/strategy-workbench/opportunity-funnel'),
    ]);
    if (rtRes.status === 'fulfilled') {
      const rawList = rtRes.value?.full_decisions || rtRes.value?.decisions || [];
      decisionsList.value = Array.isArray(rawList) ? rawList : [];
    } else {
      decisionsError.value = rtRes.reason?.message || 'load error';
    }
    entryFunnel.value = trRes.status === 'fulfilled' ? trRes.value?.entry_funnel ?? null : null;
    gateReview.value = trRes.status === 'fulfilled' ? trRes.value?.gate_review ?? [] : [];
    if (trRes.status === 'fulfilled') {
      traceCycles.value = Array.isArray(trRes.value?.cycles) ? trRes.value.cycles : [];
    }
    if (funRes.status === 'fulfilled' && funRes.value && typeof funRes.value === 'object') {
      opportunityFunnel.value = funRes.value;
    }
  } catch (e: any) {
    decisionsError.value = e.message || 'load error';
  } finally {
    decisionsLoading.value = false;
  }
}

async function openCycleTrace(cycleId: string) {
  if (!cycleId) return;
  const request = ++traceRequest;
  traceDrawerOpen.value = true;
  traceDetailLoading.value = true;
  selectedCycleTrace.value = null;
  try {
    const detail = await api(
      `/api/v1/admin/strategy-workbench/trace/cycles/${encodeURIComponent(cycleId)}`,
    );
    if (request === traceRequest) selectedCycleTrace.value = detail;
  } catch {
    // The drawer displays the empty state when the cycle is unavailable.
  } finally {
    if (request === traceRequest) traceDetailLoading.value = false;
  }
}

function decisionAskQuery(d: DecisionItem): Record<string, string> {
  return {
    label: `${d.instId} ${d.action}`,
    prompt: t('admin.decisions.decisionAskAgentPrompt', undefined, {
      inst: d.instId,
      time: d.timestamp || '--',
      action: d.action,
      reason: d.gate_reason || d.reason || '--',
    }),
  };
}

function decisionTab(d: DecisionItem) {
  if (d.gate_blocked) return 'blocked';
  const action = d.action?.toUpperCase();
  if (action?.includes('BUY')) return 'BUY';
  if (action?.includes('SELL')) return 'SELL';
  return 'WAIT';
}

const tabCounts = computed(() => {
  const counts = { all: decisionsList.value.length, BUY: 0, SELL: 0, WAIT: 0, blocked: 0 };
  for (const d of decisionsList.value) counts[decisionTab(d)]++;
  return counts;
});

const filteredDecisions = computed(() => {
  const q = decisionSearch.value.trim().toLowerCase();
  const act = decisionActionFilter.value;
  return decisionsList.value.filter((d) => {
    const actionMatch = act === 'all' || decisionTab(d) === act;
    if (!actionMatch) return false;
    if (!q) return true;
    const text = `${d.instId} ${d.original_action ?? ""} ${d.action} ${d.reason} ${d.gate_reason ?? ""}`.toLowerCase();
    return text.includes(q);
  });
});

function decisionActionTone(action: string): string {
  const u = String(action || '').toUpperCase();
  if (u.includes('BUY') || u.includes('LONG')) return 'badge-up';
  if (u.includes('SELL') || u.includes('SHORT')) return 'badge-down';
  return 'badge-warn';
}

function decisionActionIcon(action: string) {
  const u = String(action || '').toUpperCase();
  if (u.includes('BUY') || u.includes('LONG')) return TrendingUp;
  if (u.includes('SELL') || u.includes('SHORT')) return TrendingDown;
  return PauseCircle;
}

/* ══════════════════════════════════════════════════
 * 初始化与路由侦听
 * ══════════════════════════════════════════════════ */
function handleRefresh() {
  if (currentHubTab.value === 'logs') {
    fetchLogStream(activeLogTab.value);
  } else if (currentHubTab.value === 'errors') {
    fetchAllIssues();
  } else if (currentHubTab.value === 'decisions') {
    fetchDecisions();
  }
}

function loadHubTabData(tab: HubTab) {
  if (tab === 'logs' && !entries.value.length) {
    fetchLogStream(activeLogTab.value);
  } else if (tab === 'errors' && !criticalIssues.value.length) {
    fetchAllIssues();
  } else if (tab === 'decisions' && !decisionsList.value.length) {
    fetchDecisions();
  }
}

function stripTabQuery() {
  const query = { ...route.query };
  delete query.tab;
  return query;
}

watch(currentHubTab, (tab) => {
  loadHubTabData(tab);
  if (route.meta?.navKey === 'admin-logs') {
    const targetPath = HUB_TAB_PATHS[tab];
    if (route.path !== targetPath || route.query.tab !== undefined) {
      void router.replace({ path: targetPath, query: stripTabQuery() });
    }
  }
});

function syncRouteTab() {
  if (route.meta?.navKey !== 'admin-logs') return;
  const rawQueryTab = typeof route.query.tab === 'string' ? route.query.tab.toLowerCase() : '';
  if (rawQueryTab) {
    const tab = resolveHubTab(rawQueryTab);
    currentHubTab.value = tab;
    loadHubTabData(tab);
    void router.replace({ path: HUB_TAB_PATHS[tab], query: stripTabQuery() });
    return;
  }
  const tab = resolveHubTabFromRoute();
  currentHubTab.value = tab;
  loadHubTabData(tab);
}

watch([() => route.meta?.tab, () => route.query.tab], syncRouteTab);

watch(
  () => route.query.cycle_id,
  (cycleId) => {
    if (route.meta?.navKey === 'admin-logs' && typeof cycleId === 'string') {
      void openCycleTrace(cycleId.trim());
    }
  },
  { immediate: true },
);

onMounted(() => {
  syncRouteTab();
});
</script>

<template>
  <div class="dc">
    <PageHeader :embedded="props.embedded" :title="t('admin.decisions.title')">
      <template #actions>
        <ShareLink :path="HUB_TAB_PATHS[currentHubTab]" />
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          v-if="currentHubTab !== 'audit'"
          :disabled="logLoading || issuesLoading || decisionsLoading"
          @click="handleRefresh"
        >
          <RefreshCw
            :size="14"
            :class="(logLoading || issuesLoading || decisionsLoading) && 'animate-spin shrink-0'"
          />
          <span>{{ t('common.refresh') }}</span>
        </button>
      </template>
    </PageHeader>

    <!-- ══ 主维度选项卡：运行日志 / 报错汇总 / AI决策 / 操作审计 ══ -->
    <BaseTabs
      v-model="currentHubTab"
      :items="hubTabs"
      :label="t('admin.decisions.hubAria')"
      baseId="dc"
    />

    <ReportPanel v-if="currentHubTab === 'decisions'" mode="orders" />

    <!-- ══════════════════════════════════════════════════
         视图 1：三路系统运行日志控制台
         ══════════════════════════════════════════════════ -->
    <div v-if="currentHubTab === 'logs'" id="dc-panel-logs" role="tabpanel" aria-labelledby="dc-tab-logs" tabindex="0" class="dc-panel">
      <section class="card dc-console">
        <header class="card-head dc-head">
        <div class="dc-head-left">
          <h2 class="card-title"><Terminal :size="14" />{{ t('admin.decisions.hubTabLogs') }}</h2>
          <span class="badge">{{ t('admin.decisions.latestFirst') }}</span>
        </div>

        <div class="seg" role="tablist" :aria-label="t('admin.decisions.logSourceAria')">
          <button
            type="button"
            role="tab"
            :ref="setLogTabRef(0)"
            :aria-selected="activeLogTab === 'trader'"
            :tabindex="logTabRoving(activeLogTab === 'trader')"
            :class="{ 'seg-on': activeLogTab === 'trader' }"
            @click="fetchLogStream('trader')"
            @keydown="onLogTabKey($event, 0)"
          >
            {{ t('admin.decisions.tabTrader') }}
          </button>
          <button
            type="button"
            role="tab"
            :ref="setLogTabRef(1)"
            :aria-selected="activeLogTab === 'backend'"
            :tabindex="logTabRoving(activeLogTab === 'backend')"
            :class="{ 'seg-on': activeLogTab === 'backend' }"
            @click="fetchLogStream('backend')"
            @keydown="onLogTabKey($event, 1)"
          >
            {{ t('admin.decisions.tabBackend') }}
          </button>
          <button
            type="button"
            role="tab"
            :ref="setLogTabRef(2)"
            :aria-selected="activeLogTab === 'scheduler'"
            :tabindex="logTabRoving(activeLogTab === 'scheduler')"
            :class="{ 'seg-on': activeLogTab === 'scheduler' }"
            @click="fetchLogStream('scheduler')"
            @keydown="onLogTabKey($event, 2)"
          >
            {{ t('admin.decisions.tabScheduler') }}
          </button>
        </div>
      </header>

      <!-- 工具条：内容 + 级别 + 计数 + 复制 -->
      <div class="dc-tools">
        <input
          v-model="query"
          type="search"
          autocomplete="off"
          spellcheck="false"
          class="field dc-search"
          :aria-label="t('admin.decisions.searchPlaceholder')"
          :placeholder="t('admin.decisions.searchPlaceholder')"
        />

        <div class="seg" role="tablist" :aria-label="t('admin.decisions.logLevelAria')">
          <button
            type="button"
            role="tab"
            :ref="setLevelRef(0)"
            :aria-selected="levelFilter === 'all'"
            :tabindex="levelRoving(levelFilter === 'all')"
            :class="{ 'seg-on': levelFilter === 'all' }"
            @click="levelFilter = 'all'"
            @keydown="onLevelKey($event, 0)"
          >
            {{ t('admin.decisions.filterAll') }}
            <span class="dc-seg-n num">{{ entries.length }}</span>
          </button>
          <button
            type="button"
            role="tab"
            :ref="setLevelRef(1)"
            :aria-selected="levelFilter === 'warn'"
            :tabindex="levelRoving(levelFilter === 'warn')"
            :class="{ 'seg-on': levelFilter === 'warn' }"
            @click="levelFilter = 'warn'"
            @keydown="onLevelKey($event, 1)"
          >
            {{ t('admin.decisions.filterWarn') }}
            <span class="dc-seg-n num">{{ warnPlusCount }}</span>
          </button>
          <button
            type="button"
            role="tab"
            :ref="setLevelRef(2)"
            :aria-selected="levelFilter === 'error'"
            :tabindex="levelRoving(levelFilter === 'error')"
            :class="{ 'seg-on': levelFilter === 'error' }"
            @click="levelFilter = 'error'"
            @keydown="onLevelKey($event, 2)"
          >
            {{ t('admin.decisions.filterError') }}
            <span class="dc-seg-n num">{{ errorCount }}</span>
          </button>
        </div>

        <div class="dc-tools-right">
          <span class="dc-count num">
            {{ t('admin.decisions.entriesCount', undefined, { n: filtered.length }) }}
          </span>
          <CopyButton :text="copyText" />
        </div>
      </div>

      <!-- 日志体 -->
      <div class="dc-body">
        <!-- 首屏加载 -->
        <div v-if="logLoading && !entries.length" class="dc-skel">
          <BaseLoadingAnnounce />
          <div v-for="i in 14" :key="i" class="skeleton skeleton-text" :style="{ width: 40 + ((i * 37) % 55) + '%' }" />
        </div>

        <!-- 拉取失败 -->
        <div v-else-if="logError" role="alert" class="state-block is-error">
          <span class="state-icon"><AlertCircle :size="17" /></span>
          <p class="state-title">{{ t('common.loadFailed') }}</p>
          <p class="state-desc">{{ logError }}</p>
          <button
            type="button"
            class="btn btn-ghost btn-sm mt-1"
            :disabled="logLoading"
            @click="fetchLogStream(activeLogTab)"
          >
            <RefreshCw :size="14" :class="logLoading && 'animate-spin shrink-0'" />
            <span>{{ t('common.retry') }}</span>
          </button>
        </div>

        <!-- 无日志 -->
        <div v-else-if="!entries.length" class="state-block">
          <span class="state-icon"><Terminal :size="17" /></span>
          <p class="state-title">{{ t('admin.decisions.noLiveLogs') }}</p>
          <p class="state-desc">{{ t('admin.decisions.pullingLogs') }}</p>
        </div>

        <!-- 筛选无命中 -->
        <div v-else-if="!filtered.length" class="state-block">
          <span class="state-icon"><Terminal :size="17" /></span>
          <p class="state-title">{{ t('admin.decisions.filterNoMatch') }}</p>
        </div>

        <!-- 结构化日志行 -->
        <div v-else class="dc-lines">
          <article
            v-for="e in filtered"
            :key="e.key"
            class="dc-entry"
            :class="tone(e.level)"
          >
            <time class="dc-time">{{ e.time ? e.time.slice(11) : '--:--:--' }}</time>
            <span class="dc-level">{{ e.level || 'LOG' }}</span>
            <div class="dc-msg">
              <p class="dc-msg-head">{{ e.msg }}</p>
              <p v-for="(x, i) in e.extra" :key="i" class="dc-msg-cont">{{ x }}</p>
            </div>
          </article>
        </div>
      </div>
    </section>
    </div>

    <!-- ══════════════════════════════════════════════════
         视图 2：全系统报错汇总大盘 (Error Center)
         ══════════════════════════════════════════════════ -->
    <div v-else-if="currentHubTab === 'errors'" id="dc-panel-errors" role="tabpanel" aria-labelledby="dc-tab-errors" tabindex="0" class="dc-panel">
    <section class="card flex flex-col flex-1 min-h-[400px]">
      <header class="card-head dc-head">
        <div class="dc-head-left">
          <h2 class="card-title text-rose-400"><Bug :size="14" />{{ t('admin.decisions.errorsTitle') }}</h2>
          <span class="badge badge-down mono">{{ t('admin.decisions.errorsCount', undefined, { n: criticalIssues.length }) }}</span>
        </div>

        <!-- 报错来源过滤 -->
        <div class="seg" role="tablist" :aria-label="t('admin.decisions.errorSourceAria')">
          <button
            v-for="(src, i) in ISSUE_SOURCE_TABS"
            :key="src"
            type="button"
            role="tab"
            :ref="setIssueSourceRef(i)"
            :aria-selected="issueSourceFilter === src"
            :tabindex="issueSourceRoving(issueSourceFilter === src)"
            :class="{ 'seg-on': issueSourceFilter === src }"
            @click="issueSourceFilter = src"
            @keydown="onIssueSourceKey($event, i)"
          >
            {{ src === 'all' ? t('admin.decisions.errorAll') : src === 'trader' ? t('admin.decisions.errorTrader') : src === 'backend' ? t('admin.decisions.errorBackend') : t('admin.decisions.errorScheduler') }}
            <span
              class="dc-seg-n num"
              :class="{ 'text-rose-400': (src === 'all' ? criticalIssues.length : src === 'trader' ? traderIssuesCount : src === 'backend' ? backendIssuesCount : schedulerIssuesCount) > 0 }"
            >
              {{ src === 'all' ? criticalIssues.length : src === 'trader' ? traderIssuesCount : src === 'backend' ? backendIssuesCount : schedulerIssuesCount }}
            </span>
          </button>
        </div>
      </header>

      <div class="dc-tools">
        <div class="relative flex-1 max-w-md">
          <Search :size="14" class="absolute left-2.5 top-1/2 -translate-y-1/2 text-zinc-500 pointer-events-none" />
          <input
            v-model="issueSearch"
            type="search"
            autocomplete="off"
            spellcheck="false"
            class="field pl-8 w-full text-sm"
            :placeholder="t('admin.decisions.searchErrorsPlaceholder')"
            :aria-label="t('admin.decisions.searchErrorsAria')"
          />
        </div>
        <div class="ms-auto text-xs text-zinc-400">
          {{ t('admin.decisions.matchCount', undefined, { n: filteredIssues.length }) }}
        </div>
      </div>

      <div class="p-4 flex-1 overflow-y-auto">
        <div v-if="issuesLoading && !criticalIssues.length" class="space-y-3">
          <BaseLoadingAnnounce />
          <div v-for="i in 4" :key="i" class="skeleton h-20 rounded-xl" />
        </div>

        <div v-else-if="issuesError" role="alert" class="state-block is-error">
          <span class="state-icon"><AlertCircle :size="17" /></span>
          <p class="state-title">{{ t('common.loadFailed') }}</p>
          <p class="state-desc">{{ issuesError }}</p>
          <button
            type="button"
            class="btn btn-ghost btn-sm mt-1"
            :disabled="issuesLoading"
            @click="fetchAllIssues"
          >
            <RefreshCw :size="14" :class="issuesLoading && 'animate-spin shrink-0'" />
            <span>{{ t('common.retry') }}</span>
          </button>
        </div>

        <!-- 0 报错健康态 -->
        <div
          v-else-if="!criticalIssues.length"
          class="flex flex-col items-center justify-center py-12 px-6 text-center"
        >
          <div class="w-12 h-12 rounded-full bg-[var(--up-bg)] flex items-center justify-center mb-3">
            <CheckCircle2 :size="24" class="text-[var(--up)]" />
          </div>
          <h3 class="text-base font-semibold text-[var(--ink-strong)] mb-1">
            {{ t('admin.decisions.errorsEmpty') }}
          </h3>
          <p class="text-sm text-[var(--ink-2)] max-w-md">
            {{ t('admin.decisions.errorsEmptyDesc') }}
          </p>
        </div>

        <!-- 搜索无命中 -->
        <BaseEmpty
          v-else-if="!filteredIssues.length"
          :text="t('admin.decisions.filterNoMatch')"
        />

        <!-- 报错列表 -->
        <div v-else class="divide-y divide-[var(--line-1)]">
          <article
            v-for="item in filteredIssues"
            :key="item.key"
            class="py-3.5 first:pt-0 last:pb-0 border-l-2 border-[var(--down)] pl-3 flex flex-col gap-2.5 transition-colors"
          >
            <div class="flex items-center justify-between gap-3 flex-wrap">
              <div class="flex items-center gap-2">
                <span class="badge badge-down font-mono font-bold">{{ item.level }}</span>
                <span class="badge font-mono">{{ item.sourceName }}</span>
                <time class="text-xs font-mono text-[var(--ink-2)]">{{ item.time || '--' }}</time>
              </div>
              <CopyButton :text="item.raw" :title="t('admin.decisions.copyError')" />
            </div>

            <!-- 主错误行 -->
            <p class="text-sm font-mono text-[var(--down)] font-medium break-all whitespace-pre-wrap leading-relaxed">
              {{ item.msg }}
            </p>

            <!-- 附加堆栈 (如果有) -->
            <div
              v-if="item.extra && item.extra.length"
              class="pl-3 border-l border-[var(--line-1)] font-mono text-xs text-[var(--ink-2)] overflow-x-auto whitespace-pre leading-relaxed"
            >
              <div v-for="(ex, ei) in item.extra" :key="ei">{{ ex }}</div>
            </div>
          </article>
        </div>
      </div>
    </section>
    </div>

    <!-- ══════════════════════════════════════════════════
         视图 3：AI 决策卷宗 (AI Brain Decisions)
         ══════════════════════════════════════════════════ -->
    <div v-else-if="currentHubTab === 'decisions'" id="dc-panel-decisions" role="tabpanel" aria-labelledby="dc-tab-decisions" tabindex="0" class="dc-panel">
    <section class="card flex flex-col flex-1 min-h-[400px]">
      <header class="card-head dc-head">
        <div class="dc-head-left">
          <h2 class="card-title"><BrainCircuit :size="14" />{{ t('admin.decisions.decisionsTitle') }}</h2>
          <span class="badge mono">{{ t('admin.decisions.cyclesCount', undefined, { n: decisionsList.length }) }}</span>
        </div>

        <!-- 动作过滤器 -->
        <div class="seg" role="tablist" :aria-label="t('admin.decisions.actionFilterAria')">
          <button
            v-for="(act, i) in ACTION_TABS"
            :key="act"
            type="button"
            role="tab"
            :ref="setActRef(i)"
            :aria-selected="decisionActionFilter === act"
            :tabindex="actRoving(decisionActionFilter === act)"
            :class="{ 'seg-on': decisionActionFilter === act }"
            @click="decisionActionFilter = act"
            @keydown="onActKey($event, i)"
          >
            {{ t(`admin.decisions.${actionLabels[act]}`) }}
            <span
              class="dc-seg-n num"
              :class="{ 'text-emerald-400': act === 'BUY', 'text-rose-400': act === 'SELL' }"
            >
              {{ tabCounts[act] }}
            </span>
          </button>
        </div>
      </header>

      <div class="dc-tools">
        <div class="relative flex-1 max-w-md">
          <Search :size="14" class="absolute left-2.5 top-1/2 -translate-y-1/2 text-zinc-500 pointer-events-none" />
          <input
            v-model="decisionSearch"
            type="search"
            autocomplete="off"
            spellcheck="false"
            class="field pl-8 w-full text-sm"
            :placeholder="t('admin.decisions.searchDecisionsPlaceholder')"
            :aria-label="t('admin.decisions.searchDecisionsAria')"
          />
        </div>
        <div class="ms-auto text-xs text-zinc-400">
          {{ t('admin.decisions.matchCount', undefined, { n: filteredDecisions.length }) }}
        </div>
      </div>

      <div class="p-4 flex-1 overflow-y-auto">
        <div v-if="decisionsLoading && !decisionsList.length" class="space-y-3">
          <BaseLoadingAnnounce />
          <div v-for="i in 4" :key="i" class="skeleton h-24 rounded-xl" />
        </div>

        <div v-else-if="decisionsError" role="alert" class="state-block is-error">
          <span class="state-icon"><AlertCircle :size="17" /></span>
          <p class="state-title">{{ t('common.loadFailed') }}</p>
          <p class="state-desc">{{ decisionsError }}</p>
          <button
            type="button"
            class="btn btn-ghost btn-sm mt-1"
            :disabled="decisionsLoading"
            @click="fetchDecisions"
          >
            <RefreshCw :size="14" :class="decisionsLoading && 'animate-spin shrink-0'" />
            <span>{{ t('common.retry') }}</span>
          </button>
        </div>

        <BaseEmpty
          v-else-if="!filteredDecisions.length"
          :text="t('admin.decisions.decisionsEmpty')"
        />

        <div v-else class="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div
            v-for="(d, idx) in filteredDecisions"
            :key="idx"
            class="border-t border-[var(--line-1)] pt-3.5 flex flex-col justify-between transition-colors"
          >
            <div>
              <div class="flex items-center justify-between gap-2 mb-2">
                <div class="flex items-center gap-2 flex-wrap">
                  <span class="font-mono font-bold text-base text-[var(--ink-strong)]">{{ d.instId }}</span>
                  <span class="badge" :class="decisionActionTone(d.action)">
                    <component :is="decisionActionIcon(d.action)" :size="11" class="inline -mt-0.5 me-0.5" />
                    <template v-if="d.gate_blocked && d.original_action && d.original_action !== d.action">{{ d.original_action }} → </template>{{ d.action }}
                  </span>
                  <span v-if="d.strategy_version" class="badge mono">{{ String(d.strategy_version).slice(0, 8) }}</span>
                  <span v-if="d.gate_blocked || d.gate_reason" class="badge badge-warn mono">
                    {{ d.gate_reason || t('admin.decisions.traceGateBlocked') }}
                  </span>
                </div>
                <time class="text-xs font-mono text-[var(--ink-2)]">{{ d.timestamp ? fmtDateTime(d.timestamp, activeTz).slice(5) : '--' }}</time>
              </div>

              <!-- 决策理由与推演 -->
              <p class="text-sm text-[var(--ink-1)] leading-relaxed line-clamp-3 mb-3">
                {{ d.reason || t('admin.decisions.noDecisionsReason') }}
              </p>
            </div>

            <!-- 置信度进度条与深链问主脑 -->
            <div class="pt-2 border-t border-[var(--line-1)] flex items-center justify-between gap-3 text-xs font-mono">
              <span class="text-[var(--ink-2)]">{{ t('admin.decisions.confidence') }}</span>
              <div class="flex items-center gap-2 flex-1 max-w-[140px]">
                <div class="flex-1 h-1.5 rounded-full bg-[var(--surface-3)] overflow-hidden">
                  <div
                    class="h-full bg-[var(--up)] rounded-full"
                    :style="{ width: `${Math.min(100, Math.max(0, (d.confidence || 0) * 100))}%` }"
                  />
                </div>
                <span class="font-bold text-[var(--ink-strong)]">{{ fmtPct(d.confidence || 0) }}</span>
              </div>
              <RouterLink :to="{ path: '/admin/agent', query: decisionAskQuery(d) }" class="btn btn-ghost btn-sm">
                {{ t('admin.decisions.decisionAskAgent') }}
              </RouterLink>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section v-if="entryFunnel" class="card">
      <header class="card-head dc-head">
        <h2 class="card-title">{{ t('admin.decisions.entryTitle') }}</h2>
        <span class="badge mono">{{ t('admin.decisions.entryScope', undefined, {
          total: entryFunnel.entries, versions: entryFunnel.versions, shared: entryFunnel.shared_entries,
        }) }}</span>
      </header>
      <div class="p-4 space-y-3">
        <p v-if="entryFunnel.truncated" class="badge badge-warn">{{ t('admin.decisions.entryLimited') }}</p>
        <dl class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-3">
          <div v-for="key in entryStages" :key="key">
            <dt class="text-xs text-[var(--ink-2)]">{{ t(`admin.decisions.entryStage.${key}`) }}</dt>
            <dd class="text-xl mono num font-semibold">{{ entryFunnel.counts[key] ?? 0 }}</dd>
          </div>
        </dl>
        <p v-if="entryFunnel.counts.gate_blocked" class="text-sm">{{ t('admin.decisions.entryReasons', undefined, {
          direction: entryFunnel.gate_reasons.direction ?? 0, watch: entryFunnel.gate_reasons.watch ?? 0,
          other: entryFunnel.gate_reasons.other ?? 0,
        }) }}</p>
        <div v-if="entryFunnel.shadow.samples" class="space-y-2 border-t border-[var(--line-1)] pt-3">
          <h3 class="font-semibold">{{ t('admin.decisions.shadowEntries', undefined, { count: entryFunnel.shadow.samples }) }}</h3>
          <div class="flex flex-wrap gap-2">
            <span v-for="key in shadowResults" :key="key" class="badge mono">
              {{ t(`admin.decisions.shadowOutcome.${key}`) }} {{ entryFunnel.shadow.counts[key] ?? 0 }}
              <template v-if="entryFunnel.shadow.mean_bps[key]">
                · {{ t('admin.decisions.shadowMean') }} {{ entryFunnel.shadow.mean_bps[key] }} bp
              </template>
            </span>
          </div>
          <p class="text-xs text-[var(--ink-2)]">{{ t('admin.decisions.shadowRules', undefined, {
            entry: entryFunnel.shadow.entry_minutes, window: entryFunnel.shadow.window_minutes, cost: entryFunnel.shadow.cost_bps,
          }) }}</p>
        </div>
      </div>
    </section>

    <section v-if="opportunityFunnel?.has_report" class="card">
      <header class="card-head dc-head">
        <div class="dc-head-left">
          <h2 class="card-title">{{ t('admin.decisions.funnelTitle') }}</h2>
          <span v-if="opportunityFunnel.tokens_saved" class="badge badge-up mono">
            {{ t('admin.decisions.funnelTokensSaved') }}
          </span>
        </div>
        <div class="flex items-center gap-2 mono text-xs">
          <span class="badge">{{ t('admin.decisions.funnelGenerated', undefined, { count: opportunityFunnel.metrics?.generated_count ?? (opportunityFunnel.funnel || []).length }) }}</span>
          <span class="badge badge-up">{{ t('admin.decisions.funnelSelected', undefined, { count: opportunityFunnel.metrics?.selected_count ?? 0 }) }}</span>
          <span class="badge badge-warn">{{ t('admin.decisions.funnelRejected', undefined, { count: opportunityFunnel.metrics?.rejected_count ?? 0 }) }}</span>
        </div>
      </header>
      <div v-if="(opportunityFunnel.funnel || []).length" class="p-4 overflow-x-auto">
        <table class="table" :aria-label="t('admin.decisions.funnelTitle')">
          <thead>
            <tr>
              <th scope="col">Symbol</th>
              <th scope="col">Playbook</th>
              <th scope="col">Net Edge / R:R</th>
              <th scope="col">Style / Veto</th>
              <th scope="col">Status</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="fi in opportunityFunnel.funnel.slice(0, 16)" :key="fi.candidate_id">
              <th scope="row" class="mono">{{ fi.inst_id }} · {{ fi.direction }}</th>
              <td class="mono">{{ fi.playbook }}</td>
              <td class="mono num">{{ Number(fi.expected_net_edge_bps || 0).toFixed(1) }} bps · {{ Number(fi.net_rr || 0).toFixed(2) }}R</td>
              <td class="mono">{{ fi.execution_style }} / {{ fi.veto_verdict }}</td>
              <td class="mono">
                <span class="badge" :class="fi.selected ? 'badge-up' : 'badge-warn'">
                  {{ fi.selected ? fi.funnel_stage : (fi.reject_code || fi.funnel_stage) }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="p-4">
        <BaseEmpty :text="t('admin.decisions.funnelEmpty')" />
      </div>
    </section>

    <section class="card">
      <header class="card-head dc-head">
        <h2 class="card-title">{{ t('admin.decisions.traceCyclesTitle') }}</h2>
        <span class="badge mono num">{{ traceCycles.length }}</span>
      </header>
      <details v-if="gateReview.length" class="p-4 overflow-x-auto">
        <summary>{{ t('admin.decisions.gateReview') }}</summary>
        <table class="table" :aria-label="t('admin.decisions.gateReview')">
          <thead><tr>
            <th scope="col">{{ t('admin.decisions.traceRejectReason') }}</th>
            <th v-for="period in ['today','yesterday','week','last_week']" :key="period" scope="col">{{ t(`dash.ledger.periods.${period}`) }}</th>
          </tr></thead>
          <tbody><tr v-for="row in gateReview" :key="JSON.stringify([row.stage, row.code])">
            <th scope="row">{{ row.stage || '—' }} · {{ row.code || '—' }}</th>
            <td>{{ row.today }}</td><td>{{ row.yesterday }}</td><td>{{ row.week }}</td><td>{{ row.last_week }}</td>
          </tr></tbody>
        </table>
      </details>
      <div v-if="traceCycles.length" class="p-4 overflow-x-auto">
        <table class="table" :aria-label="t('admin.decisions.traceCyclesTitle')">
          <thead>
            <tr>
              <th scope="col">{{ t('admin.decisions.traceCycleId') }}</th>
              <th scope="col">{{ t('admin.decisions.traceVersion') }}</th>
              <th scope="col">{{ t('admin.decisions.traceTrigger') }}</th>
              <th scope="col">{{ t('admin.decisions.traceMacro') }}</th>
              <th scope="col">{{ t('admin.decisions.traceItemsOrders') }}</th>
              <th scope="col">{{ t('admin.decisions.traceTokens') }}</th>
              <th scope="col">{{ t('admin.decisions.traceInspectBtn') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="cyc in traceCycles" :key="cyc.cycle_id">
              <th scope="row" class="mono">{{ String(cyc.cycle_id).slice(0, 12) }}</th>
              <td class="mono">{{ cyc.strategy_version_id ? String(cyc.strategy_version_id).slice(0, 8) : 'default' }} · {{ cyc.strategy_schema || 'legacy' }}</td>
              <td class="mono">
                <span v-if="cyc.trigger_type === 'news_event'" class="badge badge-accent">
                  {{ t('admin.decisions.traceTriggerNewsEvent') }}
                </span>
                <span v-else>{{ cyc.trigger_type }}</span>
              </td>
              <td>{{ cyc.macro_assessment || '—' }}</td>
              <td class="mono num">{{ cyc.item_count ?? 0 }} / {{ cyc.order_count ?? 0 }}</td>
              <td class="mono num">{{ (cyc.tokens_in || 0) + (cyc.tokens_out || 0) }}</td>
              <td>
                <div class="flex items-center gap-2">
                  <button type="button" class="btn btn-ghost btn-sm" @click="openCycleTrace(cyc.cycle_id)">
                    {{ t('admin.decisions.traceInspectBtn') }}
                  </button>
                  <RouterLink :to="{ path: '/admin/agent', query: { cycle_id: cyc.cycle_id } }" class="btn btn-ghost btn-sm">
                    {{ t('admin.decisions.traceAskAgent') }}
                  </RouterLink>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="p-4">
        <BaseEmpty :text="t('admin.decisions.traceCyclesEmpty')" />
      </div>
    </section>

    <BaseDrawer
      :open="traceDrawerOpen"
      width="640px"
      :title="t('admin.decisions.traceDrawerTitle')"
      :subtitle="selectedCycleTrace?.cycle?.cycle_id || ''"
      @close="traceDrawerOpen = false"
    >
      <ShareLink v-if="selectedCycleTrace?.cycle" path="/admin/logs/decisions"
        :query="{ cycle_id: String(selectedCycleTrace.cycle.cycle_id) }" />
      <BaseLoadingAnnounce :loading="traceDetailLoading" />
      <div v-if="selectedCycleTrace?.cycle" class="space-y-4">
        <div class="grid grid-cols-2 gap-3 text-xs font-mono">
          <div>{{ t('admin.decisions.traceVersion') }}: {{ selectedCycleTrace.cycle.strategy_version_id || 'default' }}</div>
          <div>{{ t('admin.decisions.traceSchema') }}: {{ selectedCycleTrace.cycle.strategy_schema || 'legacy' }}</div>
          <div>
            {{ t('admin.decisions.traceTrigger') }}:
            <span v-if="selectedCycleTrace.cycle.trigger_type === 'news_event'" class="badge badge-accent">
              {{ t('admin.decisions.traceTriggerNewsEvent') }}
            </span>
            <span v-else>{{ selectedCycleTrace.cycle.trigger_type }}</span>
          </div>
          <div>{{ t('admin.decisions.traceMacro') }}: {{ selectedCycleTrace.cycle.macro_assessment || '—' }}</div>
          <div v-if="selectedCycleTrace.cycle.decision_context_hash" class="truncate" :title="selectedCycleTrace.cycle.decision_context_hash">
            Context Hash: {{ String(selectedCycleTrace.cycle.decision_context_hash).slice(0, 12) }}
          </div>
        </div>

        <div
          v-if="(() => { try { const a = JSON.parse(selectedCycleTrace.cycle.injected_lesson_ids_json || '[]'); return Array.isArray(a) && a.length > 0; } catch { return false; } })()"
          class="flex flex-wrap items-center gap-1.5 text-xs"
        >
          <span class="text-[var(--ink-3)] font-mono">Trace 2.0 Lessons:</span>
          <RouterLink
            v-for="lid in (() => { try { return JSON.parse(selectedCycleTrace.cycle.injected_lesson_ids_json || '[]'); } catch { return []; } })()"
            :key="String(lid)"
            to="/admin/strategy/evolution"
            class="badge badge-accent mono no-underline"
            @click="traceDrawerOpen = false"
          >
            {{ lid }}
          </RouterLink>
        </div>

        <div v-if="(selectedCycleTrace.cycle.news_events || []).length" class="space-y-1.5">
          <h4 class="text-xs font-semibold">
            {{ t('admin.decisions.traceNewsEventsTitle', undefined, { count: selectedCycleTrace.cycle.news_events.length }) }}
          </h4>
          <div class="space-y-1">
            <div v-for="nev in selectedCycleTrace.cycle.news_events" :key="nev.evidence_ref" class="text-xs p-2 rounded-xs bg-[var(--surface-2)]/60 space-y-0.5">
              <div class="flex flex-wrap items-center gap-2 font-mono text-3xs">
                <span class="badge badge-accent">{{ nev.evidence_ref }}</span>
                <span>{{ nev.topic }}</span>
                <span>{{ nev.reason }}</span>
                <span v-if="(nev.assets || []).length">{{ nev.assets.join(', ') }}</span>
              </div>
              <p v-if="nev.headline" class="text-[var(--ink-2)]">{{ nev.headline }}</p>
            </div>
          </div>
        </div>

        <CycleTools :key="selectedCycleTrace.cycle.cycle_id" :cycle="selectedCycleTrace.cycle.cycle_id" :symbols="traceSymbols" />
        <DecisionMarket v-if="traceSymbols.length" :key="selectedCycleTrace.cycle.cycle_id"
          :cycle-id="selectedCycleTrace.cycle.cycle_id" :symbols="traceSymbols" :positions="selectedCycleTrace.positions || []" />
        <div v-if="(selectedCycleTrace.items || []).length" class="space-y-2 overflow-x-auto">
          <h4 class="text-xs font-semibold">{{ t('admin.decisions.traceItemsTitle', undefined, { count: selectedCycleTrace.items.length }) }}</h4>
          <table class="table" :aria-label="t('admin.decisions.traceItemsTitle', undefined, { count: selectedCycleTrace.items.length })">
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Action</th>
                <th scope="col">Setup</th>
                <th scope="col">{{ t('admin.decisions.traceRegime') }}</th>
                <th scope="col">{{ t('admin.decisions.traceConfidencePair') }}</th>
                <th scope="col">Net R:R</th>
                <th scope="col">{{ t('admin.decisions.traceVotes') }}</th>
                <th scope="col">{{ t('admin.decisions.traceExecution') }}</th>
                <th scope="col">{{ t('admin.decisions.traceRejectReason') }}</th>
                <th scope="col">{{ t('admin.decisions.traceEvidenceRefs') }}</th>
                <th scope="col">{{ t('admin.decisions.traceThesis') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="it in selectedCycleTrace.items" :key="it.intent_id">
                <th scope="row" class="mono">{{ it.inst_id }}</th>
                <td class="mono">{{ it.action }}</td>
                <td class="mono">{{ it.setup_type || it.execution_style || '—' }}</td>
                <td>{{ it.regime_label || '—' }}</td>
                <td class="mono num">{{ it.confidence ?? '—' }} / {{ it.calibrated_confidence ?? '—' }}</td>
                <td class="mono num">{{ it.net_rr_after_cost ?? '—' }}</td>
                <td>
                  <span v-if="it.conflict_analysis?.seat_votes">
                    {{ it.conflict_analysis.seat_votes.BUY_LONG }} / {{ it.conflict_analysis.seat_votes.SELL_SHORT }} / {{ it.conflict_analysis.seat_votes.WAIT }}
                  </span>
                  <span v-else>{{ it.conflict_analysis?.veto || t('admin.decisions.traceAbsent') }}</span>
                </td>
                <td>{{ executionByIntent.get(it.intent_id)?.join(' · ') || t('admin.decisions.traceAbsent') }}</td>
                <td>{{ [it.reject_stage, it.reject_code, it.reject_detail].filter(Boolean).join(' · ') || it.reject_reason || it.status || '—' }}</td>
                <td class="mono text-3xs">
                  <div v-if="Array.isArray(it.evidence_refs) && it.evidence_refs.length" class="flex flex-wrap gap-1">
                    <span v-for="eref in it.evidence_refs" :key="eref" class="badge">{{ eref }}</span>
                  </div>
                  <span v-else>—</span>
                </td>
                <td>{{ it.thesis_card?.summary || it.thesis_card?.thesis || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="(selectedCycleTrace.orders || []).length" class="space-y-2 overflow-x-auto">
          <h4 class="text-xs font-semibold">{{ t('admin.decisions.traceOrdersTitle', undefined, { count: selectedCycleTrace.orders.length }) }}</h4>
          <table class="table" :aria-label="t('admin.decisions.traceOrdersTitle', undefined, { count: selectedCycleTrace.orders.length })">
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Side</th>
                <th scope="col">State</th>
                <th scope="col">Protection</th>
                <th scope="col">Fill</th>
                <th scope="col">{{ t('admin.decisions.traceSlippage') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="od in selectedCycleTrace.orders" :key="od.client_order_id">
                <th scope="row" class="mono">{{ od.inst_id }}</th>
                <td class="mono">{{ od.side }} {{ od.order_type }}</td>
                <td class="mono">{{ od.state }}</td>
                <td class="mono">{{ od.protection_state }}</td>
                <td class="mono num">{{ od.fill_px ?? od.planned_px ?? '—' }}</td>
                <td class="mono num">{{ od.slippage_bps ?? '—' }} bps</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="(selectedCycleTrace.positions || []).length" class="space-y-2 overflow-x-auto">
          <h4 class="text-xs font-semibold">{{ t('admin.decisions.tracePositionsTitle', undefined, { count: selectedCycleTrace.positions.length }) }}</h4>
          <table class="table" :aria-label="t('admin.decisions.tracePositionsTitle', undefined, { count: selectedCycleTrace.positions.length })">
            <thead>
              <tr>
                <th scope="col">UID</th>
                <th scope="col">Symbol</th>
                <th scope="col">MFE / MAE</th>
                <th scope="col">Net PnL</th>
                <th scope="col">Reason</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="ps in selectedCycleTrace.positions" :key="ps.position_uid">
                <th scope="row" class="mono">{{ String(ps.position_uid).slice(0, 12) }}</th>
                <td class="mono">{{ ps.inst_id }}</td>
                <td class="mono num">{{ ps.mfe_r ?? '—' }} / {{ ps.mae_r ?? '—' }}</td>
                <td class="mono num">{{ ps.net_pnl ?? '—' }}</td>
                <td>{{ ps.close_reason || ps.state }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <template v-if="selectedCycleTrace?.cycle" #footer>
        <RouterLink
          v-if="selectedCycleTrace.cycle.strategy_version_id && selectedCycleTrace.cycle.as_of_ms"
          :to="{ path: '/admin/strategy', query: {
            cycle_version: selectedCycleTrace.cycle.strategy_version_id,
            cycle_at: String(selectedCycleTrace.cycle.as_of_ms),
          } }"
          class="btn btn-ghost btn-sm"
        >
          {{ t('admin.decisions.traceReplay') }}
        </RouterLink>
        <RouterLink
          :to="{ path: '/admin/agent', query: { cycle_id: selectedCycleTrace.cycle.cycle_id } }"
          class="btn btn-primary btn-sm"
          @click="traceDrawerOpen = false"
        >
          {{ t('admin.decisions.traceAskAgent') }}
        </RouterLink>
      </template>
    </BaseDrawer>
    </div>

    <!-- ══════════════════════════════════════════════════
         视图 4：操作审计流水
         ══════════════════════════════════════════════════ -->
    <div v-else id="dc-panel-audit" role="tabpanel" aria-labelledby="dc-tab-audit" tabindex="0" class="dc-panel">
      <AuditPage embedded />
    </div>
  </div>
</template>

<style scoped>
.dc,
.dc-panel {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
  flex: 1;
  min-height: 0;
}

/* ══ 控制台容器：填满工作台高度 ══ */
.dc-console {
  flex: 1;
  min-height: 360px;
  overflow: hidden;
}

/* 卡头 */
.dc-head {
  flex-wrap: wrap;
}
.dc-head-left {
  display: flex;
  align-items: center;
  gap: var(--ds-space-3);
  min-width: 0;
}

/* 工具条 */
.dc-tools {
  display: flex;
  align-items: center;
  gap: var(--ds-space-3);
  flex-wrap: wrap;
  padding: var(--ds-space-3) var(--ds-space-4);
  background-color: var(--ds-color-bg-surface-inset);
}
.dc-tools .seg, .dc-head .seg {
  max-width: 100%;
  overflow-x: auto;
}
.dc-search {
  width: 220px;
  flex: 0 1 220px;
}
.dc-seg-n {
  margin-left: 4px;
  color: var(--ds-color-text-placeholder);
  font-size: var(--text-xs);
}
.dc-tools-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.dc-count {
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
  white-space: nowrap;
}

/* ══ 日志体 ══ */
.dc-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.dc-skel {
  padding: var(--ds-space-3) var(--ds-space-4);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.dc-lines {
  display: flex;
  flex-direction: column;
  padding: var(--ds-space-2) 0;
}

/* 每条：时间 / 级别 / 正文 三列，续行在正文列内缩进 */
.dc-entry {
  display: grid;
  grid-template-columns: 62px 52px minmax(0, 1fr);
  gap: var(--ds-space-3);
  align-items: baseline;
  padding: 4px var(--ds-space-4);
  border-left: 2px solid transparent;
  font-family: var(--ds-font-mono);
  font-size: var(--text-xs);
  line-height: var(--leading-dense);
}
.dc-entry:hover {
  background-color: var(--ds-color-bg-hover);
}
.dc-entry.is-warn {
  border-left-color: var(--warn);
}
.dc-entry.is-error {
  border-left-color: var(--down);
  background-color: var(--down-bg);
}
.dc-entry.is-error:hover {
  background-color: var(--down-bg);
}

.dc-time {
  color: var(--ds-color-text-placeholder);
  font-variant-numeric: tabular-nums;
}
.dc-level {
  font-size: var(--text-xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--ds-color-text-placeholder);
}
.dc-entry.is-warn .dc-level {
  color: var(--warn);
}
.dc-entry.is-error .dc-level {
  color: var(--down);
}

.dc-msg {
  min-width: 0;
}
.dc-msg-head {
  color: var(--ds-color-text-secondary);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}
.dc-entry.is-warn .dc-msg-head {
  color: var(--warn);
}
.dc-entry.is-error .dc-msg-head {
  color: var(--down);
}
.dc-msg-cont {
  padding-left: var(--ds-space-3);
  color: var(--ds-color-text-placeholder);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}
.dc-entry.is-debug .dc-msg-head {
  color: var(--ds-color-text-placeholder);
}

@media (max-width: 720px) {
  .dc-search {
    flex: 1 1 100%;
    width: 100%;
  }
  .dc-tools-right {
    margin-left: 0;
  }
  .dc-entry {
    grid-template-columns: 56px minmax(0, 1fr);
  }
  .dc-level {
    grid-column: 2;
    grid-row: 1;
  }
  .dc-msg {
    grid-column: 2;
  }
}
</style>
