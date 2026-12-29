<script setup lang="ts">
/**
 * DataStatus.vue · AstraQuant 引擎与数据健康状态指示器
 * 熔断检测、引擎在线状态、调度周期与实时数据更新心跳
 */
import { computed } from 'vue';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import TimeAgo from '../base/TimeAgo.vue';

const props = withDefaults(defineProps<{
  /** inline：顶栏紧凑引擎状态；banner：熔断触发时独占顶栏下方整行警示条 */
  mode?: 'inline' | 'banner';
}>(), {
  mode: 'inline',
});

const store = useDashboardStore();
const { t } = useI18n();

const health = computed(() => (store.data as any)?.data_health || {});
const breaker = computed(() => (store.data as any)?.state_snapshot?.circuit_breaker || {});
const sharedSignal = computed(() => (store.data as any)?.shared_signal || {});
const showSharedSyncBadge = computed(
  () => Boolean(sharedSignal.value?.active) && String(sharedSignal.value?.role || '').toLowerCase() === 'subscriber',
);

const engine = computed(() => {
  if (!store.isConnected) return { dot: 'error', cls: 'down', label: t('dash.shell.connLost') };
  const s = String(health.value.status || '').toUpperCase();
  if (s === 'STALE' || store.isStale) return { dot: 'warn', cls: '', label: t('status.stale') };
  if (s === 'LIVE') return { dot: 'active', cls: '', label: t('status.live') };
  if (s === 'PARTIAL') return { dot: 'warn', cls: '', label: t('status.attention') };
  if (s === 'NOT_READY') return { dot: 'warn', cls: '', label: t('common.notConfigured') };
  return { dot: 'error', cls: '', label: t('status.offline') };
});
const updated = computed(() => store.notice ? store.lastSuccessAt : store.lastUpdated);
const cycleMinutes = computed<number | null>(() => {
  const v = Number((health.value as any)?.cycle_minutes);
  return Number.isFinite(v) && v > 0 ? v : null;
});
</script>

<template>
  <div v-if="props.mode === 'inline'" class="flex items-center gap-1.5 whitespace-nowrap shrink-0">
    <div
      class="inline-flex items-center gap-1.5 text-3xs font-mono text-[var(--ink-3)]"
    >
      <span class="dsh-status-dot" :class="engine.dot" aria-hidden="true" />
      <span class="font-medium text-[var(--ink-2)]">{{ engine.label }}</span>
      <span v-if="cycleMinutes">· {{ cycleMinutes }}M</span>
      <span v-if="updated" class="hidden xl:inline">
        · <TimeAgo :time="updated" />
      </span>
    </div>
    <span
      v-if="showSharedSyncBadge"
      class="badge mono"
      :class="sharedSignal.sync_status === 'synced' ? 'badge-up' : (sharedSignal.sync_status === 'paused' ? 'badge-warn' : 'badge-down')"
      :title="t('dash.shell.sharedSignalSyncTip')"
    >
      {{ t('dash.shell.sharedSignalSync') }}
    </span>
  </div>

  <div
    v-else-if="breaker.active"
    class="w-full border-t"
    style="background-color: var(--down-bg); border-color: var(--down-line)"
  >
    <div class="mx-auto flex w-full max-w-[1440px] items-center gap-2.5 px-5 sm:px-8 py-1.5">
      <span
        v-if="breaker.active"
        class="dsh-pill shrink-0 text-[var(--down)] border-[var(--down-line)] bg-[var(--down-bg)]"
        role="alert"
        tabindex="0"
        :title="breaker.reason"
        :aria-label="breaker.reason
          ? `${t('dash.shell.breaker')}${t('common.punct.colon')}${breaker.reason}`
          : t('dash.shell.breaker')"
      >
        <span class="dsh-status-dot error" aria-hidden="true" />
        {{ t('dash.shell.breaker') }}
      </span>
      <span
        v-if="breaker.active && breaker.reason"
        class="min-w-0 flex-1 truncate text-3xs leading-snug"
        style="color: var(--ink-1)"
      >
        {{ breaker.reason }}
      </span>
    </div>
  </div>
</template>
