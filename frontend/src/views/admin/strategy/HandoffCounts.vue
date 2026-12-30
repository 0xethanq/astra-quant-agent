<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';
import type { HandoffPreview } from './workbenchLogic';

defineProps<{
  preview: Pick<HandoffPreview, 'open_positions_count' | 'unprotected_positions_count' | 'unknown_protection_count'>;
}>();
const { t } = useI18n();
</script>

<template>
  <span v-if="preview.open_positions_count == null" class="badge badge-warn">
    {{ t('admin.strategy.handoffPositionsUnknown') }}
  </span>
  <template v-else>
    <span class="badge mono" :class="preview.open_positions_count > 0 ? 'badge-warn' : 'badge-up'">
      {{ t('admin.strategy.handoffOpenPositions', undefined, { count: preview.open_positions_count }) }}
    </span>
    <span v-if="preview.unprotected_positions_count" class="badge badge-down mono">
      {{ t('admin.strategy.handoffUnprotected', undefined, { count: preview.unprotected_positions_count }) }}
    </span>
    <span v-if="preview.unknown_protection_count" class="badge badge-warn mono">
      {{ t('admin.strategy.handoffProtectionUnknown', undefined, { count: preview.unknown_protection_count }) }}
    </span>
  </template>
</template>
