<script setup lang="ts">
import { computed } from 'vue';
import { useI18n } from '../../composables/useI18n';
import type { EntryExecutionStatus } from '../../types/dashboard';

const props = defineProps<{ status: EntryExecutionStatus }>();
const { t } = useI18n();
const tone = computed(() => {
  if (props.status === 'filled') return 'text-[var(--up)] bg-[var(--up-bg)]';
  if (props.status === 'blocked' || props.status === 'model_blocked' || props.status === 'rejected') {
    return 'text-[var(--down)] bg-[var(--down-bg)]';
  }
  if (props.status === 'pending' || props.status === 'partially_filled') return 'text-[var(--accent)] bg-[var(--accent-bg)]';
  return 'text-[var(--ink-2)] bg-[var(--surface-2)]';
});
</script>

<template>
  <span class="shrink-0 rounded-xs px-1.5 py-0.5 text-3xs font-medium" :class="tone">
    {{ t(`dash.radar.execution.status.${status}`) }}
  </span>
</template>
