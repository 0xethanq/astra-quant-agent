<script setup lang="ts">
/** 相对时间显示（走 i18n），30s 心跳刷新；绝对时间进 title */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { fmtDateTime, getTzOffsetLabel, parseTime } from '../../utils/format';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';

/** 共享 30s 模块级定时器（引用计数，最后一个实例卸载时清理） */
const _subs = new Set<() => void>();
let _shared: number | undefined;
function subscribe(cb: () => void): () => void {
  _subs.add(cb);
  if (_shared === undefined) _shared = window.setInterval(() => { for (const f of _subs) f(); }, 30_000);
  return () => {
    _subs.delete(cb);
    if (!_subs.size && _shared !== undefined) {
      window.clearInterval(_shared);
      _shared = undefined;
    }
  };
}

const props = defineProps<{ time: string | number | Date }>();
const { t } = useI18n();
const { activeTz } = useTimezone();
const now = ref(Date.now());
let unsubscribe: (() => void) | null = null;

onMounted(() => {
  unsubscribe = subscribe(() => (now.value = Date.now()));
});
onBeforeUnmount(() => {
  unsubscribe?.();
  unsubscribe = null;
});

const text = computed(() => {
  const ts = parseTime(props.time);
  const diff = Math.max(0, now.value - ts.getTime());
  if (Number.isNaN(ts.getTime())) return String(props.time);
  const s = Math.floor(diff / 1000);
  if (s < 5) return t('time.justNow');
  if (s < 60) return t('time.secondsAgo', undefined, { n: s });
  const m = Math.floor(s / 60);
  if (m < 60) return t('time.minutesAgo', undefined, { n: m });
  const h = Math.floor(m / 60);
  if (h < 24) return t('time.hoursAgo', undefined, { n: h });
  return t('time.daysAgo', undefined, { n: Math.floor(h / 24) });
});
const abs = computed(() => `${fmtDateTime(props.time, activeTz.value)} (${activeTz.value} ${getTzOffsetLabel(props.time, activeTz.value)})`);
const iso = computed(() => {
  const ts = parseTime(props.time);
  return !Number.isNaN(ts.getTime()) ? ts.toISOString() : undefined;
});
</script>

<template>
  <time class="t-faint whitespace-nowrap" :datetime="iso" :title="abs">{{ text }}</time>
</template>
