<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount } from 'vue';
import { fmtDateTime, getTzBadgeLabel, getTzOffsetLabel } from '../../utils/format';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';

const { t } = useI18n();
const { activeTz } = useTimezone();
const now = ref(new Date());
const badge = computed(() => getTzBadgeLabel(now.value, activeTz.value));
const offset = computed(() => getTzOffsetLabel(now.value, activeTz.value));

let timer: ReturnType<typeof setInterval> | undefined;
onMounted(() => { timer = setInterval(() => { now.value = new Date(); }, 1000); });
onBeforeUnmount(() => { if (timer) clearInterval(timer); });
</script>

<template>
  <time
    class="dsh-pill font-mono whitespace-nowrap text-3xs"
    :datetime="now.toISOString()"
    :title="`${t('time.activeZonePrefix')}: ${activeTz} (${offset})`"
  >
    <span class="text-[var(--ink-2)]">{{ fmtDateTime(now, activeTz) }}</span>
    <span class="text-[var(--ink-3)] font-semibold">{{ badge }}</span>
  </time>
</template>
