<script setup lang="ts">
import { computed } from 'vue';
import { useI18n } from '../../composables/useI18n';
import type { EntryExecutionStatus } from '../../types/dashboard';

const props = defineProps<{ status: EntryExecutionStatus }>();
const { t } = useI18n();
const tone = computed(() => {
  if (props.status === 'filled') return 'text-[var(--up)]';
  if (props.status === 'blocked' || props.status === 'model_blocked') return 'text-[var(--down)]';
  if (props.status === 'pending' || props.status === 'partially_filled') return 'text-[var(--accent)]';
  return 'text-[var(--ink-2)]';
});
</script>

<template>
  <span class="shrink-0 rounded-xs border border-[var(--line-1)] px-1.5 py-0.5 text-3xs font-medium" :class="tone">
    {{ t(`dash.radar.execution.status.${status}`) }}
  </span>
</template>
