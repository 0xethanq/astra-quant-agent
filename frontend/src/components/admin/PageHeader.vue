<script setup lang="ts">
/** AdminLayout owns the page title. Keep embedded controls inside their tab panel. */
import { useMediaQuery } from '../../composables/useMediaQuery'

defineProps<{
  title: string
  description?: string
  badge?: string
  stacked?: boolean
  embedded?: boolean
  compact?: boolean
}>()

const isMobile = useMediaQuery('(max-width: 767px)')
</script>

<template>
  <header v-if="embedded || description || stacked || (isMobile && !compact && ($slots.actions || badge))" class="ph" :class="{ 'is-stacked': stacked }">
    <h2 v-if="embedded" class="sr-only">{{ title }}</h2>
    <p v-else-if="description && !compact" class="ph-desc">{{ description }}</p>
    <div v-if="$slots.actions || badge" class="ph-actions">
      <span v-if="badge" class="badge badge-accent mono">{{ badge }}</span>
      <slot name="actions" />
    </div>
  </header>
  <Teleport v-else-if="$slots.actions || badge" defer to="#page-actions">
    <div class="ph-actions">
      <span v-if="badge" class="badge badge-accent mono">{{ badge }}</span>
      <slot name="actions" />
    </div>
  </Teleport>
</template>

<style scoped>
.ph {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
  min-width: 0;
}
@media (min-width: 640px) {
  .ph:not(.is-stacked) {
    flex-direction: row;
    align-items: center;
    justify-content: space-between;
  }
}
.ph.is-stacked {
  flex-direction: column;
}

.ph-desc {
  min-width: 0;
  max-width: 68ch;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}

.ph-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
  max-width: 100%;
  padding-bottom: 1px;
}
</style>
